"""The calls diagram's pure half (`server/code/domain/diagram.py` `calls_graph`): the
walks' edges ranked by hop, folded past the caps, and summarized with the levers left."""

from __future__ import annotations

from server.code.domain.diagram import (
    SUBGRAPHS_MAX,
    Site,
    Symbol,
    calls_graph,
    short_name,
    summary_for,
)
from server.code.domain.index.epistemic import (
    CAUSE_AMBIGUOUS,
    CAUSE_TREESITTER,
    CAUSE_TRUNCATED,
    CAUSES,
)
from server.code.domain.mermaid import check_flowchart, render_flowchart


def _sym(key: str, path: str = "", line: int = 1, tier: str = "scip") -> Symbol:
    return Symbol(f"pkg.mod::C::{key}", path, line, tier)


def _site(src: str, dst: str, line: int = 1, conf: float = 0.9, tier: str = "scip") -> Site:
    return Site(src, dst, f"src/{src}.py", line, conf, tier)


def _graph(callers=(), callees=(), *, symbols=None, direction="both", depth=1, max_nodes=60, **kw):
    walks = {}
    if direction in ("both", "callers"):
        walks["callers"] = list(callers)
    if direction in ("both", "callees"):
        walks["callees"] = list(callees)
    keys = {k for s in [*callers, *callees] for k in (s.src, s.dst)} | {"S"}
    symbols = symbols or {k: _sym(k, f"src/{k}.py") for k in keys}
    return calls_graph(
        walks,
        starts={d: ["S"] for d in walks},
        subjects=["S"],
        symbols=symbols,
        direction=direction,
        depth=depth,
        max_nodes=max_nodes,
        max_edges=kw.pop("max_edges", 120),
        **kw,
    )


def _keys(graph) -> list[str]:
    return [n.key for n in graph.nodes]


def _text(graph) -> str:
    return render_flowchart(
        graph.mermaid_nodes(), graph.edges, direction=graph.direction, subgraphs=graph.subgraphs
    )


def test_nodes_rank_by_hop_from_the_subject():
    graph = _graph([_site("A", "S"), _site("B", "A")], [_site("S", "C")], depth=2)
    hops = {"S": 0, "A": 1, "C": 1, "B": 2}
    assert [hops[k] for k in _keys(graph)] == sorted(hops[k] for k in _keys(graph))
    assert _keys(graph)[0] == "S"


def test_ties_rank_by_strongest_edge_then_compiler_tier_then_place():
    symbols = {
        "S": _sym("S", "src/s.py"),
        "A": _sym("A", "src/z.py", tier="treesitter"),
        "B": _sym("B", "src/y.py", tier="scip"),
        "C": _sym("C", "src/a.py", tier="scip"),
        "D": _sym("D", "src/b.py", tier="scip"),
    }
    callers = [
        _site("A", "S", conf=0.95),
        _site("B", "S", conf=0.95),
        _site("C", "S", conf=0.5),
        _site("D", "S", conf=0.5),
    ]
    graph = _graph(callers, symbols=symbols, direction="callers")
    assert _keys(graph) == ["S", "B", "A", "C", "D"]


def test_past_max_nodes_the_rest_fold_into_the_more_node():
    callers = [_site(f"A{i}", "S", line=i) for i in range(9)]
    graph = _graph(callers, direction="callers", max_nodes=5)
    nodes = graph.mermaid_nodes()
    assert len(nodes) == 5 and nodes[-1].label == "6 more not shown" and nodes[-1].cls == "more"
    assert graph.omitted_nodes == 6 and graph.truncated
    # an edge to a folded node is counted, never drawn
    assert len(graph.edges) == 3 and graph.omitted_edges == 6
    assert CAUSE_TRUNCATED in graph.causes and graph.epistemic == "lower_bound"
    assert check_flowchart(_text(graph)) == []


def test_sites_of_one_pair_merge_and_label_their_count():
    graph = _graph([_site("A", "S", line=1), _site("A", "S", line=2), _site("A", "S", line=2)])
    assert [(e.src, e.dst, e.label) for e in graph.edges] == [("A", "S", "2 calls")]
    single = _graph([_site("A", "S")])
    assert single.edges[0].label == ""


def test_an_edge_under_the_solid_confidence_is_dotted():
    graph = _graph([_site("A", "S", conf=0.5)], [_site("S", "B", conf=0.8)])
    assert {(e.src, e.dst): e.style for e in graph.edges} == {
        ("A", "S"): "dotted",
        ("S", "B"): "solid",
    }


