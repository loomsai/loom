"""The reads behind a code read's lessons narrow by the sort key, and still judge each row
by its newest version: a link moved away, a link moved in, a deleted link and a memory id
a restore replaced read as they do under FINAL alone. Real SQL on clickhouse-local, with
merges stopped so every version stays in its own part."""

from __future__ import annotations

import pytest

from server.memory.store import code_links, code_plane_reads
from tests.unit import clickhouse_local

pytestmark = [
    pytest.mark.skipif(
        clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
    ),
    pytest.mark.asyncio,
]

P = "src/a.py"
ID = {name: f"00000000-0000-0000-0000-00000000000{n}" for n, name in enumerate("abcdefg", 1)}


def _link(
    name: str,
    version: int,
    *,
    path: str = "src/z.py",
    anchored: str = "",
    former: str = "",
    gone: bool = False,
) -> str:
    former_rows = f"[('{former}', 'f', '', '', '', '')]" if former else "[]"
    return (
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, state, anchored_path, former, "
        "tombstoned_at, version) VALUES ('o', 'c', "
        f"'{path}', 'f', 'n', '{ID[name]}', 'k-{name}', 'a', 'fresh', '{anchored}', "
        f"{former_rows}, {'now()' if gone else 'NULL'}, {version})"
    )


class _Recording:
    """A client that keeps each statement's text and returns no rows."""

    def __init__(self, reads: list[str]) -> None:
        self.reads = reads

    async def query_all(self, sql: str, params: object = None) -> list:
        self.reads.append(sql)
        return []


def _links_ch(*rows: str) -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory_code_links"),
        "SYSTEM STOP MERGES loom.memory_code_links",
        *rows,
    )


async def test_a_link_is_found_by_its_anchor_or_former_path_as_its_newest_version_has_it() -> None:
    ch = _links_ch(
        _link("a", 1, anchored=P),
        _link("a", 2, anchored="src/b.py"),  # moved away: not here
        _link("b", 1, anchored="src/b.py"),
        _link("b", 2, anchored=P),  # moved in
        _link("c", 1, anchored=P),
        _link("c", 2, anchored=P, gone=True),  # deleted
        _link("d", 1, anchored=P),  # here all along
        _link("e", 1, former=P),
        _link("e", 2),  # its former path dropped
        _link("f", 1, former=P),  # moved from here
        _link("g", 1, path=P),  # on the path itself
    )
    got = await code_links.for_paths("o", ["c"], [P], include_former=True, namespaces=["n"], ch=ch)
    assert sorted(r["memory_key"] for r in got) == ["k-b", "k-d", "k-f", "k-g"]
    assert {r["memory_key"]: r["version"] for r in got}["k-b"] == 2


async def test_the_reads_off_the_sort_key_take_their_keys_from_the_index_first() -> None:
    reads: list[str] = []
    await code_links.for_paths("o", ["c"], [P], include_former=True, ch=_Recording(reads))
    by_key = f"({code_links._KEY}) IN (SELECT {code_links._KEY} FROM loom.memory_code_links WHERE"
    column = {
        sql: next(c for c in ("anchored_path", "former.path", "path") if c in sql.split(by_key)[0])
        for sql in reads
    }
    # path is in the sort key: FINAL narrows by it alone
    assert {column[sql]: by_key in sql for sql in reads} == {
        "anchored_path": True,
        "former.path": True,
        "path": False,
    }


async def test_a_memorys_links_are_read_as_their_newest_versions_have_them() -> None:
    ch = _links_ch(
        _link("a", 1),  # live
        _link("b", 1),
        _link("b", 2, gone=True),  # deleted
        _link("c", 1, gone=True),
        _link("c", 2),  # written again
        _link("d", 1),  # another memory
    )
    ids = [ID[n] for n in "abc"]
    assert sorted(r["memory_key"] for r in await code_links.for_memories("o", ids, ch=ch)) == [
        "k-a",
        "k-c",
    ]
    states = await code_links.link_states("o", "n", ids, ch=ch)
    assert sorted(r["mid"] for r in states) == [ID["a"], ID["c"]]
    idents = [("n", "a", "-", "-", f"k-{n}") for n in "abc"] + [("other", "a", "-", "-", "k-d")]
    got = await code_links.live_links("o", idents, ch=ch)
    # k-d is another namespace's identity: its key is in the list, its link is not served
    assert sorted((r["memory_key"], r["version"]) for r in got) == [("k-a", 1), ("k-c", 2)]


