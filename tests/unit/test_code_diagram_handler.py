"""code.diagram's handler (`server/code/app/diagram/handler.py`): the refusals, the
per-commit cache a second identical call is served from, what is never stored, and the
fit of every reply to the size an MCP client takes inline."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hsettings
from hypothesis import strategies as st

from server.code.api.models_diagram import CodeDiagramInput, CodeDiagramOutput
from server.code.api.models_symbol import CodeEdgeWire
from server.code.app import commit_cache as cc
from server.code.app.commit_cache import CommitCache
from server.code.app.diagram import calls as calls_mod
from server.code.app.diagram import handler as h
from server.code.app.diagram import module as module_mod
from server.code.app.symbol.graph import GraphWalk
from server.code.domain.diagram import (
    CAUSE_MODULE_EDGES_CAPPED,
    MODULE_TREE_ROWS,
    REPLY_CAUSES,
    REPLY_TIERS,
    DiagramGraph,
    node_label,
    trim,
)
from server.code.domain.index.compiler_tiers import WATERMARK_KEYS
from server.code.domain.index.epistemic import Envelope
from server.code.domain.index.state import NAME_TABLE_KEY
from server.code.domain.mermaid import TEXT_BUDGET, MEdge, MNode, MSubgraph
from server.code.domain.units import MCP_REPLY_MAX_CHARS, reply_chars, utf16_len
from server.core.errors import (
    LoomServerError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings

SHA = "a" * 40
OTHER = "b" * 40


class _Repo:
    """The index reads code.diagram makes, recorded, over a two-directory scope."""

    def __init__(self) -> None:
        when = datetime(2026, 1, 1, tzinfo=UTC)
        self.state: dict[str, dict[str, Any]] = {
            "git_head": {"value": SHA, "detail": "", "updated_at": when},
            WATERMARK_KEYS[0]: {"value": SHA, "detail": "", "updated_at": when},
        }
        self.calls: list[str] = []
        self.rows: dict[tuple[str, str, str, str], str] = {}
        self.inserts: list[str] = []
        self.on_tree: Any = None
        self.heads: list[str] = []

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {k: dict(v) for k, v in self.state.items()}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        assert key == "git_head"
        if self.heads:
            return self.heads.pop(0)
        return str(self.state["git_head"]["value"])

    async def commit_cache_row(self, org: str, ns: str, key: str, *, commit: str) -> str | None:
        return self.rows.get((org, ns, key, commit))

    async def insert_commit_cache_row(
        self, org: str, ns: str, key: str, *, commit: str, kind: str, payload: str
    ) -> None:
        self.inserts.append(kind)
        self.rows[(org, ns, key, commit)] = payload

    async def module_tree(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("module_tree")
        if self.on_tree is not None:
            self.on_tree(self)
        rows = [("api", 3), ("store", 2)]
        return [{"key": k, "files": n, "scope_files": 5, "keys_total": len(rows)} for k, n in rows]

    async def module_call_edges(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("module_call_edges")
        return [
            {
                "src_key": "api",
                "to_symbol_id": "s1",
                "sites": 4,
                "top_confidence": 0.9,
                "compiler_seen": True,
            }
        ]

    async def callee_paths(self, org: str, ns: str, *, prefix: str, limit: int) -> dict[str, str]:
        self.calls.append("callee_paths")
        paths = {"s1": "src/store/db.py", "s2": "src/api/x.py", "s3": "lib/y.py"}
        return dict(list(paths.items())[:limit])

    async def symbol_spans_by_ids(self, org: str, ns: str, ids: list[str]) -> list[dict]:
        self.calls.append("symbol_spans_by_ids")
        return [_row(i) for i in ids]


def _row(sid: str, name: str = "") -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "qualified_name": name or f"pkg.mod::C::{sid}",
        "path": f"src/{sid}.py",
        "start_line": 3,
        "tier": "scip",
    }


def _edge(src: str, dst: str, line: int = 1) -> CodeEdgeWire:
    return CodeEdgeWire(
        edge_kind="calls",
        from_symbol=f"pkg.mod::C::{src}",
        to_symbol=f"pkg.mod::C::{dst}",
        from_symbol_id=src,
        to_symbol_id=dst,
        path=f"src/{src}.py",
        line=line,
        tier="scip",
        confidence=0.95,
    )


def _walk(edges: list[CodeEdgeWire], causes: list[str] | None = None) -> GraphWalk:
    return GraphWalk(
        seed_ids=["S"],
        edges=edges,
        truncated=False,
        hops=1,
        by_hop_counts={1: len(edges)},
        dispatch=[],
        via_for={},
        env=Envelope("lower_bound" if causes else "exact", causes or []),
        note="",
        unresolved=0,
        ambiguous_calls=0,
    )


@pytest.fixture
def env(monkeypatch):
    """A fake index, a fresh diagram cache, the trace rows the handler schedules and
    the walk calls the calls kind makes."""
    repo = _Repo()
    traces: list[dict[str, Any]] = []
    walks: list[str] = []
    seeds = [_row("S")]

    async def graph_seeds(repo_, org, ns, input, *, direction):
        walks.append("seeds")
        return list(seeds), None

    async def graph_walk(repo_, org, ns, input, *, direction, seeds, overlay):
        walks.append(direction)
        if direction == "callers":
            return _walk([_edge("A", "S"), _edge("B", "S")])
        return _walk([_edge("S", "C")], causes=["treesitter_only_files"])

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_map_render_attempts", 3)
    monkeypatch.setattr(h, "CodeRepo", lambda: repo)
    monkeypatch.setattr(cc, "CodeRepo", lambda: repo)
    l1 = TtlCache(900, name="code.commit.diagram", maxsize=256)
    monkeypatch.setattr(h, "DIAGRAM_CACHE", CommitCache("diagram", version=1, l1=l1))
    monkeypatch.setattr(h, "schedule_code_trace", lambda **k: traces.append(k))
    monkeypatch.setattr(calls_mod, "graph_seeds", graph_seeds)
    monkeypatch.setattr(calls_mod, "graph_walk", graph_walk)
    return {"repo": repo, "traces": traces, "walks": walks, "seeds": seeds}


def _call(**body: Any) -> CodeDiagramOutput:
    inp = CodeDiagramInput(org="acme", namespace="repo", **body)

    async def main() -> CodeDiagramOutput:
        degradations.begin()
        return await h.handle_code_diagram(inp)

    return contextvars.copy_context().run(asyncio.run, main())


# ---- refusals -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"kind": "calls"}, "calls needs name or symbol_id"),
        ({"kind": "calls", "name": "f", "depth": 4}, "calls depth is 1 to 3"),
        ({"kind": "module", "prefix": "../etc"}, "prefix '../etc' is not a repository-relative"),
        ({"kind": "module", "prefix": "a//b"}, "is not a repository-relative path"),
    ],
)
def test_each_request_its_kind_cannot_draw_is_refused(env, body, message):
    with pytest.raises(ValidationError, match=message):
        _call(**body)
    assert env["repo"].calls == []


def test_a_subject_with_too_many_definitions_is_refused_naming_them(env, monkeypatch):
    monkeypatch.setattr(settings, "code_callers_max_distinct_seeds", 2)
    env["seeds"][:] = [_row(f"S{i}", f"m{i}::run") for i in range(10)]
    with pytest.raises(ValidationError) as e:
        _call(kind="calls", name="run")
    text = str(e.value)
    assert text.startswith("'run' resolves to 10 definitions: m0::run src/S0.py:3, ")
    assert "m7::run" in text and "m8::run" not in text
    assert text.endswith("; pass symbol_id or qualify it")


def test_a_namespace_with_no_indexed_commit_is_not_found(env):
    del env["repo"].state["git_head"]
    with pytest.raises(NotFoundError, match="namespace 'repo' has no indexed commit"):
        _call(kind="module")


def test_an_empty_scope_is_not_found(env, monkeypatch):
    async def empty(org, ns, **kw):
        return []

    monkeypatch.setattr(env["repo"], "module_tree", empty)
    with pytest.raises(NotFoundError, match="no indexed file under prefix 'nope/'"):
        _call(kind="module", prefix="nope/")


def test_a_cut_tree_read_is_read_a_level_shallower_and_a_cut_at_depth_one_is_folded(
    env, monkeypatch
):
    repo = env["repo"]
    # depth: (rows, keys_total) of that depth's tree read
    trees = {2: ([("api/v1", 3)], MODULE_TREE_ROWS + 1), 1: ([("api", 3), ("store", 2)], 2)}
    reads: list[int] = []
    edge_depths: list[int] = []
    real_edges = repo.module_call_edges

    async def module_tree(org, ns, *, depth, limit, **kw):
        assert limit == MODULE_TREE_ROWS
        reads.append(depth)
        rows, total = trees[depth]
        return [{"key": k, "files": n, "scope_files": 5, "keys_total": total} for k, n in rows]

    async def module_call_edges(org, ns, **kw):
        edge_depths.append(kw["depth"])
        return await real_edges(org, ns, **kw)

    monkeypatch.setattr(repo, "module_tree", module_tree)
    monkeypatch.setattr(repo, "module_call_edges", module_call_edges)
    lowered = _call(kind="module")
    assert reads == [2, 1] and edge_depths == [1]
    assert lowered.summary.startswith("Module diagram of (root) to depth 1: 2 directories")
    assert "depth lowered from 2" in lowered.summary
    # a read cut at depth 1 keeps the directories with the most files; the rest fold
    trees[1] = ([(f"d{i:02d}", 100 - i) for i in range(70)], 75)
    reads.clear()
    cut = _call(kind="module", depth=1)
    assert reads == [1] and cut.truncated
    assert cut.omitted_nodes == 75 - 59
    assert cut.node_index[-1].label == "16 more directories not shown"
    assert "16 more directories folded" in cut.summary


def test_a_callee_path_read_cut_at_its_bound_marks_the_edges_capped(env, monkeypatch):
    """A path read that returns its whole row bound may have left out a callee, and the
    pairs calling it are dropped, so the reply says the edges were capped, as for a pair
    read cut at the same bound."""
    monkeypatch.setattr(module_mod, "MODULE_PAIR_ROWS", 4)
    whole = _call(kind="module", max_nodes=50)
    assert CAUSE_MODULE_EDGES_CAPPED not in whole.causes
    monkeypatch.setattr(module_mod, "MODULE_PAIR_ROWS", 3)
    cut = _call(kind="module")
    assert CAUSE_MODULE_EDGES_CAPPED in cut.causes and cut.truncated
    assert "not every call edge was read" in cut.summary


# ---- the per-commit cache --------------------------------------------------------------


def test_a_second_module_call_at_the_same_commit_does_no_graph_work(env):
    first = _call(kind="module")
    assert not first.cached and env["repo"].inserts == ["diagram"]
    reads = list(env["repo"].calls)
    assert reads == ["module_tree", "module_call_edges", "callee_paths"]
    second = _call(kind="module")
    assert env["repo"].calls == reads, "no index read on the second call"
    assert second.cached and second.mermaid == first.mermaid
    assert second.model_dump(exclude={"cached", "trace_run_id"}) == first.model_dump(
        exclude={"cached", "trace_run_id"}
    )


def test_a_second_calls_call_at_the_same_commit_does_no_graph_work(env):
    first = _call(kind="calls", name="run")
    assert env["walks"] == ["seeds", "callers", "callees"]
    assert "symbol_spans_by_ids" in env["repo"].calls
    env["walks"].clear()
    env["repo"].calls.clear()
    second = _call(kind="calls", name="run")
    assert env["walks"] == [] and env["repo"].calls == []
    assert second.cached and second.mermaid == first.mermaid


def test_arguments_the_kind_ignores_share_one_entry(env):
    _call(kind="module", prefix="./", depth=2)
    assert _call(kind="module", prefix="", direction="callers", name="x").cached


@pytest.mark.parametrize("key", [WATERMARK_KEYS[0], NAME_TABLE_KEY])
def test_a_moved_watermark_or_name_table_row_is_a_miss(env, key):
    _call(kind="module")
    env["repo"].state[key] = {
        "value": "moved",
        "detail": "",
        "updated_at": datetime(2026, 2, 1, tzinfo=UTC),
    }
    assert not _call(kind="module").cached
    assert env["repo"].calls.count("module_tree") == 2


def test_a_degraded_build_is_served_and_not_stored(env):
    env["repo"].on_tree = lambda repo: degradations.partial("clickhouse", "edges_unread", "x")
    out = _call(kind="module")
    assert out.nodes and env["repo"].inserts == []
    assert not _call(kind="module").cached


def test_a_stamp_that_moved_during_the_build_is_not_stored(env):
    def move(repo):
        repo.state[WATERMARK_KEYS[0]] = {"value": OTHER, "detail": "", "updated_at": 1}

    env["repo"].on_tree = move
    out = _call(kind="module")
    assert out.nodes and env["repo"].inserts == []


def test_a_head_that_moves_through_every_attempt_is_retryable(env):
    env["repo"].heads = [f"{i:040x}" for i in range(1, 10)]
    with pytest.raises(OverloadedError, match="Repository index changed while drawing"):
        _call(kind="module")
    assert env["repo"].inserts == []


def test_a_reply_outside_the_grammar_is_a_server_error_and_not_stored(env, monkeypatch, caplog):
    monkeypatch.setattr(h, "check_flowchart", lambda text: ["implicit node n9"])
    with caplog.at_level(logging.ERROR), pytest.raises(LoomServerError) as e:
        _call(kind="module")
    assert e.value.status_code == 500
    assert str(e.value) == "diagram failed its grammar check; reported"
    assert "implicit node n9" in caplog.text and env["repo"].inserts == []


def test_a_stored_reply_this_build_cannot_read_is_drawn_again(env):
    _call(kind="module")
    key = next(iter(env["repo"].rows))
    env["repo"].rows[key] = json.dumps({"summary": 1})
    h.DIAGRAM_CACHE._l1.put(key, json.dumps({"summary": 1}))
    assert not _call(kind="module").cached


# ---- the reply ---------------------------------------------------------------------------


def test_the_reply_answers_first_and_carries_the_text_after():
    assert list(CodeDiagramOutput.model_fields)[:6] == [
        "summary",
        "as_of",
        "tier",
        "epistemic",
        "causes",
        "mermaid",
    ]


def test_the_calls_reply_indexes_its_nodes_by_id(env):
    out = _call(kind="calls", symbol_id="S")
    assert out.as_of == SHA and out.tier == "scip"
    assert out.causes == ["treesitter_only_files"] and out.epistemic == "lower_bound"
    assert [n.id for n in out.node_index] == [f"n{i}" for i in range(1, len(out.node_index) + 1)]
    subject = next(n for n in out.node_index if n.symbol_id == "S")
    assert subject.touched and subject.path == "src/S.py" and subject.line == 3
    assert out.summary == "Calls diagram of C::S (both directions, depth 1): 4 nodes, 3 edges."
    module = _call(kind="module")
    for reply in (out, module):
        assert set(reply.causes) <= set(REPLY_CAUSES) and reply.tier in ("", *REPLY_TIERS)


def test_the_trace_row_names_the_route_the_arguments_and_the_cache(env):
    _call(kind="calls", name="run", depth=2, direction="callers")
    _call(kind="calls", name="run", depth=2, direction="callers")
    first, second = env["traces"]
    assert first["op"] == "code.diagram" and first["route"] == "diagram_calls"
    assert first["query"] == "run" and first["top_k"] == 60
    assert first["args"] == {
        "kind": "calls",
        "max_nodes": 60,
        "max_edges": 120,
        "depth": 2,
        "direction": "callers",
        "cached": False,
    }
    assert second["args"]["cached"] is True
    assert set(first["returned_ids"]) == {"S", "A", "B"}


# ---- the fit to the reply size ---------------------------------------------------------


def _served_chars(out: CodeDiagramOutput) -> int:
    """The size of `out` as `_served` sends it: a fresh trace_run_id, `cached` false."""
    return reply_chars(out.model_dump() | {"trace_run_id": h.new_trace_run_id(), "cached": False})


def _worst(path_char: str, name: str, *, path_len: int = 200, id_len: int = 512) -> DiagramGraph:
    nodes = [
        MNode(
            key=f"k{i:03d}",
            label=node_label(f"{name}{i}", path_char * path_len + f"{i}.py", i + 1),
            path=path_char * path_len + f"{i}.py",
            line=i + 1,
            group=f"g{i % 40}",
        )
        for i in range(200)
    ]
    edges = [MEdge(f"k{i % 200:03d}", f"k{(i * 7 + 1) % 200:03d}", "12 calls") for i in range(400)]
    return DiagramGraph(
        nodes=nodes,
        edges=edges,
        subgraphs=[MSubgraph(f"g{j}", path_char * path_len) for j in range(40)],
        title="Calls diagram of x (both directions, depth 3)",
        symbol_ids={n.key: "scip-python python pkg 1.0 " + "x" * id_len for n in nodes},
    )


@pytest.mark.parametrize(
    ("path_char", "name", "path_len"),
    [("调", 'é"😀调用', 200), ("a", '"' * 30, 1000)],
)
def test_the_worst_case_reply_fits_inline_within_bounded_renders(
    monkeypatch, path_char, name, path_len
):
    renders = []
    real = h.render_flowchart
    monkeypatch.setattr(h, "render_flowchart", lambda *a, **k: renders.append(1) or real(*a, **k))
    out = h.fit_to_reply(_worst(path_char, name, path_len=path_len), as_of=SHA, comment="c")
    assert _served_chars(out) <= MCP_REPLY_MAX_CHARS
    assert utf16_len(out.mermaid) <= TEXT_BUDGET
    assert out.truncated and "dropped to fit the reply size" in out.summary
    assert out.node_index[-1].label.endswith("more not shown")
    assert len(renders) <= 42
    assert h.check_flowchart(out.mermaid) == []


def test_a_reply_that_fits_only_without_its_trace_run_id_is_cut():
    """The fit counts the trace_run_id `_served` adds: a reply 10 characters under the cap
    without one is over it as sent, so a node goes."""

    def graph(id_len: int) -> DiagramGraph:
        nodes = [MNode(key=k, label=k, path=f"{k}.py", line=1) for k in ("a", "b")]
        ids = {"a": "a", "b": "x" * id_len}
        return DiagramGraph(nodes=nodes, edges=[MEdge("a", "b", "")], symbol_ids=ids)

    unserved = reply_chars(h._output(graph(0), as_of=SHA, comment="c").model_dump())
    tight = graph(MCP_REPLY_MAX_CHARS - 10 - unserved)
    assert reply_chars(h._output(tight, as_of=SHA, comment="c").model_dump()) == (
        MCP_REPLY_MAX_CHARS - 10
    )
    out = h.fit_to_reply(tight, as_of=SHA, comment="c")
    assert out.truncated and out.nodes == 1
    assert _served_chars(out) <= MCP_REPLY_MAX_CHARS


def test_trim_keeps_a_prefix_and_drops_a_subgraph_left_empty():
    graph = _worst("a", "f")
    kept = trim(graph, keep_nodes=3, keep_edges=10)
    assert [n.key for n in kept.nodes] == ["k000", "k001", "k002"]
    assert {s.key for s in kept.subgraphs} == {"g0", "g1", "g2"}
    assert all(e in graph.edges[:10] for e in kept.edges)
    assert kept.omitted_nodes == 197 and kept.fit_nodes == 197 and kept.truncated


def test_the_fitted_reply_is_what_is_stored(env, monkeypatch):
    async def big(repo, org, ns, args, *, input):
        return _worst("调", "f")

    monkeypatch.setattr(h, "build_calls", big)
    out = _call(kind="calls", name="f")
    assert out.truncated and env["repo"].inserts == ["diagram"]
    assert len(out.trace_run_id) == 32 and reply_chars(out.model_dump()) <= MCP_REPLY_MAX_CHARS
    stored = json.loads(next(iter(env["repo"].rows.values())))
    assert stored == out.model_dump(exclude={"cached", "trace_run_id"})


def test_the_floor_reply_is_far_under_the_cap():
    graph = _worst("调", '"' * 80)
    graph.notes = ["x" * 400]
    graph.causes = ["truncated", "treesitter_only_files", "unresolved_calls"]
    out = h._output(trim(graph, keep_nodes=0, keep_edges=0), as_of=SHA, comment="c" * 200)
    assert len(out.node_index) == 1 and reply_chars(out.model_dump()) < 15_000


_TEXT = st.text(min_size=0, max_size=120)


@st.composite
def _graphs(draw) -> DiagramGraph:
    n = draw(st.integers(1, 200))
    nodes = [
        MNode(
            key=f"k{i}",
            label=draw(_TEXT),
            path=draw(st.text(max_size=300)),
            line=draw(st.integers(0, 10**6)),
        )
        for i in range(n)
    ]
    m = draw(st.integers(0, 400))
    edges = [
        MEdge(f"k{draw(st.integers(0, n - 1))}", f"k{draw(st.integers(0, n - 1))}", draw(_TEXT))
        for _ in range(m)
    ]
    ids = {node.key: draw(st.text(max_size=512)) for node in nodes}
    return DiagramGraph(nodes=nodes, edges=edges, title=draw(_TEXT), symbol_ids=ids)


@hsettings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(graph=_graphs())
def test_any_graph_fits_both_caps_without_the_floor_branch(graph):
    errors: list[str] = []
    real = h.logger.error
    h.logger.error = lambda *a, **k: errors.append(str(a))  # type: ignore[method-assign]
    try:
        out = h.fit_to_reply(graph, as_of=SHA, comment="c")
    finally:
        h.logger.error = real  # type: ignore[method-assign]
    assert _served_chars(out) <= MCP_REPLY_MAX_CHARS
    assert utf16_len(out.mermaid) <= TEXT_BUDGET
    assert errors == []
