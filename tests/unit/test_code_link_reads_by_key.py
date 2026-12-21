"""The reads behind a code read's lessons narrow by the sort key, and still judge each row
by its newest version: a link moved away, a link moved in, a deleted link and a memory id
a restore replaced read as they do under FINAL alone. Real SQL on clickhouse-local, with
merges stopped so every version stays in its own part."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import code_links, code_plane_reads
from tests.unit import clickhouse_local
from tests.unit.test_event_refs_store import _primary_keys
from tests.unit.test_event_refs_store import _Recording as _Statements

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


async def test_the_links_of_a_long_identity_list_are_all_answered(tmp_path: Path) -> None:
    """2,000 links whose keys are 100 characters long, read by identity: every link is
    answered, from statements whose parameters each fit."""
    ch = clickhouse_local.FieldBoundCH(tmp_path, clickhouse_local.ddl("memory_code_links"))
    await ch.execute(
        "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, "
        "namespace, memory_id, memory_key, agent, state, version) SELECT 'o', 'c', "
        "'src/z.py', 'f', 'n', generateUUIDv4(), "
        "concat(leftPad(toString(number), 4, '0'), repeat('k', 96)), 'a', 'fresh', 1 "
        "FROM numbers(2000)"
    )
    idents = [("n", "a", "-", "-", f"{n:04d}" + "k" * 96) for n in range(2000)]
    ch.statements = 0
    links = await code_links.live_links("o", idents, ch=ch)
    assert sorted(r["memory_key"] for r in links) == [i[4] for i in idents]
    assert ch.statements > 1


def _memory(
    key: str,
    mid: str,
    version: int,
    *,
    gone: bool = False,
    status: str = "active",
    pinned: int = 0,
    confidence: float = 0.5,
    user: str = "-",
    session: str = "-",
) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, tombstoned_at, pinned, confidence, version) VALUES "
        f"('o', 'n', 'a', '{user}', '{session}', '{key}', '{mid}', '\"text of {key}\"', "
        f"'{status}', {'now()' if gone else 'NULL'}, {pinned}, {confidence}, {version})"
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
    heads = await code_links.heads_by_identity("o", linked, scope=WHOLE_NAMESPACE, ch=ch)
    # the deleted head is read, and the links of a deleted memory are dropped after
    assert sorted((h["memory_key"], h["tombstoned_at"] is not None) for h in heads) == [
        ("k1", False),
        ("k3", True),
    ]
    served = await code_plane_reads.served_excerpts("o", ["n"], linked, limit=3, ch=ch)
    assert [(r["memory_key"], r["excerpt"]) for r in served] == [("k1", "text of k1")]
    assert served[0]["created_at"]  # when it was first written, for the lesson's `first_written`


async def test_the_heads_read_stays_inside_the_read_scope() -> None:
    """Heads of one user in two sessions and of a second user, each named by its
    identity: under `own_user` the read answers the first user's, under `own_session`
    that session's, and over the whole namespace all three. Each form narrows by the six
    columns of the sort key."""
    rows = (
        _memory("k1", ID["a"], 1, user="u1", session="s1"),
        _memory("k2", ID["b"], 1, user="u1", session="s2"),
        _memory("k3", ID["c"], 1, user="u2", session="s1"),
    )
    ch = _memory_ch(*rows)
    linked: list[code_links.LinkedMemory] = [
        ("n", "a", "u1", "s1", "k1", ID["a"]),
        ("n", "a", "u1", "s2", "k2", ID["b"]),
        ("n", "a", "u2", "s1", "k3", ID["c"]),
    ]
    own_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    own_session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")

    async def keys(scope: ReadFilters) -> list[str]:
        heads = await code_links.heads_by_identity("o", linked, scope=scope, ch=ch)
        return sorted(h["memory_key"] for h in heads)

    assert await keys(own_user) == ["k1", "k2"]
    assert await keys(own_session) == ["k1"]
    assert await keys(WHOLE_NAMESPACE) == ["k1", "k2", "k3"]

    recorded = _Statements()
    for scope in (WHOLE_NAMESPACE, own_user, own_session):
        await code_links.heads_by_identity("o", linked, scope=scope, ch=recorded)
    setup = [clickhouse_local.ddl("memory"), rows[0]]
    sort_key = ["org", "namespace", "agent", "user_id", "session_id", "memory_key"]
    assert [_primary_keys(setup, sql, params) for sql, params in recorded.reads] == [sort_key] * 3
    assert ["scope_uid" in p for _, p in recorded.reads] == [False, True, True]
    assert ["scope_sid" in p for _, p in recorded.reads] == [False, False, True]


# What a head read for a hit's code state answers: the identity, the id and what the
# links and a person's hold are judged by.
_SERVED_HEAD = {
    "namespace", "agent", "user_id", "session_id", "memory_key", "mid", "tags", "files", "sha",
    "pinned", "lock_mode", "lock_until", "verified_by", "verified_sha256",
}  # fmt: skip


async def test_the_head_read_answers_only_the_identities_it_is_given() -> None:
    """Three served heads under one (namespace, key), of one user in two sessions and of
    a second user, a deleted head and a superseded one: asked for one identity the read
    answers that head and no other, a deleted or superseded head is not answered, and
    under the `own_session` scope of the user's other session and the `own_user` scope of
    the other user it answers none."""
    rows = (
        _memory("k", ID["a"], 1, user="u1", session="s1"),
        _memory("k", ID["b"], 1, user="u1", session="s2"),
        _memory("k", ID["c"], 1, user="u2", session="s1"),
        _memory("gone", ID["d"], 1, user="u1", session="s1", gone=True),
        _memory("old", ID["e"], 1, user="u1", session="s1", status="superseded"),
    )
    ch = _memory_ch(*rows)
    asked = [("n", "a", "u1", "s1", key) for key in ("k", "gone", "old")]

    async def held(scope: ReadFilters) -> list[tuple[str, str, str]]:
        heads = await code_links.served_heads("o", asked, scope=scope, ch=ch)
        assert all(set(h) == _SERVED_HEAD for h in heads)
        return [(h["user_id"], h["session_id"], h["mid"]) for h in heads]

    assert await held(WHOLE_NAMESPACE) == [("u1", "s1", ID["a"])]
    assert await held(ReadFilters(scope="own_session", user_id="u1", session_id="s1")) == [
        ("u1", "s1", ID["a"])
    ]
    assert await held(ReadFilters(scope="own_session", user_id="u1", session_id="s2")) == []
    assert await held(ReadFilters(scope="own_user", user_id="u2", session_id=None)) == []


async def test_the_head_read_selects_no_value_and_narrows_by_the_identity() -> None:
    """Under each read scope the statement names no `value` and narrows by the six
    columns of the sort key."""
    recorded = _Statements()
    own_user = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    own_session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
    for scope in (WHOLE_NAMESPACE, own_user, own_session):
        await code_links.served_heads("o", [("n", "a", "u1", "s1", "k")], scope=scope, ch=recorded)
    setup = [clickhouse_local.ddl("memory"), _memory("k", ID["a"], 1, user="u1", session="s1")]
    sort_key = ["org", "namespace", "agent", "user_id", "session_id", "memory_key"]
    assert not any("value" in sql for sql, _ in recorded.reads)
    assert [_primary_keys(setup, sql, params) for sql, params in recorded.reads] == [sort_key] * 3
    assert ["scope_uid" in p for _, p in recorded.reads] == [False, True, True]
    assert ["scope_sid" in p for _, p in recorded.reads] == [False, False, True]


async def test_a_long_identity_list_is_read_in_slices(tmp_path: Path) -> None:
    """2,000 identities whose keys are 100 characters long are more than one parameter
    carries: every head is answered, from statements whose parameters each fit."""
    ch = clickhouse_local.FieldBoundCH(tmp_path, clickhouse_local.ddl("memory"))
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, version) SELECT 'o', 'n', 'a', '-', '-', "
        "concat(leftPad(toString(number), 4, '0'), repeat('k', 96)), generateUUIDv4(), "
        "'\"text\"', 'active', 1 FROM numbers(2000)"
    )
    idents = [("n", "a", "-", "-", f"{n:04d}" + "k" * 96) for n in range(2000)]
    ch.statements = 0
    heads = await code_links.served_heads("o", idents, scope=WHOLE_NAMESPACE, ch=ch)
    assert sorted(h["memory_key"] for h in heads) == [i[4] for i in idents]
    assert ch.statements > 1


async def test_the_head_read_reads_the_rows_beside_its_identities_not_the_namespace(
    tmp_path: Path,
) -> None:
    """4,000 served heads in one namespace, 200 users each holding the same 20 keys: the
    read of one user's eight heads answers those eight and reads the granules that hold
    them, not every row of the namespace under those keys."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory"))
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, version) SELECT 'o', 'n', 'a', "
        "concat('u', leftPad(toString(intDiv(number, 20)), 3, '0')), '-', "
        "concat('k', leftPad(toString(number % 20), 2, '0')), generateUUIDv4(), "
        "'\"text\"', 'active', 1 FROM numbers(4000)"
    )
    await ch.execute("OPTIMIZE TABLE loom.memory FINAL")
    idents = [("n", "a", "u007", "-", f"k{n:02d}") for n in range(8)]
    heads = await code_links.served_heads("o", idents, scope=WHOLE_NAMESPACE, ch=ch)
    assert sorted(h["memory_key"] for h in heads) == [i[4] for i in idents]
    assert {h["user_id"] for h in heads} == {"u007"}
    recorded = _Statements()
    await code_links.served_heads("o", idents, scope=WHOLE_NAMESPACE, ch=recorded)
    ((sql, params),) = recorded.reads
    # two granules of the table's 128 rows at most: the eight heads lie side by side
    assert ch.rows_read(sql, params) <= 256


async def test_no_memory_named_reads_nothing() -> None:
    class _CH:
        async def query_all(self, sql: str, params: object = None) -> list:
            raise AssertionError("read")

    assert await code_links.heads_by_identity("o", [], scope=WHOLE_NAMESPACE, ch=_CH()) == []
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