async def test_the_reads_by_memory_take_their_keys_from_the_index_first() -> None:
    reads: list[str] = []
    await code_links.for_memories("o", [ID["a"]], ch=_Recording(reads))
    await code_links.link_states("o", "n", [ID["a"]], ch=_Recording(reads))
    await code_links.live_links("o", [("n", "a", "-", "-", "k-a")], ch=_Recording(reads))
    by_key = f"({code_links._KEY}) IN (SELECT {code_links._KEY} FROM loom.memory_code_links WHERE"
    assert [sql.split(by_key)[1].strip() for sql in reads] == [
        "org = {org:String} AND memory_id IN {ids:Array(UUID)})",
        "org = {org:String} AND namespace = {ns:String} AND memory_id IN {ids:Array(UUID)})",
        "org = {org:String} AND memory_key IN {mks:Array(String)}) AND (namespace, agent, "
        "user_id, session_id, memory_key) IN {ids:Array(Tuple(String, String, String, String, "
        "String))}",
    ]


def _memory(
    key: str,
    mid: str,
    version: int,
    *,
    gone: bool = False,
    status: str = "active",
    pinned: int = 0,
    confidence: float = 0.5,
) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, tombstoned_at, pinned, confidence, version) VALUES "
        f"('o', 'n', 'a', '-', '-', '{key}', '{mid}', '\"text of {key}\"', '{status}', "
        f"{'now()' if gone else 'NULL'}, {pinned}, {confidence}, {version})"
    )


def _memory_ch(*rows: str) -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"), "SYSTEM STOP MERGES loom.memory", *rows
    )


def _named(key: str, mid: str) -> code_links.LinkedMemory:
    return ("n", "a", "-", "-", key, mid)


async def test_a_linked_memory_is_read_by_its_identity_while_it_holds_the_linked_id() -> None:
    ch = _memory_ch(
        _memory("k1", ID["a"], 1),  # served
        _memory("k2", ID["b"], 1),
        _memory("k2", ID["c"], 2),  # a restore put another id under the key
        _memory("k3", ID["d"], 1),
        _memory("k3", ID["d"], 2, gone=True),  # deleted
    )
    linked = [_named("k1", ID["a"]), _named("k2", ID["b"]), _named("k3", ID["d"])]
    heads = await code_links.heads_by_identity("o", linked, ch=ch)
    # the deleted head is read, and the links of a deleted memory are dropped after
    assert sorted((h["memory_key"], h["tombstoned_at"] is not None) for h in heads) == [
        ("k1", False),
        ("k3", True),
    ]
    served = await code_plane_reads.served_excerpts("o", ["n"], linked, limit=3, ch=ch)
    assert [(r["memory_key"], r["excerpt"]) for r in served] == [("k1", "text of k1")]
    assert served[0]["created_at"]  # when it was first written, for the lesson's `first_written`


async def test_no_memory_named_reads_nothing() -> None:
    class _CH:
        async def query_all(self, sql: str, params: object = None) -> list:
            raise AssertionError("read")

    assert await code_links.heads_by_identity("o", [], ch=_CH()) == []
    assert await code_plane_reads.served_excerpts("o", ["n"], [], limit=3, ch=_CH()) == []


async def test_the_excerpt_read_keeps_the_best_rows_up_to_its_limit() -> None:
    ch = _memory_ch(
        _memory("k1", ID["a"], 1, confidence=0.9),
        _memory("k2", ID["b"], 1, pinned=1, confidence=0.1),  # pinned, but its code changed
        _memory("k3", ID["c"], 1, pinned=1, confidence=0.2),
        _memory("k4", ID["d"], 1, confidence=0.3),
        _memory("k5", ID["e"], 1, confidence=0.95, gone=True),  # deleted: never a candidate
    )
    linked = [_named(f"k{n}", ID[c]) for n, c in enumerate("abcde", 1)]
    served = await code_plane_reads.served_excerpts(
        "o", ["n"], linked, limit=3, changed=[ID["b"]], ch=ch
    )
    # code that still matches first, then pinned, then the most confident
    assert [r["memory_key"] for r in served] == ["k3", "k1", "k4"]
    everything = await code_plane_reads.served_excerpts("o", ["n"], linked, limit=10, ch=ch)
    # with no changed code, the two pinned rank by confidence
    assert [r["memory_key"] for r in everything] == ["k3", "k2", "k1", "k4"]
