"""loom.memory_event_refs statements as real SQL on clickhouse-local: each read answers
with the newest version of every ref and narrows by the sort key, an insert for a memory
erased meanwhile is deleted again, and the ref sweep drops refs of gone memories and old
tombstones."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import event_refs as store
from server.memory.store.code_links import sweep_page
from tests.unit import clickhouse_local

pytestmark = [
    pytest.mark.skipif(
        clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
    ),
    pytest.mark.asyncio,
]

ID = {name: f"00000000-0000-0000-0000-00000000000{n}" for n, name in enumerate("abcdef", 1)}
TAG = "repo:2b362b4d78"
STOP = "SYSTEM STOP MERGES loom.memory_event_refs"


def _ref(
    name: str,
    ref: str,
    version: int,
    *,
    cue: str = "waiting",
    cns: str = "code-w",
    ns: str = "n",
    gone: str = "NULL",
    user: str = "-",
    session: str = "-",
) -> str:
    return (
        "INSERT INTO loom.memory_event_refs (org, namespace, memory_id, code_namespace, ref, "
        "agent, user_id, session_id, memory_key, cue, cue_version, inputs_hash, written_at, "
        f"tombstoned_at, version) VALUES ('o', '{ns}', '{ID[name]}', '{cns}', '{ref}', 'a', "
        f"'{user}', '{session}', 'k-{name}', '{cue}', 1, 'h', '2026-12-01 09:00:00', {gone}, "
        f"{version})"
    )


def _refs_ch(*rows: str) -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(clickhouse_local.ddl("memory_event_refs"), STOP, *rows)


def _got(rows: list[dict[str, Any]]) -> list[tuple[str, str, str, int]]:
    return sorted((r["memory_key"], r["code_namespace"], r["ref"], int(r["version"])) for r in rows)


ROWS = (
    _ref("a", "12", 1, cue=""),
    _ref("a", "12", 2),  # rewritten with a cue
    _ref("a", "13", 1),
    _ref("a", "13", 2, gone="now()"),  # no longer named
    _ref("a", "14", 1, cue=""),
    _ref("b", "12", 1, cns=TAG),  # a repository not indexed here
    _ref("c", "12", 1),  # another memory
    _ref("d", "12", 1, ns="other"),  # another namespace's memory
)


async def test_the_reads_by_memory_answer_with_each_refs_newest_version() -> None:
    ch = _refs_ch(*ROWS)
    keys = [("n", ID["a"]), ("n", ID["b"]), ("n", ID["d"])]
    assert _got(await store.refs_for_memories("o", keys, ch=ch)) == [
        ("k-a", "code-w", "12", 2),
        ("k-a", "code-w", "14", 1),
        ("k-b", TAG, "12", 1),
    ]
    assert _got(await store.cued_for_memories("o", keys, ch=ch)) == [("k-a", "code-w", "12", 2)]
    (row,) = await store.cued_for_memories("o", keys[:1], ch=ch)
    assert row["memory_id"] == ID["a"] and row["org"] == "o"
    assert await store.refs_for_memories("o", [], ch=ch) == []


async def test_the_namespace_read_keeps_the_refs_that_can_mark_in_key_order() -> None:
    ch = _refs_ch(*ROWS, _ref("e", "20", 1, cns="code-g"))
    got = await store.cued_in_namespace("o", "n", scope=WHOLE_NAMESPACE, ch=ch)
    assert [(r["memory_key"], r["ref"]) for r in got] == [
        ("k-a", "12"),
        ("k-c", "12"),
        ("k-e", "20"),
    ]
    by_repo = await store.cued_in_namespace("o", "n", scope=WHOLE_NAMESPACE, cns="code-g", ch=ch)
    assert [r["memory_key"] for r in by_repo] == ["k-e"]
    by_key = await store.cued_in_namespace(
        "o", "n", scope=WHOLE_NAMESPACE, keys=["k-c", "k-e"], limit=1, ch=ch
    )
    assert [r["memory_key"] for r in by_key] == ["k-c"]


OWN_USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
OWN_SESSION = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
NO_REFS = ReadFilters(scope="own_user", user_id="u3", session_id=None)


async def test_the_namespace_reads_stay_inside_the_read_scope() -> None:
    """Refs of one user in two sessions, of a second user and of no user: under
    `own_user` the namespace read answers the first user's, under `own_session` that
    session's, and over the whole namespace all of them. The cued-ref check is false
    under the scope of a user who holds none and true over the whole namespace."""
    ch = _refs_ch(
        _ref("a", "12", 1, cue="in_progress", user="u1", session="s1"),
        _ref("b", "13", 1, cue="in_progress", user="u1", session="s2"),
        _ref("c", "14", 1, cue="in_progress", user="u2", session="s1"),
        _ref("d", "15", 1, cue="in_progress"),  # stamped '-': no user's
    )

    async def keys(scope: ReadFilters, **kw: Any) -> list[str]:
        rows = await store.cued_in_namespace("o", "n", scope=scope, ch=ch, **kw)
        return [r["memory_key"] for r in rows]

    assert await keys(OWN_USER) == ["k-a", "k-b"]
    assert await keys(OWN_SESSION) == ["k-a"]
    assert await keys(WHOLE_NAMESPACE) == ["k-a", "k-b", "k-c", "k-d"]
    assert await keys(OWN_USER, cns="code-w") == ["k-a", "k-b"]
    assert await keys(OWN_USER, keys=["k-b", "k-c"]) == ["k-b"]

    async def has(scope: ReadFilters) -> bool:
        return await store.has_cued_refs("o", "n", ["code-w"], scope=scope, ch=ch)

    assert await has(NO_REFS) is False
    assert await has(OWN_USER) is True
    assert await has(ReadFilters(scope="own_session", user_id="u1", session_id="s9")) is False
    assert await has(WHOLE_NAMESPACE) is True


async def test_the_repository_reads_name_where_refs_live() -> None:
    ch = _refs_ch(*ROWS)
    assert sorted(await store.code_namespaces_of("o", "n", ch=ch)) == ["code-w", TAG]
    assert sorted(await store.ref_repos(ch=ch)) == [("o", "code-w")]


async def test_the_cued_ref_check_honours_only_kept_wording() -> None:
    """S8: whether a memory of the namespace names a repository's items in wording a read
    honours. A ref of a dropped class (`waiting`), a cue-less one and a tombstoned one do
    not count; a tag row of a repository not indexed here does; an empty list reads
    nothing."""
    ch = _refs_ch(
        _ref("a", "12", 1),  # `waiting`: no read honours it any more
        _ref("a", "13", 1, cue=""),
        _ref("b", "12", 1, cue="draft", gone="now()"),
        _ref("c", "12", 1, cue="until", cns=TAG),
        _ref("d", "12", 1, cue="in_progress", ns="other"),
    )
    whole = WHOLE_NAMESPACE
    assert await store.has_cued_refs("o", "n", ["code-w"], scope=whole, ch=ch) is False
    assert await store.has_cued_refs("o", "n", ["code-w", TAG], scope=whole, ch=ch) is True
    assert await store.has_cued_refs("o", "other", ["code-w"], scope=whole, ch=ch) is True
    recording = _Recording()
    assert await store.has_cued_refs("o", "n", [], scope=whole, ch=recording) is False
    assert recording.reads == []


SHA = {s: s * 64 for s in "abc"}


def _version(sha: str, version: int, at: str, *, key: str = "k-a") -> str:
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, value, content_sha256, updated_at, created_at, version) "
        f"VALUES ('o', 'n', 'a', '-', '-', '{key}', '{ID['a']}', '\"t\"', '{SHA[sha]}', "
        f"'{at}', '{at}', {version})"
    )


def _versions_ch() -> clickhouse_local.LocalCH:
    return clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory_versions"),
        "SYSTEM STOP MERGES loom.memory_versions",
        _version("a", 1, "2026-11-01 09:00:00"),
        _version("a", 2, "2026-11-20 09:00:00"),  # a pin writes the text again
        _version("b", 3, "2026-12-01 09:00:00"),
        _version("a", 4, "2026-12-05 09:00:00"),  # back to the first text
        _version("c", 1, "2026-10-01 09:00:00", key="k-other"),
    )


def _head(sha: str, key: str = "k-a") -> dict[str, Any]:
    return {
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "mid": ID["a"],
        "sha": sha,
    }


async def test_first_written_is_the_earliest_version_of_that_text() -> None:
    ch = _versions_ch()
    got = await store.first_written("o", [_head(SHA["a"]), _head(SHA["b"]), _head("0")], ch=ch)
    # clickhouse-local answers a DateTime as text; the driver as a datetime
    assert {k: str(v) for k, v in got.items()} == {
        (ID["a"], SHA["a"]): "2026-11-01 09:00:00",
        (ID["a"], SHA["b"]): "2026-12-01 09:00:00",
    }
    assert await store.first_written("o", [_head(SHA["c"])], ch=ch) == {}  # not this key's text


class _Recording:
    """A client that keeps each statement and its parameters and returns no rows."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.reads.append((sql, dict(params or {})))
        return []


