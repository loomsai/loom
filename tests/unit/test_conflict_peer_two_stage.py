"""The write-time conflict peer read is two statements — stage
A ranks the namespace's vectors alone (the shape the Quantized codec answers
codes-first), stage B reads the candidates' rows by sort key with the row-side
filters — and it answers exactly what the one-statement join answered. A
Postgres-authority set's stage B reads the candidates' heads instead."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest

from server.memory.app import conflicts as cf
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.store import conflict_candidates as conflict_candidates

_BASE = {
    "org": "o",
    "ns": "n",
    "mt": "semantic",
    "self_key": "me",
    "emb": [0.1, 0.2],
    "max_dist": 0.3,
    "dim": 2,
}


class _TwoStageCH:
    """Vectors (stage A) and live rows (stage B) kept apart, as in ClickHouse:
    a vector whose row is superseded / another type is in `vectors` only."""

    def __init__(self, vectors: list[tuple[str, float]], live: set[str]) -> None:
        self.vectors = sorted(vectors, key=lambda v: v[1])
        self.live = live
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = params or {}
        self.calls.append((sql, params))
        if "loom.memory_embeddings FINAL" in sql and "JOIN" not in sql:
            return [
                {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": k, "dist": d}
                for k, d in self.vectors[: int(params["k"])]
            ]
        if "{ids:Array(Tuple" in sql:
            return [
                {
                    "memory_id": f"id-{k}",
                    "memory_key": k,
                    "value": f"v {k}",
                    "pinned": False,
                    "agent": a,
                    "user_id": u,
                    "session_id": s,
                    "run_id": "-",
                    "valid_at": None,
                    "scope_tags": [],
                }
                for (a, u, s, k) in params["ids"]
                if k in self.live
            ]
        raise AssertionError(f"unexpected statement: {sql[:80]}")


def _run(ch: _TwoStageCH) -> list[dict[str, Any]]:
    return asyncio.run(cf.nearest_peer_rows(ch, dict(_BASE), write_scope=EVERYWHERE_KEY))


def test_the_nearest_live_rows_come_back_nearest_first_ties_by_key() -> None:
    ch = _TwoStageCH([("b", 0.10), ("a", 0.10), ("c", 0.05), ("far", 0.9)], {"a", "b", "c", "far"})
    out = _run(ch)
    assert [r["memory_key"] for r in out] == ["c", "a", "b"]
    assert all(r["dist"] <= 0.3 for r in out) and len(ch.calls) == 2


def test_rows_the_row_filters_drop_widen_stage_a_until_ten_survive() -> None:
    """40 vectors of superseded / other-type rows sit nearest; the join would
    skip them and still return the next ten live peers — so must this."""
    dead = [(f"dead{i:02d}", 0.01 + i * 0.001) for i in range(40)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(12)]
    ch = _TwoStageCH(dead + alive, {k for k, _ in alive})
    out = _run(ch)
    assert [r["memory_key"] for r in out] == [f"live{i:02d}" for i in range(10)]
    ks = [p["k"] for sql, p in ch.calls if "k" in p]
    assert ks == [32, 128], "one widening round, x4"


def test_a_candidate_past_max_dist_ends_the_search() -> None:
    ch = _TwoStageCH([("x", 0.1), ("y", 0.5)] + [(f"z{i}", 0.6) for i in range(40)], {"x"})
    assert [r["memory_key"] for r in _run(ch)] == ["x"]
    assert sum(1 for _, p in ch.calls if "k" in p) == 1, "no widening once past the ceiling"


def test_the_widening_cap_falls_back_to_the_join(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _TwoStageCH([(f"d{i:04d}", 0.01) for i in range(3000)], set())
    joined: list[dict[str, Any]] = []

    async def _joined(
        ch_: Any, params: dict[str, Any], in_scope: str = "", limit: int = 10
    ) -> list[dict[str, Any]]:
        joined.append(params)
        return [{"memory_key": "from-join", "dist": 0.02}]

    monkeypatch.setattr(cf, "_peer_rows_joined", _joined)
    assert _run(ch) == [{"memory_key": "from-join", "dist": 0.02}] and joined


def test_the_gates_own_stage_a_reads_every_type() -> None:
    assert "memory_type" not in conflict_candidates._peer_candidates_sql(32)


def test_the_pinned_arm_takes_type_from_the_memory_row_never_the_vector() -> None:
    sql = conflict_candidates.pinned_peers_sql()
    assert "m.pinned = 1" in sql and "m.memory_type" in sql
    # Every type read is the memory row's (`m.`); a bare one would be the vector row's.
    assert not re.search(r"(?<![.\w])memory_type", sql)
    assert "LIMIT 10" in sql


def test_stage_a_keeps_the_codes_first_shape_and_never_decodes_the_column() -> None:
    sql = conflict_candidates._peer_candidates_sql(32)
    assert "ORDER BY dist ASC" in sql and "LIMIT {k:UInt32}" in sql
    assert "embedding.size0 = {dim:UInt16}" in sql
    # length()/notEmpty() read the full-precision column: codes-first off.
    assert "length(embedding)" not in sql and "notEmpty(embedding)" not in sql
    assert "value" not in sql and "JOIN" not in sql
    assert "memory_key != {self_key:String}" in sql
    rows = conflict_candidates._PEER_ROWS_SQL
    assert "PREWHERE" in rows and "memory_type = {mt:String}" in rows
    assert "status IN ('active', 'conflicted')" in rows and "tombstoned_at IS NULL" in rows


def test_the_joined_fallback_takes_the_callers_limit() -> None:
    seen: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            seen.append(sql)
            return []

    asyncio.run(cf._peer_rows_joined(_CH(), dict(_BASE), limit=7))
    asyncio.run(cf._peer_rows_joined(_CH(), dict(_BASE)))
    assert "LIMIT 7" in seen[0] and f"LIMIT {cf.PEER_LIMIT}" in seen[1]


def test_a_renamed_key_is_excluded_by_every_peer_statement_and_only_when_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The destination write of a move stands for the row it renames. A peer statement
    that leaves the clause out weighs that row, and the write merges into it."""
    renaming = {**_BASE, "renamed_key": "old"}
    joined: list[str] = []

    async def _joined(
        ch_: Any, params: dict[str, Any], in_scope: str = "", limit: int = 10
    ) -> list[dict[str, Any]]:
        joined.append(in_scope)
        return []

    monkeypatch.setattr(cf, "_peer_rows_joined", _joined)
    for params, clause, aliased in (
        (
            renaming,
            " AND memory_key != {renamed_key:String}",
            " AND m.memory_key != {renamed_key:String}",
        ),
        (dict(_BASE), "", ""),
    ):
        ch = _TwoStageCH([(f"d{i:04d}", 0.01) for i in range(3000)], set())
        asyncio.run(cf.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY))
        stage_a = [sql for sql, p in ch.calls if "k" in p]
        assert stage_a and all(("{renamed_key:String}" in sql) == bool(clause) for sql in stage_a)
        assert clause in stage_a[0] and "memory_key != {self_key:String}" in stage_a[0]
        assert conflict_candidates.not_renamed_key(params) == clause
        assert joined.pop() == aliased
        pinned = conflict_candidates.pinned_peers_sql(
            conflict_candidates.not_renamed_key(params, "m")
        )
        # Both reads of the pinned rows: the keys whose vectors are read, and the rows.
        assert pinned.count("m.memory_key != {renamed_key:String}") == (2 if clause else 0)
        assert pinned.count("m.memory_key != {self_key:String}") == 2


