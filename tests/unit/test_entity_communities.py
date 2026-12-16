"""Communities over the entity graph: deterministic label
propagation, per-community capping of graph expansion, the worker pass and
the taxonomy read."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from server.memory.app import entity_communities as ec
from server.memory.app.entity_communities import (
    EntityCommunitiesConfig,
    EntityCommunitiesResult,
    clustered_edges,
    label_propagation,
    rows_for_namespace,
    run_entity_communities,
    summarize_communities,
)
from server.workers import pass_context
from server.workers import supervisor as sup
from server.workers.registry import WorkerSpec
from tests.unit.ch_fake import namespace_identity
from tests.unit.supervisor_fake import Passes
from tests.unit.test_entity_communities_walked import _fused_graph


def _clique(names: list[str], w: float = 1.0) -> list[tuple[str, str, float]]:
    return [(a, b, w) for i, a in enumerate(names) for b in names[i + 1 :]]


def test_two_cliques_joined_by_a_bridge_are_two_communities() -> None:
    a = ["alice", "bob", "carol", "dave"]
    b = ["clickhouse", "loom", "staging", "otel"]
    edges = _clique(a) + _clique(b) + [("dave", "clickhouse", 1.0)]
    assignment = label_propagation(edges)
    assert len({assignment[n] for n in a}) == 1
    assert len({assignment[n] for n in b}) == 1
    assert assignment["alice"] != assignment["loom"]
    # ids renumbered by size desc then smallest member: both size 4 → "alice" < "clickhouse"
    assert assignment["alice"] == 0 and assignment["loom"] == 1


def test_weights_decide_membership_and_output_is_deterministic() -> None:
    # "x" touches both cliques; the heavier tie wins.
    a = ["a1", "a2", "a3"]
    b = ["b1", "b2", "b3"]
    edges = _clique(a) + _clique(b) + [("x", "a1", 1.0), ("x", "b1", 5.0), ("x", "b2", 5.0)]
    one = label_propagation(edges)
    two = label_propagation(list(reversed(edges)))
    assert one == two
    assert one["x"] == one["b1"] != one["a1"]


def test_self_loops_zero_weights_and_empty_graph() -> None:
    assert label_propagation([]) == {}
    assert label_propagation([("a", "a", 3.0), ("b", "c", 0.0)]) == {}
    assert label_propagation([("a", "b", 1.0)]) == {"a": 0, "b": 0}


def test_summaries_label_by_highest_degree_member() -> None:
    edges = [("hub", "x", 1.0), ("hub", "y", 1.0), ("hub", "z", 1.0), ("x", "y", 1.0)]
    assignment = label_propagation(edges)
    degree = {"hub": 3, "x": 2, "y": 2, "z": 1}
    comms = summarize_communities(assignment, degree)
    assert len(comms) == 1 and comms[0].label == "hub" and comms[0].size == 4
    assert comms[0].members[:2] == ("hub", "x")  # degree desc, then name


def test_rows_for_namespace_shape() -> None:
    t0 = datetime(2026, 9, 11, 20, 0, 0)
    rows, comms = rows_for_namespace("o", "n", _clique(["a", "b", "c"]), computed_at=t0)
    assert [r["entity"] for r in rows] == ["a", "b", "c"]
    assert all(r["community_id"] == 0 and r["size"] == 3 and r["level"] == 0 for r in rows)
    assert rows[0]["label"] == "a" and rows[0]["degree"] == 2 and rows[0]["computed_at"] == t0
    assert len(comms) == 1


class _StubCH:
    def __init__(
        self, namespaces: list[dict[str, Any]], edges: dict[str, list[dict[str, Any]]]
    ) -> None:
        self.namespaces = namespaces
        self.edges = edges
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.queries.append((sql, params or {}))
        if "SELECT DISTINCT e.org" in sql:
            return self.namespaces
        if "FROM loom.entity_edges" in sql:
            return self.edges.get(params["ns"], [])
        return []

    async def insert(self, table, rows, settings=None):
        self.inserted.append((table, rows))


@pytest.mark.asyncio
async def test_worker_pass_writes_one_row_per_entity_and_truncates_oversized() -> None:
    """An oversized graph keeps its strongest max_edges pairs
    (the stub hands back the +1 row the read asks for) instead of being
    skipped."""
    ch = _StubCH(
        namespaces=[{"org": "o", "namespace": "small"}, {"org": "o", "namespace": "huge"}],
        edges={
            "small": [
                {"entity_a": "a", "entity_b": "b", "w": 3},
                {"entity_a": "b", "entity_b": "c", "w": 1},
            ],
            "huge": [{"entity_a": f"e{i}", "entity_b": f"e{i + 1}", "w": 1} for i in range(6)],
        },
    )
    res = await run_entity_communities(
        EntityCommunitiesConfig(max_edges_per_namespace=5, walked_days=0), ch=ch
    )
    assert res.namespaces == 2 and res.rows_written == 3 + 6
    assert res.truncated == {"o/huge": True}
    assert {table for table, _rows in ch.inserted} == {"loom.entity_communities"}
    written = {rows[0]["namespace"]: {r["entity"] for r in rows} for _table, rows in ch.inserted}
    assert written["small"] == {"a", "b", "c"}
    # huge: six pairs read, the weakest (e5–e6) cut → entities e0..e5
    assert written["huge"] == {f"e{i}" for i in range(6)}
    assert res.per_namespace == {"o/small": 1, "o/huge": 1}
    # the edge scan is current-edges-only and weight-summed
    edge_sql = [q for q, _ in ch.queries if "sum(co_occur)" in q][0]
    assert "invalid_at IS NULL" in edge_sql and "sum(co_occur) AS w" in edge_sql


def test_a_cluster_is_one_node_and_a_hidden_name_is_in_no_pair() -> None:
    """Pairs are read between clusters: both spellings of a joined name are one node
    whose pairs to the same cluster add up, a pair inside a cluster is no edge, and a
    pair naming a hidden name is dropped. Fails when a stored spelling is a node of its
    own or a hidden name joins a community."""
    names = namespace_identity({"ada lovelace": "ada"}, hidden=["todo"])
    raw = [
        {"entity_a": "ada", "entity_b": "babbage", "w": 2},
        {"entity_a": "ada lovelace", "entity_b": "babbage", "w": 1},
        {"entity_a": "ada", "entity_b": "ada lovelace", "w": 5},
        {"entity_a": "ada", "entity_b": "todo", "w": 9},
    ]
    assert clustered_edges(names, raw) == [("ada", "babbage", 3.0)]


@pytest.mark.asyncio
async def test_the_pass_writes_clusters_under_their_display_names(monkeypatch) -> None:
    async def mapping(*_a: Any, **_k: Any) -> Any:
        return namespace_identity({"grace hopper": "grace"}, hidden=["misc"])

    monkeypatch.setattr(ec.identity, "namespace_mapping", mapping)
    ch = _StubCH(
        namespaces=[{"org": "o", "namespace": "n"}],
        edges={
            "n": [
                {"entity_a": "grace hopper", "entity_b": "cobol", "w": 2},
                {"entity_a": "grace", "entity_b": "misc", "w": 4},
            ]
        },
    )
    await run_entity_communities(EntityCommunitiesConfig(walked_days=0), ch=ch)
    [(_table, rows)] = ch.inserted
    assert {r["entity"] for r in rows} == {"grace", "cobol"}


@pytest.mark.asyncio
async def test_worker_pass_partitions_off_the_event_loop() -> None:
    """Hub drop + label propagation is seconds of CPU on a 200k-edge
    namespace; run inline it stalls every request and worker sharing the
    loop. The partition must run in a thread with no running loop."""
    real = ec._partition
    seen: list[bool] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        try:
            asyncio.get_running_loop()
            seen.append(True)
        except RuntimeError:
            seen.append(False)
        return real(*args, **kwargs)

    ch = _StubCH(
        namespaces=[{"org": "o", "namespace": "n"}],
        edges={"n": [{"entity_a": "a", "entity_b": "b", "w": 2}]},
    )
    with patch.object(ec, "_partition", spy):
        res = await run_entity_communities(EntityCommunitiesConfig(walked_days=0), ch=ch)
    assert seen == [False]
    assert res.rows_written == 2


class _PassCH(_StubCH):
    """A stub whose `held` namespaces hold a row of an earlier pass, whose `stored`
    namespaces hold that many pairs before any test, and that keeps the statements sent
    with `execute`."""

    def __init__(
        self,
        namespaces: list[str],
        edges: dict[str, Any],
        held: set[str],
        stored: dict[str, int] | None = None,
    ) -> None:
        super().__init__([{"org": "o", "namespace": ns} for ns in namespaces], edges)
        self.held = held
        self.stored = stored or {}
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        if "FROM loom.entity_communities" in sql:
            return [{"held": 1}] if params["ns"] in self.held else []
        if "count() AS pairs" in sql:
            self.queries.append((sql, params or {}))
            return [{"pairs": min(self.stored.get(params["ns"], 0), params["lim"])}]
        return await super().query_all(sql, params)

    async def execute(self, sql, params=None):
        self.executed.append((sql, params or {}))


@pytest.mark.asyncio
async def test_a_tested_namespace_with_no_pair_loses_the_pass_before_it(monkeypatch) -> None:
    # Fails when a tested read that finds no pair leaves the rows of the pass before
    # it, whose entities no live row names; when the pass removes the rows of a
    # namespace it read without the test, or of one whose read was cut at the
    # strongest pairs, which has not tested the weaker ones; or when it sends a delete
    # to a namespace that holds no row.
    async def applies(org: str, namespace: str) -> bool:
        return namespace != "unswept"

    monkeypatch.setattr(ec.graph_support, "applies", applies)
    ch = _PassCH(
        ["cut", "gone", "never", "unswept", "live"],
        {"live": [{"entity_a": "a", "entity_b": "b", "w": 1, "candidates": 1}]},
        held={"cut", "gone", "unswept", "live"},
        # `gone` holds as many pairs as a pass keeps, `cut` one more.
        stored={"cut": 6, "gone": 5},
    )
    res = await run_entity_communities(
        EntityCommunitiesConfig(max_edges_per_namespace=5, walked_days=0), ch=ch
    )
    assert res.retired == ["o/gone"] and res.failed == []
    # Only a tested namespace that holds a pass is counted, with the bounds of its read.
    counted = [params for sql, params in ch.queries if "count() AS pairs" in sql]
    assert [(params["ns"], params["lim"]) for params in counted] == [("cut", 6), ("gone", 6)]
    assert ch.executed == [
        (
            "DELETE FROM loom.entity_communities"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            {"org": "o", "ns": "gone"},
        )
    ]
    assert res.namespaces == 1 and [table for table, _ in ch.inserted] == [ec.TABLE]


@pytest.mark.asyncio
async def test_a_read_left_with_no_pair_between_two_clusters_loses_the_pass_before_it(
    monkeypatch,
) -> None:
    # Fails when the pass keeps the communities of a pass made before a name was hidden
    # or two names were joined, which still list the hidden name or the two names apart;
    # when it removes the pass of a namespace whose read was cut at the strongest pairs;
    # or when it sends a delete to a namespace that holds no row.
    async def applies(_org: str, _namespace: str) -> bool:
        return True

    async def mapping(*_a: Any, **_k: Any) -> Any:
        return namespace_identity({"ada lovelace": "ada"}, hidden=["todo"])

    monkeypatch.setattr(ec.graph_support, "applies", applies)
    monkeypatch.setattr(ec.identity, "namespace_mapping", mapping)
    hidden = [{"entity_a": "ada", "entity_b": "todo", "w": 3, "candidates": 1}]
    ch = _PassCH(
        ["cut", "fresh", "hidden", "joined"],
        {
            "cut": [
                {"entity_a": "todo", "entity_b": f"e{i}", "w": 1, "candidates": 6} for i in range(6)
            ],
            "fresh": hidden,
            "hidden": hidden,
            "joined": [{"entity_a": "ada", "entity_b": "ada lovelace", "w": 2, "candidates": 1}],
        },
        held={"cut", "hidden", "joined"},
    )
    res = await run_entity_communities(
        EntityCommunitiesConfig(max_edges_per_namespace=5, walked_days=0), ch=ch
    )
    assert res.retired == ["o/hidden", "o/joined"] and res.failed == []
    assert res.truncated == {"o/cut": True}
    assert [params["ns"] for _sql, params in ch.executed] == ["hidden", "joined"]
    assert ch.inserted == []


class _FailingCH(_StubCH):
    """Raises on one namespace's edge read or on its write."""

    def __init__(self, fail_ns: str, fail_at: str, **kw: Any) -> None:
        super().__init__(**kw)
        self.fail_ns, self.fail_at = fail_ns, fail_at

    async def query_all(self, sql, params=None):
        if self.fail_at == "read" and "sum(co_occur)" in sql and params["ns"] == self.fail_ns:
            raise RuntimeError("edge read failed")
        return await super().query_all(sql, params)

    async def insert(self, table, rows, settings=None):
        if self.fail_at == "write" and rows[0]["namespace"] == self.fail_ns:
            raise RuntimeError("write failed")
        await super().insert(table, rows, settings)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", ["read", "partition", "write"])
