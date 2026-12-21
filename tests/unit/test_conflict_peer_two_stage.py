"""The write-time conflict peer read is two statements, each sent once — stage A
takes at most `memory_conflict_candidates_max` of the namespace's nearest vectors from
its serving vector method (the shape the Quantized codec answers codes-first), stage B
reads the candidates' rows by sort key with the row-side filters. It never widens and
never scans the scope; the conflict gate reads the scope's pinned rows past a page that
was all inside the reach and left places empty. A Postgres-authority set's stage B reads
the candidates' heads instead."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.vectors.index import state as index_state
from server.memory.app import conflicts as cf
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.store import conflict_candidates as conflict_candidates
from server.settings import Settings, settings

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
    a vector whose row is superseded / another type is in `vectors` only. `pinned`:
    the pinned rows of the write's type the pinned statement finds, with distances.
    `shared`: promoted copies' vectors (`scope = 'shared'`, agent `_shared`), which a
    stage A that does not ask for private vectors reads too, and which have no row."""

    def __init__(
        self,
        vectors: list[tuple[str, float]],
        live: set[str],
        pinned: Sequence[tuple[str, float]] = (),
        shared: Sequence[tuple[str, float]] = (),
    ) -> None:
        self.vectors = [("a", k, d) for k, d in vectors]
        self.shared = [(SHARED_AGENT, k, d) for k, d in shared]
        self.live = live
        self.pinned = list(pinned)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = params or {}
        self.calls.append((sql, params))
        if "m.pinned = 1" in sql:
            return [
                {**_pinned_row(k), "dist": d}
                for k, d in self.pinned
                if d <= float(params["max_dist"])
            ]
        if "loom.memory_embeddings FINAL" in sql and "JOIN" not in sql:
            read = self.vectors if "scope = 'private'" in sql else self.vectors + self.shared
            return [
                {"agent": a, "user_id": "-", "session_id": "-", "memory_key": k, "dist": d}
                for a, k, d in sorted(read, key=lambda v: v[2])[: int(params["k"])]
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
                if a != SHARED_AGENT and k in self.live
            ]
        raise AssertionError(f"unexpected statement: {sql[:80]}")


def _pinned_row(key: str) -> dict[str, Any]:
    return {
        "memory_id": f"id-{key}",
        "memory_key": key,
        "value": f"v {key}",
        "pinned": 1,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "valid_at": None,
        "scope_tags": [],
    }


def _run(ch: _TwoStageCH) -> list[dict[str, Any]]:
    return asyncio.run(cf.nearest_peer_rows(ch, dict(_BASE), write_scope=EVERYWHERE_KEY))


def test_the_nearest_live_rows_come_back_nearest_first_ties_by_key() -> None:
    ch = _TwoStageCH([("b", 0.10), ("a", 0.10), ("c", 0.05), ("far", 0.9)], {"a", "b", "c", "far"})
    out = _run(ch)
    assert [r["memory_key"] for r in out] == ["c", "a", "b"]
    assert all(r["dist"] <= 0.3 for r in out) and len(ch.calls) == 2


def _stage_a(ch: _TwoStageCH) -> list[int]:
    return [p["k"] for sql, p in ch.calls if "k" in p]


