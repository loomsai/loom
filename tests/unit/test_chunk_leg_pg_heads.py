"""Under Postgres, memory.search reads no `loom.memory FINAL`: the chunk leg judges and
dates its chunks' parents by their heads, `include_usage` reads the heads' counters and
the set-chunk values the heads' values. On ClickHouse every statement stays as it was.

The chunk leg's lists match in both modes: `test_both_modes_serve_the_same_chunks` runs
each mode's statements on clickhouse-local over one fixture, the Postgres heads faked
from the same rows (the head reads themselves are checked against a real Postgres in
`tests/integration/test_search_heads_pg.py`)."""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any, NamedTuple

import pytest

from server.core import pg
from server.memory.domain.search_types import RowKey
from server.memory.store import pg_memory
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_memory_search_service import StubCH, _q


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)


class _Stored(NamedTuple):
    status: str
    deleted: bool
    anchor: datetime | None
    valid: datetime | None


class _Heads:
    """`pg_memory.parent_heads` over a fixed set of heads, recording the keys read: each
    exact key's head, and each key's newest dates over its live heads."""

    def __init__(self, heads: dict[tuple[str, str, str, str], _Stored]) -> None:
        self.heads = heads
        self.reads: list[list[tuple[str, str, str, str]]] = []
        self.dated: list[list[str]] = []

    async def __call__(self, org: str, namespace: str, keys: Any, memory_keys: Any) -> Any:
        self.reads.append(sorted(keys))
        self.dated.append(sorted(memory_keys))
        found = {
            k: pg_memory.ParentHead(h.status, h.deleted) for k, h in self.heads.items() if k in keys
        }
        dates = {}
        for key in memory_keys:
            live = [h for k, h in self.heads.items() if k[3] == key and not h.deleted]
            if live:
                dates[key] = pg_memory.KeyDates(
                    max((h.anchor for h in live if h.anchor), default=None),
                    max((h.valid for h in live if h.valid), default=None),
                )
        return pg_memory.ParentRead(found, dates)


def _head(
    status: str = "active",
    *,
    deleted: bool = False,
    anchor: datetime | None = None,
    valid: datetime | None = None,
) -> _Stored:
    return _Stored(status, deleted, anchor, valid)


def _cand(session: str, index: int, parent: str, distance: float, user: str = "u") -> Any:
    return {
        "agent": "bot",
        "user_id": user,
        "session_id": session,
        "chunk_index": index,
        "parent_memory_key": parent,
        "distance": distance,
    }


def _row(session: str, index: int, parent: str, distance: float, **extra: Any) -> Any:
    return {
        **_cand(session, index, parent, distance),
        "memory_key": f"chunk:{session}:{index}",
        "memory_type": "episodic",
        "content_excerpt": "harbor binoculars",
        "content_full": "harbor binoculars",
        "content_sha256": "x",
        "entity_overlap_count": 0,
        "is_neighbor": 0,
        "session_date": "1970-01-01 00:00:00",
        **extra,
    }


async def _leg(ch: Any, **q: Any) -> Any:
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    query = _q(entity_filter=[], query_text="harbor binoculars", **q)
    return await _search_memory_chunks(ch, query, {"q": query.query_vec})


# ---------------------------------------------------------------- the statements


@pytest.mark.asyncio
async def test_postgres_chunk_statements_read_no_memory_and_no_parent_dates(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_memory, "parent_heads", _Heads({}))
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 3, "p", 0.1)], []]
    await _leg(ch, top_k=5)

    (sql1, p1), (sql2, _p2) = ch.query_all_calls
    for sql in (sql1, sql2):
        assert "loom.memory FINAL" not in sql
        assert "loom.memory_embeddings" not in sql  # no parent dates, and no hard tags
    assert "c.agent AS agent" in sql1 and "c.user_id AS user_id" in sql1
    assert "pd_memory_key" not in sql2
    assert "AS session_date" in sql2 and "ss.ss_session_id = c.session_id" in sql2
    assert p1["chunk_limit"] == 30


