"""The module diagram's pure half (`server/code/domain/diagram.py`): the edge read folded
per callee directory, then directories, externals, caps and the summary."""

from __future__ import annotations

from server.code.domain.diagram import (
    CAUSE_CALLS_ONLY,
    CAUSE_MODULE_EDGES_CAPPED,
    CAUSE_MODULE_EDGES_SKIPPED,
    EXTERNALS_MAX,
    SUMMARY_MAX,
    ModuleDir,
    ModuleEdge,
    external_bucket,
    fold_module_edges,
    module_graph,
    summary_for,
)
from server.code.domain.index.epistemic import CAUSE_TREESITTER, CAUSE_TRUNCATED
from server.code.domain.mermaid import check_flowchart, render_flowchart


def _pair(src: str, sym: str, sites: int = 1, conf: float = 0.9, seen: bool = True) -> dict:
    return {
        "src_key": src,
        "to_symbol_id": sym,
        "sites": sites,
        "top_confidence": conf,
        "compiler_seen": seen,
    }


def _edge(
    src: str, dst: str, sites: int = 1, conf: float = 0.9, seen: bool = True, inside: bool = True
) -> ModuleEdge:
    return ModuleEdge(src, dst, inside, sites, conf, seen)


def _graph(dirs, edges, *, depth=2, max_nodes=60, max_edges=120, base="src/", **kw):
    return module_graph(
        [ModuleDir(k, n) for k, n in dirs],
        edges,
        base=base,
        depth=depth,
        requested_depth=kw.pop("requested_depth", depth),
        max_nodes=max_nodes,
        max_edges=max_edges,
        scope_files=kw.pop("scope_files", sum(n for _, n in dirs)),
        keys_total=kw.pop("keys_total", len(dirs)),
        **kw,
    )


def _text(graph) -> str:
    return render_flowchart(
        graph.mermaid_nodes(), graph.edges, direction=graph.direction, subgraphs=graph.subgraphs
    )


def _labels(graph) -> list[str]:
    return [n.label for n in graph.mermaid_nodes()]


def _drawn(graph) -> set[tuple[str, str]]:
    return {(e.src, e.dst) for e in graph.edges}


# ---- fold_module_edges -----------------------------------------------------------------


def test_two_callees_in_one_directory_sum_their_sites_and_keep_the_best_evidence():
    pairs = [_pair("a", "s1", 3, 0.5, False), _pair("a", "s2", 2, 0.9, True)]
    paths = {"s1": "src/b/x.py", "s2": "src/b/y.py"}
    rows, capped = fold_module_edges(pairs, paths, prefix="src/", base="src/")
    assert rows == [ModuleEdge("a", "b", True, 5, 0.9, True)] and not capped


def test_a_callee_with_no_live_definition_is_dropped():
    rows, _ = fold_module_edges([_pair("a", "gone")], {}, prefix="src/", base="src/")
    assert rows == []


def test_a_callee_in_the_root_directory_has_an_empty_directory():
    rows, _ = fold_module_edges([_pair("a", "s")], {"s": "setup.py"}, prefix="", base="")
    assert rows == [ModuleEdge("a", "", True, 1, 0.9, True)]


def test_a_callee_outside_the_prefix_keeps_its_whole_directory():
    rows, _ = fold_module_edges(
        [_pair("a", "s")], {"s": "lib/core/x.py"}, prefix="src/", base="src/"
    )
    assert rows == [ModuleEdge("a", "lib/core", False, 1, 0.9, True)]


def test_the_fold_is_sorted_by_sites_and_cut_at_the_limit():
    pairs = [_pair("a", f"s{i}", sites=i + 1) for i in range(5)]
    paths = {f"s{i}": f"src/d{i}/x.py" for i in range(5)}
    rows, capped = fold_module_edges(pairs, paths, prefix="src/", base="src/", limit=3)
    assert [r.sites for r in rows] == [5, 4, 3] and capped


# ---- module_graph -----------------------------------------------------------------------


def test_keys_are_cut_to_the_depth_and_their_files_summed():
    graph = _graph([("a/b/c", 2), ("a/b/d", 3), ("e", 1)], [], depth=2)
    assert _labels(graph) == ["a/b/ (5 files)", "e/ (1 file)"]
    assert summary_for(graph) == (
        "Module diagram of src/ to depth 2: 2 directories, 0 edges (call sites aggregated)."
    )
    assert summary_for(_graph([("a", 1)], [])).startswith(
        "Module diagram of src/ to depth 2: 1 directory, 0 edges"
    )


def test_the_files_directly_under_the_base_are_one_node():
    graph = _graph([("", 2), ("a", 1)], [], base="")
    assert _labels(graph) == ["(root) (2 files)", "a/ (1 file)"]
    assert _labels(_graph([("", 2)], []))[0] == "src/ (2 files)"