def test_the_pinned_arm_of_a_check_inside_a_move_excludes_the_renamed_key() -> None:
    """`_own_keys` names the renamed key only inside `renaming`, and the pinned
    statement a narrowed writer adds carries its clause."""
    seen: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            seen.append((sql, params))
            return []

    assert cf._own_keys("new") == {"self_key": "new"}
    with cf.renaming("old"):
        params = {**_BASE, **cf._own_keys("new")}
        asyncio.run(cf._foreign_pinned_rows(_CH(), params, None, write_scope=EVERYWHERE_KEY))
    assert cf._own_keys("new") == {"self_key": "new"}
    (sql, sent), *_ = seen
    assert (sent["self_key"], sent["renamed_key"]) == ("new", "old")
    assert "m.memory_key != {renamed_key:String}" in sql


def _head(key: str, **more: Any) -> dict[str, Any]:
    """A candidate's Postgres head: live, active, of the write's type, embedded."""
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": f"id-{key}",
        "memory_type": "semantic",
        "status": "active",
        "value": f"v {key}",
        "pinned": 0,
        "run_id": "-",
        "valid_at": None,
        "tags": [],
        "sensitivity": "",
        "redacted_at": None,
        "tombstoned_at": None,
        **more,
    }


def _from_heads(
    monkeypatch: pytest.MonkeyPatch, ch: _TwoStageCH, heads: dict[str, dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[tuple[str, ...]]]:
    """`nearest_peer_rows` with stage B from `heads` (a deleted head is absent, as
    `heads_by_keys` leaves it out), and the keys it asked for."""
    from server.memory.store import pg_memory

    asked: list[tuple[str, ...]] = []

    async def heads_by_keys(keys: list[tuple[str, ...]], **_kw: Any) -> dict[Any, Any]:
        asked.extend(keys)
        return {k: heads[k[5]] for k in keys if k[5] in heads}

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    out = asyncio.run(
        cf.nearest_peer_rows(ch, dict(_BASE), write_scope=EVERYWHERE_KEY, from_heads=True)
    )
    return out, asked


def test_stage_b_from_the_heads_keeps_what_the_row_statement_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads of the candidates inside the reach, in place of the `loom.memory` read:
    another type, a retired head, a deleted one, one with no search document and one of
    another scope key are left out, and a head's stage and scope tags are read as the
    statement's SQL twins compute them."""
    near = ["keep", "idea", "other_type", "retired", "high", "gone", "session"]
    ch = _TwoStageCH([(k, 0.01 * (i + 1)) for i, k in enumerate(near)] + [("far", 0.9)], set())
    heads = {
        "keep": _head("keep", status="conflicted"),
        "idea": _head("idea", tags=["decision:proposed"]),
        "other_type": _head("other_type", memory_type="procedural"),
        "retired": _head("retired", status="superseded"),
        "high": _head("high", sensitivity="high"),
        "session": _head("session", tags=["scope:session"]),
    }
    out, asked = _from_heads(monkeypatch, ch, heads)
    assert [r["memory_key"] for r in out] == ["keep", "idea"]
    assert [(r["undecided"], r["scope_tags"], r["dist"]) for r in out] == [
        (False, [], 0.01),
        (True, [], 0.02),
    ]
    assert out[0]["memory_id"] == "id-keep" and out[0]["value"] == "v keep"
    assert [k[5] for k in asked] == near, "every candidate inside the reach, none past it"
    assert len(ch.calls) == 1 and "{ids:" not in ch.calls[0][0], "no row read in ClickHouse"


def test_dropped_heads_widen_stage_a(monkeypatch: pytest.MonkeyPatch) -> None:
    """Candidates whose heads stage B drops widen stage A (x4), as dropped rows do."""
    dead = [(f"dead{i:02d}", 0.01 + i * 0.001) for i in range(40)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(12)]
    ch = _TwoStageCH(dead + alive, set())
    heads = {k: _head(k) for k, _ in alive}
    out, _asked = _from_heads(monkeypatch, ch, heads)
    assert [r["memory_key"] for r in out] == [f"live{i:02d}" for i in range(10)]
    assert [p["k"] for _, p in ch.calls] == [32, 128], "one widening round, x4"