def test_the_subject_is_touched_and_a_spanless_symbol_is_external():
    symbols = {"S": _sym("S", "src/s.py", 4), "X": Symbol("std::fmt::write")}
    graph = _graph(callees=[_site("S", "X")], symbols=symbols, direction="callees")
    by_key = {n.key: n for n in graph.nodes}
    assert by_key["S"].cls == "touched" and by_key["S"].label == "C::S (src/s.py:4)"
    assert by_key["X"].cls == "external" and by_key["X"].label == "fmt::write"
    assert by_key["X"].path == "" and by_key["X"].line == 0


def test_a_file_is_a_subgraph_only_when_it_holds_two_nodes():
    symbols = {
        "S": _sym("S", "src/s.py"),
        "A": _sym("A", "src/a.py", 1),
        "B": _sym("B", "src/a.py", 9),
        "C": _sym("C", "src/c.py"),
    }
    graph = _graph([_site("A", "S"), _site("B", "S"), _site("C", "S")], symbols=symbols)
    assert [(s.key, s.title) for s in graph.subgraphs] == [("src/a.py", "src/a.py")]
    assert {n.key: n.group for n in graph.nodes} == {
        "S": "",
        "A": "src/a.py",
        "B": "src/a.py",
        "C": "",
    }


def test_at_most_forty_files_are_subgraphs():
    symbols = {"S": _sym("S", "src/s.py")}
    callers = []
    for f in range(SUBGRAPHS_MAX + 5):
        for j in range(2):
            key = f"F{f}_{j}"
            symbols[key] = _sym(key, f"src/f{f:02d}.py", j + 1)
            callers.append(_site(key, "S"))
    graph = _graph(callers, symbols=symbols, direction="callers", max_nodes=200)
    assert len(graph.subgraphs) == SUBGRAPHS_MAX
    assert check_flowchart(_text(graph)) == []


def test_the_walks_causes_merge_in_the_envelope_order():
    causes = [CAUSE_TRUNCATED, CAUSE_TREESITTER, CAUSE_AMBIGUOUS, CAUSE_TREESITTER]
    graph = _graph([_site("A", "S")], causes=causes)
    assert graph.causes == [c for c in CAUSES if c in causes]
    assert graph.causes.index(CAUSE_AMBIGUOUS) < graph.causes.index(CAUSE_TRUNCATED)
    assert graph.epistemic == "lower_bound"
    exact = _graph([_site("A", "S")])
    assert exact.causes == [] and exact.epistemic == "exact"


def test_a_walk_stopped_at_its_cap_is_truncated_and_says_so():
    graph = _graph([_site("A", "S")], walk_cap=400)
    assert graph.truncated and CAUSE_TRUNCATED in graph.causes
    assert "walk truncated at 400 edges" in summary_for(graph)


def test_edges_past_the_cap_are_counted_and_named():
    graph = _graph([_site(f"A{i}", "S") for i in range(4)], direction="callers", max_edges=2)
    assert len(graph.edges) == 2 and graph.omitted_edges == 2
    assert "2 edges past the cap" in summary_for(graph)


def test_the_summary_names_the_levers_still_open():
    callers = [_site(f"A{i}", "S") for i in range(9)]
    both = summary_for(_graph(callers, depth=2, max_nodes=5))
    assert both.endswith("— narrow with direction=callers or depth=1.")
    assert both.startswith("Calls diagram of C::S (both directions, depth 2): 4 nodes")
    one = summary_for(_graph(callers, direction="callers", max_nodes=5))
    assert one.endswith("— raise max_nodes (up to 200).")
    callers = [_site(f"A{i:03d}", "S") for i in range(205)]
    top = summary_for(_graph(callers, direction="callers", max_nodes=200, max_edges=400))
    assert top.endswith("; 7 more not shown.")


def test_a_diagram_drawn_whole_ends_at_its_counts():
    graph = _graph([_site("A", "S")], [_site("S", "B")])
    assert (
        summary_for(graph) == "Calls diagram of C::S (both directions, depth 1): 3 nodes, 2 edges."
    )


def test_short_names_keep_two_segments_and_drop_a_dotted_module_with_a_path():
    assert short_name("a.b.c.Foo.bar") == "Foo.bar"
    assert short_name("ns::Klass::method") == "Klass::method"
    assert short_name("pkg.models::save", module=False) == "save"
    assert short_name("pkg.models::save") == "pkg.models::save"
    long = short_name("x::" + "y" * 60)
    assert len(long) == 40 and long.startswith("…")