def test_stage_a_reads_once_at_the_candidates_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vectors of superseded / other-type rows sit nearest: the write weighs the live
    peers among the first `memory_conflict_candidates_max` and reads no further."""
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 12)
    dead = [(f"dead{i:02d}", 0.01 + i * 0.001) for i in range(8)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(12)]
    ch = _TwoStageCH(dead + alive, {k for k, _ in alive})
    out = _run(ch)
    assert [r["memory_key"] for r in out] == [f"live{i:02d}" for i in range(4)]
    assert _stage_a(ch) == [12] and "LIMIT {k:UInt32}" in ch.calls[0][0]
    assert len(ch.calls) == 2 and len(ch.calls[1][1]["ids"]) == 12


def test_every_candidate_dead_answers_no_peer_after_one_read_of_each_stage() -> None:
    ch = _TwoStageCH([(f"d{i:04d}", 0.01) for i in range(3000)], set())
    assert _run(ch) == []
    assert _stage_a(ch) == [settings.memory_conflict_candidates_max]
    assert len(ch.calls) == 2, "no second stage A, no join"
    assert len(ch.calls[1][1]["ids"]) == settings.memory_conflict_candidates_max


def test_promoted_copies_near_the_write_leave_the_candidates_to_private_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A promoted copy's vector has no `loom.memory` row, so stage B never keeps it: a
    page of copies nearer than the live rows takes none of the candidates' places."""
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 12)
    copies = [(f"copy{i:02d}", 0.01 + i * 0.001) for i in range(12)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(4)]
    ch = _TwoStageCH(alive, {k for k, _ in alive}, shared=copies)
    assert [r["memory_key"] for r in _run(ch)] == [k for k, _ in alive]
    assert all(a == "a" for a, *_ in ch.calls[1][1]["ids"])


def test_a_candidate_past_max_dist_ends_the_search() -> None:
    ch = _TwoStageCH([("x", 0.1), ("y", 0.5)] + [(f"z{i}", 0.6) for i in range(40)], {"x"})
    assert [r["memory_key"] for r in _run(ch)] == ["x"]
    assert len(_stage_a(ch)) == 1
    assert ch.calls[1][1]["ids"] == [("a", "-", "-", "x")], "stage B reads the ones inside"


def _gate(monkeypatch: pytest.MonkeyPatch, ch: _TwoStageCH, user_id: str = "-") -> Any:
    """`check_on_commit` for a semantic write of `me` on `ch`, at threshold 0.85 with
    the resolver off, so the reach is a distance of 0.15."""

    async def threshold(*_a: Any, **_k: Any) -> float:
        return 0.85

    async def no_allowlist(*_a: Any, **_k: Any) -> dict[str, tuple[str, str]]:
        return {}

    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr(cf, "_resolve_threshold", threshold)
    monkeypatch.setattr(cf, "_allowlisted_keys", no_allowlist)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    return asyncio.run(
        cf.check_on_commit(
            org="o",
            namespace="n",
            agent="a",
            memory_type="semantic",
            memory_key="me",
            new_value="deploys go out on fridays",
            new_embedding=[0.1, 0.2],
            new_user_id=user_id,
            resolved_policy="auto_reinforce",
            resolved_duplicate_threshold=0.97,
            write_scope=EVERYWHERE_KEY,
        )
    )


def test_a_close_pinned_row_past_the_candidates_still_refuses_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sixty nearer vectors of another type fill the candidate page inside the reach, so
    stage B keeps none of them: the gate reads the scope's pinned rows past the page, and
    the close pinned row of the write's type refuses the write."""
    other_type = [(f"other{i:02d}", 0.01 + i * 0.001) for i in range(60)]
    ch = _TwoStageCH(other_type, set(), pinned=[("rule", 0.1), ("far_rule", 0.5)])
    res = _gate(monkeypatch, ch)
    assert res.verdict == "rejected" and res.pinned_blocker_id == "id-rule"
    pinned = [sql for sql, _ in ch.calls if "m.pinned = 1" in sql]
    assert len(pinned) == 1 and "user_id = {scope_uid:String}" not in pinned[0]
    assert _stage_a(ch) == [settings.memory_conflict_candidates_max]


def test_a_named_users_pinned_row_past_the_candidates_is_read_in_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that names its user reads its own pinned rows past a full page bounded to
    that user, beside the namespace's pinned rows for the foreign arm."""
    other_type = [(f"other{i:02d}", 0.01 + i * 0.001) for i in range(60)]
    ch = _TwoStageCH(other_type, set())
    _gate(monkeypatch, ch, user_id="alice")
    pinned = [(sql, p) for sql, p in ch.calls if "m.pinned = 1" in sql]
    scoped = [p for sql, p in pinned if "m.user_id = {scope_uid:String}" in sql]
    assert len(pinned) == 2 and len(scoped) == 1 and scoped[0]["scope_uid"] == "alice"