@pytest.mark.asyncio
async def test_clickhouse_chunk_statements_keep_the_parent_filter_and_its_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_postgres(*args: Any) -> Any:
        raise AssertionError("a ClickHouse search reads no Postgres head")

    monkeypatch.setattr(pg_memory, "parent_heads", no_postgres, raising=False)
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 3, "p", 0.1)], []]
    await _leg(ch, top_k=5)

    (sql1, _p1), (sql2, _p2) = ch.query_all_calls
    for sql in (sql1, sql2):
        assert "NOT IN (SELECT agent, if(user_id = '', '-', user_id)" in sql
        assert "FROM loom.memory FINAL" in sql
    assert "c.agent AS agent" not in sql1
    assert ") AS pd ON pd.pd_memory_key = c.parent_memory_key" in sql2
    assert "toString(coalesce(ss.session_date, pd.temporal_anchor, toDateTime(0)))" in sql2


@pytest.mark.asyncio
async def test_hard_tags_still_need_a_tagged_parent_under_postgres(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_memory, "parent_heads", _Heads({}))
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 3, "p", 0.1)], []]
    await _leg(ch, top_k=5, tags=["workflow:w"])

    for sql, params in ch.query_all_calls:
        assert "c.parent_memory_key IN (SELECT memory_key FROM loom.memory_embeddings FINAL" in sql
        assert "loom.memory FINAL" not in sql
        assert params["tags"] == ["workflow:w"]


# ---------------------------------------------------------------- the head reads