async def test_a_failing_namespace_does_not_skip_the_rest_of_the_pass(
    fail_at: str, monkeypatch
) -> None:
    """The namespaces come in a stable order, so one whose edge read, partition or write
    raises would end every pass before the namespaces after it. The failure is noted on
    the pass, the later namespaces are still written, and the result names the failed
    namespace only in `failed`: with that cleared, it equals a clean pass over the other
    namespace alone."""
    namespaces = [{"org": "o", "namespace": "a"}, {"org": "o", "namespace": "b"}]
    # `o/a` keeps its strongest pairs and is fused: a pass that writes it records its
    # truncation, its dropped hub, its escalated fraction and its giant community.
    edges = {
        "a": [*_fused_graph(), {"entity_a": "x", "entity_b": "y", "w": 0}],
        "b": [{"entity_a": "b1", "entity_b": "b2", "w": 1}],
    }
    cfg = EntityCommunitiesConfig(
        walked_days=0,
        max_edges_per_namespace=len(_fused_graph()),
        hub_drop_fraction=0.02,
        hub_drop_max_fraction=0.04,
    )
    whole = await run_entity_communities(cfg, ch=_StubCH(namespaces=namespaces[:1], edges=edges))
    assert whole.truncated and whole.hubs_dropped and whole.hub_fraction_used
    assert whole.giant == ["o/a"]
    clean = await run_entity_communities(cfg, ch=_StubCH(namespaces=namespaces[1:], edges=edges))

    real = ec._partition

    def partition(org, ns, edges, cfg, result, now):
        out = real(org, ns, edges, cfg, result, now)
        if fail_at == "partition" and ns == "a":
            raise RuntimeError("partition failed")
        return out

    monkeypatch.setattr(ec, "_partition", partition)
    ch = _FailingCH("a", fail_at, namespaces=namespaces, edges=edges)
    ctx = pass_context.begin("entity_communities")
    try:
        res = await run_entity_communities(cfg, ch=ch)
    finally:
        pass_context.clear()
    assert [(t, sorted(r["entity"] for r in rows)) for t, rows in ch.inserted] == [
        ("loom.entity_communities", ["b1", "b2"])
    ]
    assert res.failed == ["o/a"]
    assert dataclasses.replace(res, failed=[]) == clean
    assert ctx.count == 1 and ctx.failures[0][:2] == ("o/a", "RuntimeError")