def test_an_edge_inside_one_directory_is_not_drawn():
    graph = _graph([("a", 1), ("b", 1)], [_edge("a", "a", 9), _edge("a", "b", 1)])
    assert _drawn(graph) == {("d:a", "d:b")} and graph.omitted_edges == 0


def test_a_callee_below_the_drawn_depth_lands_on_its_directory():
    graph = _graph([("a", 1), ("b/c", 1)], [_edge("a", "b/c/d/e")], depth=2)
    assert _drawn(graph) == {("d:a", "d:b/c")}


def test_external_buckets_follow_the_shared_prefix_rule():
    assert external_bucket("server/code/", "server/core/x") == "server/core/"
    assert external_bucket("server/code/", "lib/a") == "lib/"
    assert external_bucket("", "lib/a") == "lib/"
    assert external_bucket("server/", "") == ""


def test_the_externals_reached_most_are_drawn_up_to_their_cap():
    edges = [_edge("a", f"ext{i}/x", sites=i + 1, inside=False) for i in range(EXTERNALS_MAX + 3)]
    graph = _graph([("a", 1)], edges, base="")
    externals = [n for n in graph.nodes if n.cls == "external"]
    assert len(externals) == EXTERNALS_MAX
    assert externals[0].label == f"ext{EXTERNALS_MAX + 2}/ (outside)"
    assert graph.omitted_edges == 3 and graph.truncated
    # a/ holds every file in scope, so no narrower prefix is named
    assert summary_for(graph).endswith("; 3 edges to or from directories not drawn.")
    # one node in five under a small max_nodes
    small = _graph([("a", 1)], edges, base="", max_nodes=10)
    assert sum(n.cls == "external" for n in small.nodes) == 2


def test_a_tree_too_wide_is_drawn_shallower_and_says_so():
    dirs = [(f"a/{i}", 1) for i in range(8)] + [("b", 1)]
    graph = _graph(dirs, [], depth=2, max_nodes=5)
    assert _labels(graph) == ["a/ (8 files)", "b/ (1 file)"]
    summary = summary_for(graph)
    assert "to depth 1" in summary and "depth lowered from 2 to fit 5 nodes" in summary
    assert summary.endswith(" Narrow with prefix=src/a/.")


def test_the_narrowing_prefix_is_whole_when_the_summary_is_cut():
    base = "services/payments/internal/adapters/storage/postgres/versions/"
    assert len(base) > 60
    lever = f" Narrow with prefix={base}migrations/."
    folded = _graph([("migrations", 9), ("seeds", 1)], [], base=base, edges_skipped=True)
    assert summary_for(folded).endswith(lever)
    # past SUMMARY_MAX the clauses yield, each whole, never the prefix
    dirs = [("migrations/a", 50)] + [(f"d{i:02d}/x", 1) for i in range(40)]
    edges = [_edge("migrations/a", f"d{i:02d}/x") for i in range(40)]
    wide = _graph(dirs, edges, base=base, max_nodes=5, max_edges=1, edges_capped=True)
    summary = summary_for(wide)
    assert len(summary) <= SUMMARY_MAX and summary.endswith("…" + lever)
    clauses = summary.removesuffix("…" + lever).split("; ")[1:]
    assert clauses == wide.notes[: len(clauses)]
    assert 0 < len(clauses) < len(wide.notes)
    # a prefix too long to quote within the line is named by where to find it
    deep = base * 3
    summary = summary_for(
        _graph([("migrations", 9), ("seeds", 1)], [], base=deep, edges_skipped=True)
    )
    assert summary.endswith(" Narrow with prefix set to a directory path from node_index.")
    assert len(summary) <= SUMMARY_MAX


def test_the_narrowing_prefix_never_names_the_scope_again():
    """A directory holding every file in scope is the scope itself: the advice names the
    largest directory of the first level down that splits the files, and none when the
    read holds no such level. Under prefix=src the base is the root."""
    dirs = [("src/a", 15_000), ("src/b", 9_000), ("src", 1_000)]
    graph = _graph(dirs, [], base="", edges_skipped=True)
    assert summary_for(graph).endswith(" Narrow with prefix=src/a/.")
    java = [("src/main/java/a", 15_000), ("src/main/java/b", 10_000)]
    deep = _graph(java, [], depth=4, base="", edges_skipped=True)
    assert summary_for(deep).endswith(" Narrow with prefix=src/main/java/a/.")
    flat = _graph([("src", 25_000)], [], depth=1, base="", edges_skipped=True)
    assert summary_for(flat).endswith("; 25,000 files in scope, so no call edges were read.")