@pytest.mark.asyncio
async def test_an_unserved_parent_drops_its_chunks_and_a_headless_parent_stays(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads(
        {
            ("bot", "u", "s1", "gone"): _head("superseded"),
            ("bot", "u", "s2", "deleted"): _head(deleted=True),
            ("bot", "u", "s3", "live"): _head(),
            # an anonymous user stored blank: the chunk's '-' matches it
            ("bot", "", "s5", "rejected"): _head("rejected"),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [
        [
            _cand("s1", 0, "gone", 0.1),
            _cand("s2", 0, "deleted", 0.2),
            _cand("s3", 0, "live", 0.3),
            _cand("s4", 0, "orphan", 0.4),
            _cand("s5", 0, "rejected", 0.5, user="-"),
        ],
        [],
    ]
    await _leg(ch, top_k=5)

    assert len(heads.reads) == 1  # one read for every candidate's parent
    assert ("bot", "", "s5", "rejected") in heads.reads[0]
    assert ("bot", "-", "s5", "rejected") in heads.reads[0]
    _sql2, p2 = ch.query_all_calls[1]
    assert p2["cand_sess"] == ["s3", "s4"]


@pytest.mark.asyncio
async def test_stage_one_runs_again_at_double_its_limit_reading_new_parents_only(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # top_k 1: stage 2's LIMIT is 3 and stage 1's 6
    gone = [_cand(f"g{i}", 0, f"gone{i}", 0.01 * i) for i in range(4)]
    live = [_cand(f"l{i}", 0, f"live{i}", 0.1 + 0.01 * i) for i in range(6)]
    heads = _Heads({("bot", "u", f"g{i}", f"gone{i}"): _head("superseded") for i in range(4)})
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [(gone + live)[:6], gone + live, []]
    await _leg(ch, top_k=1)

    (_s1, first), (_s2, second), (_s3, stage2) = ch.query_all_calls
    assert (first["chunk_limit"], second["chunk_limit"]) == (6, 12)
    assert [p for _a, _u, _s, p in heads.reads[1]] == ["live2", "live3", "live4", "live5"]
    assert heads.dated[1] == ["live2", "live3", "live4", "live5"]
    # the rerun's first six served candidates, as ClickHouse's own filter keeps them
    assert stage2["cand_sess"] == [f"l{i}" for i in range(6)]


@pytest.mark.asyncio
async def test_stage_one_stops_running_again_at_eight_times_its_limit(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # every chunk of the scope is under a retired parent; top_k 1: stage 1's LIMIT is 6
    gone = [_cand(f"g{i}", 0, f"gone{i}", 0.001 * i) for i in range(100)]
    heads = _Heads({("bot", "u", f"g{i}", f"gone{i}"): _head("superseded") for i in range(100)})
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [gone[:6], gone[:12], gone[:24], gone[:48], gone[:96]]
    assert await _leg(ch, top_k=1) == []

    assert [p["chunk_limit"] for _sql, p in ch.query_all_calls] == [6, 12, 24, 48]
    assert sum(len(read) for read in heads.reads) == 48  # each parent read once


@pytest.mark.asyncio
async def test_a_short_stage_one_does_not_run_again(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads({("bot", "u", "g", "gone"): _head("superseded")})
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [[_cand("g", 0, "gone", 0.1), _cand("l", 0, "live", 0.2)], []]
    await _leg(ch, top_k=1)

    assert len(ch.query_all_calls) == 2
    assert ch.query_all_calls[1][1]["cand_sess"] == ["l"]


@pytest.mark.asyncio
async def test_window_rows_are_judged_in_one_read_after_the_windows(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads(
        {
            ("bot", "u", "s1", "live"): _head(anchor=datetime(2025, 1, 2, 3, 4, 5)),
            ("bot", "u", "s1", "gone"): _head("superseded"),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [
        [_cand("s1", 0, "live", 0.1)],
        [
            _row("s1", 0, "live", 0.1),
            _row("s1", 1, "gone", 0.15, is_neighbor=1),
            _row("s2", 0, "orphan", 0.2, is_neighbor=1),
        ],
    ]
    hits = await _leg(ch, top_k=5)

    assert [r for read in heads.reads for r in read] == [
        ("bot", "u", "s1", "live"),
        ("bot", "u", "s1", "gone"),
    ]
    assert len(heads.reads) == 2
    assert [h.memory_key for h in hits] == ["chunk:s1:0"]
    assert (hits[0].temporal_anchor, hits[0].valid_at) == ("2025-01-02 03:04:05", "")


@pytest.mark.asyncio
async def test_a_chunk_is_dated_by_its_session_digest_else_its_parent_key(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = _Heads(
        {
            ("bot", "u", "s1", "p"): _head(anchor=datetime(2025, 1, 2, 3, 4, 5)),
            # another session's copy of the key is newer, a deleted one newer still
            ("bot", "u", "s3", "p"): _head(
                "superseded", anchor=datetime(2025, 2, 1), valid=datetime(2025, 2, 2)
            ),
            ("bot", "u", "s4", "p"): _head(deleted=True, anchor=datetime(2026, 1, 1)),
            # the memory.set row whose value was cut into the chunks of memory.set:k
            ("bot", "u", "s1", "k"): _head(anchor=datetime(2025, 3, 1), valid=datetime(2025, 3, 2)),
        }
    )
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    ch = StubCH()
    ch.query_all_returns += [
        [_cand("s1", 0, "p", 0.1), _cand("s2", 0, "p", 0.2), _cand("memory.set:k", 0, "k", 0.3)],
        [
            _row("s1", 0, "p", 0.1),
            _row("s2", 0, "p", 0.2, session_date="2024-06-01 00:00:00"),
            _row("memory.set:k", 0, "k", 0.3),
        ],
    ]
    hits = await _leg(ch, top_k=5)

    dates = {h.memory_key: (h.temporal_anchor, h.valid_at) for h in hits}
    assert dates == {
        "chunk:s1:0": ("2025-02-01 00:00:00", "2025-02-02 00:00:00"),
        "chunk:s2:0": ("2024-06-01 00:00:00", "2024-06-01 00:00:00"),
        "chunk:memory.set:k:0": ("2025-03-01 00:00:00", "2025-03-02 00:00:00"),
    }
    assert heads.dated == [["k", "p"]]  # each key's dates are read once


@pytest.mark.asyncio
async def test_a_failed_head_read_drops_the_leg(
    postgres: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.observability import degradations

    async def down(*args: Any) -> Any:
        raise pg.PostgresUnavailableError("down")

    monkeypatch.setattr(pg_memory, "parent_heads", down)
    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda op, reason, err=None: noted.append(reason))
    ch = StubCH()
    ch.query_all_returns += [[_cand("s1", 0, "p", 0.1)]]
    with caplog.at_level(logging.WARNING, logger="server.memory.app.retrieval"):
        assert await _leg(ch, top_k=5) == []
    assert noted == ["chunk_leg_dropped"] and len(ch.query_all_calls) == 1
    # named as the Postgres read it was, not as a failed chunk statement
    assert [r.getMessage() for r in caplog.records] == [
        "chunk leg: parent heads read failed, chunk_leg_dropped: down"
    ]


# ---------------------------------------------------------------- both modes alike

_ORG, _NS, _MODEL = "o", "n", "m"


def _vector(cos: float) -> str:
    """A 3072-wide vector at cosine `cos` from the query's first axis."""
    rest = ",".join(["0"] * 3070)
    return f"[{cos},{math.sqrt(1 - cos * cos)},{rest}]"


_QUERY = [1.0] + [0.0] * 3071

# (session, key, status, deleted, temporal_anchor, valid_at); user 'u' unless blank
_PARENTS = [
    ("s1", "live", "active", False, "2025-01-02 03:04:05", "2025-01-03 00:00:00"),
    ("s1", "gone1", "superseded", False, None, None),
    ("s2", "gone", "superseded", False, None, None),
    ("s4", "deleted", "active", True, None, None),
    ("s5", "live2", "active", False, "2025-02-01 00:00:00", None),
    ("s6", "blank", "rejected", False, None, None),
    ("s7", "dup", "duplicate", False, None, None),
    ("s8", "near", "active", False, None, None),
    # the memory.set row whose value was cut into the chunks of session memory.set:setkey
    ("s11", "setkey", "active", False, "2025-03-01 00:00:00", "2025-03-02 00:00:00"),
    # a key held in three sessions: the chunk of s10 takes the newest live copy's dates
    ("s10", "shared", "active", False, "2025-04-01 00:00:00", None),
    ("s12", "shared", "superseded", False, "2025-05-01 00:00:00", "2025-05-02 00:00:00"),
    ("s13", "shared", "active", True, "2025-06-01 00:00:00", "2025-06-02 00:00:00"),
]
# (session, index, parent, cosine, user)
_CHUNKS = [
    ("s2", 0, "gone", 0.99, "u"),
    ("s4", 0, "deleted", 0.985, "u"),
    ("s7", 0, "dup", 0.98, "u"),
    ("s6", 0, "blank", 0.975, ""),  # a blank user matches its parent's '-'
    ("s1", 0, "live", 0.97, "u"),
    # far enough that only the window read meets its retired parent
    ("s1", 1, "gone1", 0.1, "u"),
    ("memory.set:setkey", 0, "setkey", 0.965, "u"),
    ("s3", 0, "orphan", 0.96, "u"),
    ("s10", 0, "shared", 0.955, "u"),
    ("s5", 0, "live2", 0.95, "u"),
    ("s8", 0, "near", 0.94, "u"),
    *[("s9", i, "orphan", 0.3 - 0.01 * i, "u") for i in range(20)],
]


# What the leg serves of them at top_k 2, in both modes: the set chunk and s10's chunk
# take their keys' newest live dates.
_SERVED = [
    ("chunk:s1:0", "2025-01-02 03:04:05", "2025-01-03 00:00:00"),
    ("chunk:memory.set:setkey:0", "2025-03-01 00:00:00", "2025-03-02 00:00:00"),
    ("chunk:s3:0", "", ""),
    ("chunk:s10:0", "2025-05-01 00:00:00", "2025-05-02 00:00:00"),
    ("chunk:s5:0", "2024-06-01 00:00:00", "2024-06-01 00:00:00"),
    ("chunk:s8:0", "", ""),
]


def _user(session: str) -> str:
    return "-" if session == "s6" else "u"


def _setup() -> list[str]:
    def when(text: str | None) -> str:
        return f"'{text}'" if text else "NULL"

    out = [
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_chunks"),
        ddl("memory_embeddings"),
        ddl("session_summaries"),
    ]
    for session, key, status, deleted, anchor, valid in _PARENTS:
        identity = f"'{_ORG}', '{_NS}', 'bot', '{_user(session)}', '{session}', '{key}'"
        tomb = "'2025-01-01 00:00:00'" if deleted else "NULL"
        out.append(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "memory_type, value, status, tombstoned_at, temporal_anchor, valid_at) VALUES "
            f"({identity}, 'semantic', 'v', '{status}', {tomb}, {when(anchor)}, {when(valid)})"
        )
        out.append(
            "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding, "
            "embedding_model, embedding_dim, status, tombstoned_at, temporal_anchor, valid_at) "
            f"VALUES ({identity}, 'semantic', 'private', 'v', {_vector(0.1)}, {_vector(0.1)}, "
            f"'{_MODEL}', 3072, '{status}', {tomb}, {when(anchor)}, {when(valid)})"
        )
    for session, index, parent, cos, user in _CHUNKS:
        out.append(
            "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, "
            "chunk_index, content_sha256, content, embedding, embedding_model, embedding_dim, "
            f"parent_memory_key) VALUES ('{_ORG}', '{_NS}', 'bot', '{user}', '{session}', "
            f"{index}, repeat('a', 64), 'harbor binoculars {session} {index}', {_vector(cos)}, "
            f"'{_MODEL}', 3072, '{parent}')"
        )
    out.append(
        "INSERT INTO loom.session_summaries (org, namespace, session_id, summary_text, "
        "summary_embedding, embedding_model, embedding_dim, valid_at) VALUES "
        f"('{_ORG}', '{_NS}', 's5', 'd', {_vector(0.1)}, '{_MODEL}', 3072, '2024-06-01 00:00:00')"
    )
    return out


def _fixture_heads() -> _Heads:
    def at(text: str | None) -> datetime | None:
        return datetime.fromisoformat(text) if text else None

    return _Heads(
        {
            ("bot", _user(session), session, key): _head(
                status, deleted=deleted, anchor=at(anchor), valid=at(valid)
            )
            for session, key, status, deleted, anchor, valid in _PARENTS
        }
    )


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_both_modes_serve_the_same_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    ch = LocalCH(*_setup())
    q = _q(
        org=_ORG,
        namespace=_NS,
        embedding_model=_MODEL,
        query_vec=_QUERY,
        entity_filter=[],
        query_text="harbor binoculars",
        top_k=2,
    )

    async def served() -> list[tuple[str, str, str, float]]:
        hits = await _search_memory_chunks(ch, q, {"q": _QUERY})
        return [(h.memory_key, h.temporal_anchor, h.valid_at, round(h.rank_score, 5)) for h in hits]

    on_clickhouse = await served()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    heads = _fixture_heads()
    monkeypatch.setattr(pg_memory, "parent_heads", heads)
    on_postgres = await served()

    assert on_postgres == on_clickhouse
    assert [(key, anchor, valid) for key, anchor, valid, _ in on_clickhouse] == _SERVED
    # Stage 1's first twelve held four unserved parents, so it ran again at twenty-four,
    # which met no new parent; the window row s1:1, whose parent is retired, was judged
    # in one read after the windows.
    assert len(heads.reads) == 2
    assert heads.reads[1] == [("bot", "u", "s1", "gone1")]


# ---------------------------------------------------------------- include_usage


class _UsageCH:
    """ClickHouse for `_fill_hit_usage`: answers by statement, records each."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.calls.append(sql)
        if "FROM loom.memory FINAL" in sql:
            return self.rows
        if "memory_usage_events" in sql:
            return [{"namespace": "n", "mid": "a", "used_count": 2, "evidence_count": 1}]
        return []


_USAGE_ROW = {
    "namespace": "n",
    "memory_key": "k1",
    "mids": ["a", "b"],
    "pinned": 1,
    "evidence_count": 4,
    "reinforcement_base": 3,
}


async def _usage(monkeypatch: pytest.MonkeyPatch, ch: _UsageCH) -> Any:
    from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
    from server.memory.app.search import payload

    monkeypatch.setattr(payload, "get_client", lambda: ch)
    hit = _MemorySearchHit(
        memory_key="k1",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.1,
        similarity=0.9,
        namespace="n",
    )
    read = MemorySearchInput(
        org="o",
        namespace="n",
        query="q",
        include_usage=True,
        user_id="u1",
        session_id="s1",
        read_scope="own_session",
    )
    assert await payload._fill_hit_usage([hit], read, ["n"]) == 1
    return (hit.used_count, hit.evidence_count, hit.reinforcement_count, hit.pinned)


@pytest.mark.asyncio
async def test_postgres_usage_rows_come_from_the_heads(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Any] = []

    async def usage_rows(org: str, nss: Any, keys: Any, **scope: Any) -> Any:
        asked.append((org, nss, keys, scope))
        return [_USAGE_ROW]

    monkeypatch.setattr(pg_memory, "usage_rows", usage_rows)
    ch = _UsageCH([])
    served = await _usage(monkeypatch, ch)

    assert asked == [("o", ["n"], ["k1"], {"user_id": "u1", "session_id": "s1"})]
    assert not any("loom.memory FINAL" in sql for sql in ch.calls)
    assert any("memory_usage_events" in sql for sql in ch.calls)  # the ledger stays
    # what the ClickHouse statement's row gives
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert served == await _usage(monkeypatch, _UsageCH([_USAGE_ROW])) == (2, 4, 3, True)


@pytest.mark.asyncio
async def test_clickhouse_usage_rows_keep_their_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_postgres(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a ClickHouse search reads no Postgres head")

    monkeypatch.setattr(pg_memory, "usage_rows", no_postgres, raising=False)
    ch = _UsageCH([_USAGE_ROW])
    await _usage(monkeypatch, ch)
    rows_sql = ch.calls[0]
    assert "FROM loom.memory FINAL" in rows_sql
    assert "AND user_id = {uid:String} AND session_id = {sid:String}" in rows_sql


# ---------------------------------------------------------------- set-chunk values


@pytest.mark.asyncio
async def test_postgres_set_chunk_values_come_from_the_heads(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.retrieval.pool import _row_values

    asked: list[Any] = []

    async def heads_by_keys(keys: Any, **kwargs: Any) -> Any:
        asked.append(sorted(keys))
        return {
            ("o", "ns", "bot", "u", "s1", "k"): {
                "agent": "bot",
                "user_id": "u",
                "session_id": "s1",
                "memory_key": "k",
                "value": "long value",
                "memory_type": "semantic",
            }
        }

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    ch = StubCH()
    rows = [
        {"agent": "bot", "user_id": "u", "session_id": "s1", "memory_key": "k"},
        {"agent": "bot", "user_id": "u", "session_id": "s2", "memory_key": "k"},
    ]
    values = await _row_values(ch, _q(org="o"), rows)

    assert ch.query_all_calls == []
    assert asked == [[("o", "ns", "bot", "u", "s1", "k"), ("o", "ns", "bot", "u", "s2", "k")]]
    assert values == {RowKey("ns", "bot", "u", "s1", "k"): ("long value", "semantic")}


@pytest.mark.asyncio
async def test_clickhouse_set_chunk_values_keep_their_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.retrieval.pool import _row_values

    async def no_postgres(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a ClickHouse search reads no Postgres head")

    monkeypatch.setattr(pg_memory, "heads_by_keys", no_postgres, raising=False)
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {
                "agent": "bot",
                "user_id": "u",
                "session_id": "s1",
                "memory_key": "k",
                "value": "long value",
                "memory_type": "semantic",
            }
        ]
    )
    rows = [{"agent": "bot", "user_id": "u", "session_id": "s1", "memory_key": "k"}]
    values = await _row_values(ch, _q(org="o"), rows)

    ((sql, _params),) = ch.query_all_calls
    assert "FROM loom.memory FINAL" in sql
    assert values == {RowKey("ns", "bot", "u", "s1", "k"): ("long value", "semantic")}