class _CutCH(_FailingCH):
    """Cancels the pass, as its deadline does, at the edge read of `cut_at`."""

    def __init__(self, cut_at: str = "", fail_ns: str = "", **kw: Any) -> None:
        super().__init__(fail_ns, "read", **kw)
        self.cut_at = cut_at

    async def query_all(self, sql, params=None):
        if "sum(co_occur)" in sql and params["ns"] == self.cut_at:
            raise asyncio.CancelledError
        return await super().query_all(sql, params)

    def written(self) -> list[str]:
        return [rows[0]["namespace"] for _table, rows in self.inserted]


async def _pass(passes: Passes, ch: _CutCH) -> None:
    """One pass as the supervisor runs it; a cut pass still leaves its cursor."""
    with contextlib.suppress(asyncio.CancelledError):
        await passes.run(
            lambda: run_entity_communities(EntityCommunitiesConfig(walked_days=0), ch=ch)
        )


_NAMES = ["a", "b", "c", "d", "e"]
# The selection is not one sorted list: the walked namespaces follow the opt-ins.
_SELECTED = [{"org": "o", "namespace": n} for n in ("c", "a", "e", "b", "d")]
_EDGES = {n: [{"entity_a": f"{n}1", "entity_b": f"{n}2", "w": 1}] for n in _NAMES}