def _primary_keys(setup: list[str], sql: str, params: dict[str, Any]) -> list[str]:
    """The sort-key columns ClickHouse narrows `sql` by."""
    rows = clickhouse_local.run(setup, f"EXPLAIN indexes = 1 {sql}", params)
    plan = "\n".join(row["explain"] for row in rows)
    primary = plan.split("PrimaryKey", 1)[1].split("Condition:", 1)[0]
    return re.findall(r"^[\s│]+(\w+)$", primary.split("Keys:", 1)[1], re.M)


async def test_every_read_narrows_by_the_sort_key() -> None:
    ch = _Recording()
    keys = [("n", ID["a"])]
    await store.refs_for_memories("o", keys, ch=ch)
    await store.cued_for_memories("o", keys, ch=ch)
    for scope in (WHOLE_NAMESPACE, OWN_SESSION):
        await store.cued_in_namespace("o", "n", scope=scope, ch=ch)
        await store.cued_in_namespace("o", "n", scope=scope, keys=["k-a"], ch=ch)
        await store.has_cued_refs("o", "n", ["code-w"], scope=scope, ch=ch)
    refs = [clickhouse_local.ddl("memory_event_refs"), _ref("a", "12", 1)]
    keyed = [_primary_keys(refs, sql, params) for sql, params in ch.reads]
    # the reads by memory narrow by memory_id; the namespace reads by its prefix, under a
    # read scope too
    assert keyed[0][:3] == keyed[1][:3] == ["org", "namespace", "memory_id"]
    assert len(keyed[2:]) == 6 and all(k[:2] == ["org", "namespace"] for k in keyed[2:])
    assert all("scope_sid" in params for _, params in ch.reads[5:])
    ch = _Recording()
    await store.first_written("o", [_head(SHA["a"])], ch=ch)
    ((sql, params),) = ch.reads
    versions = [clickhouse_local.ddl("memory_versions"), _version("a", 1, "2026-11-01 09:00:00")]
    assert _primary_keys(versions, sql, params) == [
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
    ]