@pytest.mark.parametrize(
    ("vectors", "live"),
    [
        # the scope holds fewer vectors than the page: nothing lies past it
        ([(f"other{i}", 0.01) for i in range(5)], set()),
        # a candidate past the reach: every row past the page is farther
        ([(f"other{i:02d}", 0.01) for i in range(49)] + [("far", 0.5)], set()),
        # the page holds every peer the gate weighs
        ([(f"live{i:02d}", 0.01) for i in range(50)], {f"live{i:02d}" for i in range(50)}),
    ],
)
def test_the_pinned_rows_past_the_page_are_read_only_when_it_may_hide_one(
    monkeypatch: pytest.MonkeyPatch, vectors: list[tuple[str, float]], live: set[str]
) -> None:
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 50)
    ch = _TwoStageCH(vectors, live, pinned=[("rule", 0.1)])
    _gate(monkeypatch, ch)
    assert not [sql for sql, _ in ch.calls if "m.pinned = 1" in sql]


def test_a_read_without_pinned_never_reads_past_the_page() -> None:
    """Value-update links and key-identified types weigh no pinned row specially."""
    ch = _TwoStageCH([(f"other{i:02d}", 0.01) for i in range(60)], set(), pinned=[("rule", 0.1)])
    assert _run(ch) == [] and len(ch.calls) == 2


@pytest.mark.parametrize(("memory_type", "pinned_reads"), [("semantic", 1), ("decision", 0)])
def test_the_postgres_peer_read_reads_pinned_rows_past_the_page_as_the_gate_does(
    monkeypatch: pytest.MonkeyPatch, memory_type: str, pinned_reads: int
) -> None:
    """`peer_rows`, the Postgres authority's peer read, reads the pinned rows past a full
    page only for a type a pinned row refuses, as `_read_peers` does: a key-identified
    type sends no such statement."""
    ch = _TwoStageCH([(f"other{i:02d}", 0.01) for i in range(60)], set(), pinned=[("rule", 0.1)])
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    asyncio.run(
        cf.peer_rows(
            org="o",
            namespace="n",
            memory_type=memory_type,
            memory_key="me",
            embedding=[0.1, 0.2],
            max_distance=0.3,
            user_id="-",
            write_scope=EVERYWHERE_KEY,
        )
    )
    assert len([sql for sql, _ in ch.calls if "m.pinned = 1" in sql]) == pinned_reads


@pytest.mark.parametrize(
    ("method", "quantized"),
    [("exact", False), ("codes_first", None), ("hnsw", None), ("ivf", None)],
)
def test_stage_a_reads_on_the_scopes_serving_method(
    monkeypatch: pytest.MonkeyPatch, method: str, quantized: bool | None
) -> None:
    """`exact` keeps the codes flag out of stage A whatever the deployment says; the other
    methods read the codes first where they apply."""
    built: list[tuple[int, bool | None]] = []
    real = conflict_candidates._peer_candidates_sql

    def recording(limit: int, in_scope: str = "", *, quantized: bool | None = None) -> str:
        built.append((limit, quantized))
        return real(limit, in_scope, quantized=quantized)

    async def serving(org: str, namespace: str) -> str:
        assert (org, namespace) == ("o", "n")
        return method

    monkeypatch.setattr(conflict_candidates, "_peer_candidates_sql", recording)
    monkeypatch.setattr(cf, "_serving_method", serving)
    _run(_TwoStageCH([("x", 0.1)], {"x"}))
    assert built == [(settings.memory_conflict_candidates_max, quantized)]


def test_a_full_precision_stage_a_sends_no_codes_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    exact = conflict_candidates._peer_candidates_sql(50, quantized=False)
    assert "vector_search_use_quantized_codes" not in exact and "SETTINGS" not in exact
    assert "LIMIT {k:UInt32}" in exact and "ORDER BY dist ASC" in exact