@pytest.mark.asyncio
async def test_a_pass_cut_at_its_deadline_resumes_where_it_stopped() -> None:
    """A pass cut at its deadline must not start again from the first namespace, or the
    namespaces late in the order never get communities. The next pass starts at the
    namespace the cut pass was in and goes to the end, and the walk after that starts at
    the first, so each is computed once a walk."""
    passes = Passes("entity_communities")
    first = _CutCH("c", namespaces=_SELECTED, edges=_EDGES)
    await _pass(passes, first)
    assert first.written() == ["a", "b"]
    second = _CutCH(namespaces=_SELECTED, edges=_EDGES)
    await _pass(passes, second)
    assert second.written() == ["c", "d", "e"]
    # The finished walk leaves no namespace to start after, so a new one that sorts past
    # the last does not start the next walk at itself.
    grown = _CutCH(
        namespaces=[*_SELECTED, {"org": "o", "namespace": "f"}],
        edges={**_EDGES, "f": [{"entity_a": "f1", "entity_b": "f2", "w": 1}]},
    )
    await _pass(passes, grown)
    assert grown.written() == [*_NAMES, "f"]


@pytest.mark.asyncio
async def test_the_cursor_passes_a_failed_namespace_and_survives_a_retired_one() -> None:
    """A namespace whose read raises moves the cursor like a finished one, so it cannot hold
    every later pass at its start. A cursor naming a namespace no longer selected resumes at
    the next one in order."""
    passes = Passes("entity_communities")
    ch = _CutCH("c", fail_ns="b", namespaces=_SELECTED, edges=_EDGES)
    await _pass(passes, ch)
    assert ch.written() == ["a"] and json.loads(passes.cursor) == ["o", "b"]
    ch = _CutCH(namespaces=_SELECTED, edges=_EDGES)
    await _pass(Passes("entity_communities", cursor=json.dumps(["o", "bb"])), ch)
    assert ch.written() == ["c", "d", "e"]
    # Past the last namespace there is nothing left of the walk: a new one starts.
    ch = _CutCH(namespaces=_SELECTED, edges=_EDGES)
    await _pass(Passes("entity_communities", cursor=json.dumps(["o", "z"])), ch)
    assert ch.written() == _NAMES


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["not a cursor", "5", '["o"]', '{"org": "o", "ns": "b"}'])
async def test_a_cursor_that_is_not_an_org_namespace_pair_starts_at_the_first(
    cursor: str,
) -> None:
    """A stored cursor this build cannot read starts the walk at the first namespace instead
    of failing every pass."""
    ch = _CutCH(namespaces=_SELECTED, edges=_EDGES)
    await _pass(Passes("entity_communities", cursor=cursor), ch)
    assert ch.written() == _NAMES