def _memory(name: str, *, gone: bool = False) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, status, tombstoned_at, version) VALUES ('o', 'n', 'a', '-', '-', "
        f"'k-{name}', '{ID[name]}', '\"t\"', 'active', {'now()' if gone else 'NULL'}, 1)"
    )


def _kept(tmp_path: Any) -> clickhouse_local.KeptCH:
    return clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_event_refs")
    )


async def _left(ch: clickhouse_local.KeptCH) -> list[tuple[str, str, int]]:
    """The newest version of each ref left, a tombstone included."""
    rows = await ch.query_all(
        "SELECT memory_key, ref, version FROM loom.memory_event_refs FINAL ORDER BY memory_key, ref"
    )
    return [(r["memory_key"], r["ref"], int(r["version"])) for r in rows]


async def test_insert_after_erasure_is_redeleted(tmp_path: Any) -> None:
    """Refs written from a head read before an erasure are deleted again."""
    ch = _kept(tmp_path)
    await ch.execute(_memory("a"))  # "b" was erased: no row left
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, "
        f"status, version) VALUES ('{ID['f']}', 'o', 'user', 'u', 'op', 'in_progress', 1)"
    )
    rows = [
        store.ref_row(
            org="o",
            namespace="n",
            memory_id=ID[n],
            memory_key=f"k-{n}",
            ref="12",
            written_at=datetime(2026, 12, 1),
        )
        for n in "ab"
    ]
    await store.insert(rows, ch=ch)
    assert [key for key, _, _ in await _left(ch)] == ["k-a"]


async def test_the_ref_sweep_drops_gone_memories_and_old_tombstones(tmp_path: Any) -> None:
    ch = _kept(tmp_path)
    for statement in (
        _memory("a"),
        _memory("b", gone=True),
        _ref("a", "12", 1),
        _ref("a", "13", 1),
        _ref("a", "13", 2, gone="now() - INTERVAL 30 DAY"),  # long tombstoned
        _ref("a", "14", 1),
        _ref("a", "14", 2, gone="now()"),  # tombstoned today: kept a while
        _ref("b", "12", 1),  # a deleted memory's
        _ref("c", "12", 1),  # an erased memory's
    ):
        await ch.execute(statement)
    nxt, dropped = await sweep_page(None, 10, table=store.TABLE, ch=ch)
    assert (nxt, dropped) == (None, 2)
    # the tombstone of today stays, and so would the versions under it
    assert await _left(ch) == [("k-a", "12", 1), ("k-a", "14", 2)]


async def test_sweep_drops_refs_of_a_retained_out_memory(tmp_path: Any) -> None:
    """A memory that left by retention or a mutation has no row: its refs go."""
    ch = _kept(tmp_path)
    await ch.execute(_ref("e", "12", 1))
    assert await sweep_page(None, 10, table=store.TABLE, ch=ch) == (None, 1)
    assert await _left(ch) == []