@pytest.mark.parametrize(
    ("values", "serving"),
    [
        (None, "codes_first"),  # an unreadable state: the class's scan
        ({}, "codes_first"),  # no row: the class default
        ({("n", "method"): "hnsw"}, "codes_first"),  # a graph memory does not serve
        ({("n", "method"): "brute_force"}, "codes_first"),
        ({("n", "method"): "exact"}, "exact"),
        ({("n", "method/memory/private"): "exact", ("n", "method"): "hnsw"}, "exact"),
        ({("n2", "method"): "exact"}, "codes_first"),  # another namespace's row
    ],
)
def test_the_serving_method_is_the_private_memory_scopes(
    monkeypatch: pytest.MonkeyPatch, values: dict[tuple[str, str], str] | None, serving: str
) -> None:
    async def slot_values(spec: Any, org: str) -> dict[tuple[str, str], str] | None:
        assert spec.state_table == "loom.memory_vector_state" and org == "o"
        return values

    monkeypatch.setattr(index_state, "slot_values", slot_values)
    monkeypatch.setattr(settings, "vector_method_default_memory", "codes_first")
    assert asyncio.run(cf._serving_method("o", "n")) == serving


@pytest.mark.parametrize("value", [conflict_candidates.PEER_LIMIT - 1, 1001])
def test_the_candidates_max_is_bounded(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(memory_conflict_candidates_max=value)


def test_the_candidates_max_can_hold_every_peer_the_check_weighs() -> None:
    peers = conflict_candidates.PEER_LIMIT
    assert Settings(memory_conflict_candidates_max=peers).memory_conflict_candidates_max == peers


def test_the_gates_own_stage_a_reads_every_type() -> None:
    assert "memory_type" not in conflict_candidates._peer_candidates_sql(32)


def test_the_pinned_arm_takes_type_from_the_memory_row_never_the_vector() -> None:
    sql = conflict_candidates.pinned_peers_sql()
    assert "m.pinned = 1" in sql and "m.memory_type" in sql
    # Every type read is the memory row's (`m.`); a bare one would be the vector row's.
    assert not re.search(r"(?<![.\w])memory_type", sql)
    assert "LIMIT 10" in sql
    # `pinned_skip` prunes under FINAL, and the exact mode keeps a newer unpinned version.
    assert sql.rstrip().endswith(
        "SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1"
    )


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


def test_a_renamed_key_is_excluded_by_every_peer_statement_and_only_when_named() -> None:
    """The destination write of a move stands for the row it renames. A peer statement
    that leaves the clause out weighs that row, and the write merges into it."""
    renaming = {**_BASE, "renamed_key": "old"}
    for params, clause in (
        (renaming, " AND memory_key != {renamed_key:String}"),
        (dict(_BASE), ""),
    ):
        ch = _TwoStageCH([(f"d{i:04d}", 0.01) for i in range(3000)], set())
        asyncio.run(cf.nearest_peer_rows(ch, params, write_scope=EVERYWHERE_KEY))
        stage_a = [sql for sql, p in ch.calls if "k" in p]
        assert len(stage_a) == 1 and ("{renamed_key:String}" in stage_a[0]) == bool(clause)
        assert clause in stage_a[0] and "memory_key != {self_key:String}" in stage_a[0]
        assert conflict_candidates.not_renamed_key(params) == clause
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


def test_dropped_heads_leave_fewer_peers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Candidates whose heads stage B drops leave their places empty: stage A is not read
    again."""
    monkeypatch.setattr(settings, "memory_conflict_candidates_max", 16)
    dead = [(f"dead{i:02d}", 0.01 + i * 0.001) for i in range(12)]
    alive = [(f"live{i:02d}", 0.2 + i * 0.001) for i in range(12)]
    ch = _TwoStageCH(dead + alive, set())
    heads = {k: _head(k) for k, _ in alive}
    out, asked = _from_heads(monkeypatch, ch, heads)
    assert [r["memory_key"] for r in out] == [f"live{i:02d}" for i in range(4)]
    assert [p["k"] for _, p in ch.calls] == [16] and len(asked) == 16