class _SlowCH(_CutCH):
    """Each namespace's edge read takes 40 s on `clock`."""

    def __init__(self, clock: list[float], **kw: Any) -> None:
        super().__init__(**kw)
        self.clock = clock

    async def query_all(self, sql, params=None):
        if "sum(co_occur)" in sql:
            self.clock[0] += 40
        return await super().query_all(sql, params)


@pytest.mark.asyncio
async def test_a_walk_longer_than_the_pass_budget_is_finished_by_passes_marked_behind(
    monkeypatch,
) -> None:
    """A walk that outlasts the pass deadline must not have every pass cut (a cut pass
    counts as failed), nor wait a whole interval for its rest. A pass starts no namespace
    once its budget has passed and is marked behind, so the next follows soon, even after
    a failed namespace the cursor has passed; the pass that reaches the end is not."""
    clock = [0.0]
    monkeypatch.setattr(ec, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    passes = Passes("entity_communities")
    behind: list[tuple[bool, bool]] = []

    async def walk(ch: _SlowCH) -> EntityCommunitiesResult:
        cfg = EntityCommunitiesConfig(walked_days=0)
        res = await run_entity_communities(cfg, ch=ch, seconds=90)
        ctx = pass_context.current()
        assert ctx is not None
        behind.append((ctx.behind, ctx.behind_despite_failures))
        return res

    first = _SlowCH(clock, fail_ns="b", namespaces=_SELECTED, edges=_EDGES)
    res = await passes.run(lambda: walk(first))
    # a, b and c start at 0, 40 and 80 s; d would start at 120 s, past the 90 s budget
    assert first.written() == ["a", "c"] and res.failed == ["o/b"]
    assert json.loads(passes.cursor) == ["o", "c"]
    second = _SlowCH(clock, namespaces=_SELECTED, edges=_EDGES)
    await passes.run(lambda: walk(second))
    assert second.written() == ["d", "e"]
    assert behind == [(True, True), (False, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_ns", ["b", "e"])
async def test_a_namespace_that_fails_waits_for_the_next_walk_wherever_it_sorts(
    monkeypatch, fail_ns: str
) -> None:
    """In a walk of several passes, a failed namespace waits an interval after the walk
    ends, in the first pass as in the last. A sooner retry after the last pass would rerun
    the whole walk at the same short wait every time, since the walk's clean passes reset
    the failure streak it backs off by. A walk of one pass keeps the sooner retry."""
    from server.settings import settings

    clock = [0.0]
    monkeypatch.setattr(ec, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def _noop() -> None:
        pass

    spec = WorkerSpec("entity_communities", 6 * 3600, _noop, behind_interval_seconds=60)
    waits: list[float] = []

    async def walk(seconds: float | None) -> EntityCommunitiesResult:
        ch = _SlowCH(clock, fail_ns=fail_ns, namespaces=_SELECTED, edges=_EDGES)
        res = await run_entity_communities(EntityCommunitiesConfig(walked_days=0), ch, seconds)
        ctx = pass_context.current()
        assert ctx is not None
        waits.append(sup.next_interval_seconds(spec, ctx, partial=bool(ctx.count)))
        return res

    passes = Passes("entity_communities")
    # a, b and c in the first pass, d and e in the second
    await passes.run(lambda: walk(90))
    await passes.run(lambda: walk(90))
    assert waits == [60.0, 6 * 3600.0]
    waits.clear()
    await Passes("entity_communities").run(lambda: walk(None))
    assert waits == [settings.worker_partial_retry_s]


@pytest.mark.asyncio
async def test_the_worker_gives_its_pass_three_quarters_of_the_deadline(monkeypatch) -> None:
    from server.memory.workers import entity_communities as worker
    from server.workers import registry

    budgets: list[float | None] = []

    async def run(cfg, seconds=None):
        budgets.append(seconds)
        return EntityCommunitiesResult()

    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: 900.0)
    monkeypatch.setattr(
        worker, "record_pass", lambda name: contextlib.nullcontext(SimpleNamespace())
    )
    monkeypatch.setattr(worker, "run_entity_communities", run)
    await worker.run_pass()
    assert budgets == [675.0]


@pytest.mark.asyncio
async def test_the_worker_outcome_counts_failed_namespaces(monkeypatch) -> None:
    from server.memory.workers import entity_communities as worker

    rec = SimpleNamespace()

    async def run(cfg, seconds=None):
        return EntityCommunitiesResult(namespaces=1, failed=["o/a"])

    monkeypatch.setattr(worker, "record_pass", lambda name: contextlib.nullcontext(rec))
    monkeypatch.setattr(worker, "run_entity_communities", run)
    await worker.run_pass()
    assert rec.outcome["namespaces"] == 1 and rec.outcome["failed"] == 1


def test_worker_is_registered_default_off() -> None:
    from server.settings import settings
    from server.workers.registry import worker_meta

    assert settings.entity_communities_enabled is False
    snap = worker_meta()
    assert "entity_communities" in snap and snap["entity_communities"]["enabled"] is False


def test_taxonomy_surfaces_communities_and_tolerates_none(monkeypatch) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceTaxonomyInput
    from server.identity.app import namespace_catalog as h

    class _CH:
        async def query_all(self, sql, params=None):
            if "loom.entity_communities" in sql:
                return [
                    {
                        "community_id": 0,
                        "label": "clickhouse",
                        "size": 9,
                        "top_entities": ["clickhouse", "loom", "staging"],
                        "computed_at": datetime(2026, 9, 11, 20, 0, 0),
                    },
                    {
                        "community_id": 1,
                        "label": "alice",
                        "size": 4,
                        "top_entities": ["alice", "bob"],
                        "computed_at": datetime(2026, 9, 11, 20, 0, 0),
                    },
                ]
            return [{"kind": "count", "value": "", "count": 12}]

    with patch.object(h, "get_client", return_value=_CH()):
        out = asyncio.run(
            h.handle_namespace_taxonomy(NamespaceTaxonomyInput(org="o", namespace="n"))
        )
        assert [c.label for c in out.communities] == ["clickhouse", "alice"]
        assert out.communities[0].top_entities == ["clickhouse", "loom", "staging"]
        assert out.communities_computed_at.startswith("2026-09-11")
        off = asyncio.run(
            h.handle_namespace_taxonomy(
                NamespaceTaxonomyInput(org="o", namespace="n", top_n_communities=0)
            )
        )
        assert off.communities == [] and off.communities_computed_at == ""


@pytest.mark.asyncio
async def test_namespace_scan_joins_the_opt_in_flag() -> None:
    """The pass covers the opted-in namespaces."""
    from server.memory.app.entity_communities import _namespaces_with_edges

    class _CH:
        def __init__(self) -> None:
            self.sqls: list[str] = []

        async def query_all(self, sql, params=None):
            self.sqls.append(sql)
            return [{"org": "o", "namespace": "n"}]

    # walked_days 0: the opted-in namespaces statement alone
    ch = _CH()
    got = await _namespaces_with_edges(ch, EntityCommunitiesConfig(walked_days=0))
    assert got == [("o", "n")] and len(ch.sqls) == 1
    assert "loom.namespaces" in ch.sqls[0] and "consolidation_enabled = true" in ch.sqls[0]
    ch = _CH()
    await _namespaces_with_edges(ch, EntityCommunitiesConfig(walked_days=0, org_filter="o"))
    assert len(ch.sqls) == 1 and "e.org = {org:String}" in ch.sqls[0]
    ch = _CH()
    await _namespaces_with_edges(ch, EntityCommunitiesConfig(namespace_filter="n", walked_days=0))
    assert "e.namespace = {ns:String}" in ch.sqls[0]


def test_drop_hubs_removes_the_star_centre_and_its_edges() -> None:
    """A hub joined to every cluster leaves before propagation."""
    from server.memory.app.entity_communities import drop_hubs

    clique_a = [("a1", "a2", 3.0), ("a2", "a3", 3.0), ("a1", "a3", 3.0)]
    clique_b = [("b1", "b2", 3.0), ("b2", "b3", 3.0), ("b1", "b3", 3.0)]
    hub = [("hub", n, 1.0) for n in ("a1", "a2", "a3", "b1", "b2", "b3")]
    edges = clique_a + clique_b + hub
    # seven entities; 0.2% floors to zero → nothing dropped
    kept, hubs = drop_hubs(edges, 0.002)
    assert kept == edges and hubs == []
    # a fraction that reaches one entity drops the hub and its six edges
    kept, hubs = drop_hubs(edges, 0.15)
    assert hubs == ["hub"] and len(kept) == 6 and all("hub" not in (a, b) for a, b, _ in kept)
    # with the hub gone the two cliques are two communities
    assert len(set(label_propagation(kept).values())) == 2
    assert drop_hubs(edges, 0.0) == (edges, []) and drop_hubs([], 0.5) == ([], [])


@pytest.mark.asyncio
async def test_worker_pass_records_the_hubs_it_dropped() -> None:
    star = [("hub", f"n{i}", 1.0) for i in range(10)] + [("n0", "n1", 2.0), ("n2", "n3", 2.0)]
    ch = _StubCH(
        namespaces=[{"org": "o", "namespace": "s"}],
        edges={"s": [{"entity_a": a, "entity_b": b, "w": w} for a, b, w in star]},
    )
    res = await run_entity_communities(
        EntityCommunitiesConfig(walked_days=0, hub_drop_fraction=0.1), ch=ch
    )
    assert res.hubs_dropped == {"o/s": ["hub"]}
    _table, rows = ch.inserted[0]
    assert "hub" not in {r["entity"] for r in rows}


def test_hub_drop_default_is_the_top_fraction_of_a_percent() -> None:
    from server.settings import settings

    assert settings.entity_communities_hub_drop_fraction == 0.002