def test_a_diagram_drawn_whole_ends_at_its_counts():
    graph = _graph([("a", 3), ("b", 1)], [_edge("a", "b")])
    assert summary_for(graph) == (
        "Module diagram of src/ to depth 2: 2 directories, 1 edge (call sites aggregated)."
    )
    assert not graph.truncated and CAUSE_TRUNCATED not in graph.causes


def test_past_max_nodes_at_depth_one_the_smallest_directories_fold_into_more():
    dirs = [(f"d{i:02d}", 100 - i) for i in range(10)]
    edges = [_edge("d00", "d09"), _edge("d00", "d01")]
    graph = _graph(dirs, edges, depth=1, max_nodes=5)
    assert len(graph.mermaid_nodes()) == 5
    assert _labels(graph)[-1] == "6 more directories not shown"
    assert _drawn(graph) == {("d:d00", "d:d01")}
    assert graph.omitted_nodes == 6 and graph.omitted_edges == 1 and graph.truncated
    assert "6 more directories folded" in summary_for(graph)
    assert "Narrow with prefix=src/d00/." in summary_for(graph)
    assert check_flowchart(_text(graph)) == []


def test_the_directories_a_cut_tree_read_left_out_are_folded_too():
    dirs = [(f"d{i:02d}", 100 - i) for i in range(10)]
    graph = _graph(dirs, [], depth=1, max_nodes=5, keys_total=13)
    assert [n.key for n in graph.nodes] == ["d:d00", "d:d01", "d:d02", "d:d03"]
    assert graph.omitted_nodes == 9 and graph.truncated
    assert _labels(graph)[-1] == "9 more directories not shown"
    assert "9 more directories folded" in summary_for(graph)


def test_edges_past_the_cap_keep_the_most_sites():
    dirs = [(f"d{i}", 1) for i in range(5)]
    edges = [_edge("d0", f"d{i}", sites=i) for i in range(1, 5)]
    graph = _graph(dirs, edges, max_edges=2)
    assert [e.label for e in graph.edges] == ["4 calls", "3 calls"]
    assert graph.omitted_edges == 2 and "2 edges past the cap" in summary_for(graph)


def test_an_edge_under_the_solid_confidence_is_dotted():
    graph = _graph([("a", 1), ("b", 1), ("c", 1)], [_edge("a", "b", conf=0.79), _edge("a", "c")])
    styles = {(e.src, e.dst): e.style for e in graph.edges}
    assert styles == {("d:a", "d:b"): "dotted", ("d:a", "d:c"): "solid"}


def test_compiler_evidence_drives_the_tier_and_the_treesitter_cause():
    dirs = [("a", 1), ("b", 1), ("c", 1)]
    scip = _graph(dirs, [_edge("a", "b", seen=True)])
    assert scip.tier == "scip" and CAUSE_TREESITTER not in scip.causes
    mixed = _graph(dirs, [_edge("a", "b", seen=True), _edge("a", "c", seen=False)])
    assert mixed.tier == "mixed" and CAUSE_TREESITTER in mixed.causes
    named = _graph(dirs, [_edge("a", "c", seen=False)])
    assert named.tier == "treesitter"
    assert _graph(dirs, []).tier == ""


def test_every_module_diagram_says_it_draws_calls_only():
    graph = _graph([("a", 1)], [])
    assert graph.causes == [CAUSE_CALLS_ONLY] and graph.epistemic == "lower_bound"


def test_a_scope_too_large_for_edges_and_a_capped_read_say_so():
    skipped = _graph([("a", 1)], [], edges_skipped=True, scope_files=25_000)
    assert skipped.causes == [CAUSE_CALLS_ONLY, CAUSE_MODULE_EDGES_SKIPPED, CAUSE_TRUNCATED]
    assert skipped.truncated
    assert "25,000 files in scope, so no call edges were read" in summary_for(skipped)
    capped = _graph([("a", 1), ("b", 1)], [_edge("a", "b")], edges_capped=True)
    assert capped.causes == [CAUSE_CALLS_ONLY, CAUSE_MODULE_EDGES_CAPPED, CAUSE_TRUNCATED]
    assert capped.truncated
    assert "not every call edge was read" in summary_for(capped)


def test_directories_sharing_a_first_level_are_one_subgraph():
    graph = _graph([("a/b", 1), ("a/c", 1), ("d", 1)], [_edge("a/b", "a/c")])
    assert [(s.key, s.title) for s in graph.subgraphs] == [("a", "src/a/")]
    assert {n.key: n.group for n in graph.nodes} == {"d:a/b": "a", "d:a/c": "a", "d:d": ""}
    assert check_flowchart(_text(graph)) == []
