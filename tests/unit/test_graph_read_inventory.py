"""Every statement of the server that selects from `loom.entity_triples` or
`loom.entity_edges` reads under the support test (`server.memory.store.graph_support`)
or is listed here with what it is for.

A site is a module-level function, method or assignment whose source holds such a
`FROM` or `JOIN`. A site that serves facts builds its statement with `support_sql` or
`window_sql`, which place the test, in the same function: a reader that restates the
rule, or reads the tables with no test, is found here. A statement built from a table
name held in a variable is not seen: the erasure steps and the census build theirs that
way and are held by their own tests."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_READS = re.compile(r"\b(?:FROM|JOIN)\s+loom\.entity_(?:triples|edges)\b")
# The functions of `graph_support` that place the test in a statement.
_PLACES_THE_TEST = re.compile(r"\b(?:support_sql|window_sql)\(")

# The sites that read the tables with no support test, each with what it is for. None
# of them answers a read with a fact.
NOT_SERVING = {
    # Erasure and the census.
    "server/erasure/store/health.py::ORPHAN_GRAPH_NAMESPACES_SQL": (
        "erasure: the namespaces whose graph outlived their memories"
    ),
    "server/observability/integrity_census.py::NEXT_ORG_SQL": "census: the next org with edges",
    "server/observability/integrity_census.py::graph_sql": (
        "census: counts the namespaces with edges and no live memory"
    ),
    # The closes and the repairs of the write side.
    "server/memory/app/edge_repair.py::close_overtaken_values": (
        "repair: the pairs of a row's older values, to end them"
    ),
    "server/memory/app/facts.py::handle_facts_expire_by_adapter": (
        "close: counts the triples an admin's expiry is about to end"
    ),
    "server/memory/app/graph_undo.py::restate_facts": "repair: an Undo restates a row's facts",
    "server/memory/app/graph_undo.py::finish_restated_repair": (
        "repair: an Undo reads back the facts it restated"
    ),
    "server/memory/app/graph_undo.py::_insert_edge_markers": (
        "repair: an Undo reads the pairs it marks restored"
    ),
    "server/memory/app/projections.py::_recorded_close_states": (
        "close: what a write's closes left stored"
    ),
    "server/memory/app/projections.py::_end_triples_slice": "close: the triples a write ends",
    "server/memory/app/projections.py::_end_edges_slice": "close: the pairs a write ends",
    "server/memory/app/projections.py::open_triples_among": (
        "close: which triples are still open after one"
    ),
    "server/memory/app/projections.py::_repair_contradictory_triples": (
        "repair: the open values a new single-valued triple contradicts"
    ),
    "server/memory/app/projections.py::_undo_raced_closes": "repair: a close that lost a race",
    "server/memory/app/triple_follow.py::_plan_chunk": (
        "close: the open triples a retired row stated, to end them"
    ),
    "server/memory/app/triple_projections.py::FACET_LINKS_SQL": (
        "write: the facet triples a projection links to no row"
    ),
    "server/memory/app/triple_projections.py::after_the_close": (
        "close: keeps one value current after ending a triple"
    ),
    "server/memory/app/triple_projections.py::_repair_successors": (
        "repair: the successors of a closed value"
    ),
    "server/memory/store/graph_relink.py::_FACET_ONLY_SQL": (
        "repair: the relink pass leaves facet triples unlinked"
    ),
    "server/memory/store/graph_settle.py::RELATION_ROWS_SQL": (
        "repair: the observations of a single-valued relation, to keep one value current"
    ),
    # The communities worker's list of namespaces: names no entity.
    "server/memory/app/entity_communities.py::_opted_in_namespaces": (
        "the namespaces the communities pass covers"
    ),
}

# The sites a read is served from where another function places the test.
TESTED_ELSEWHERE = {
    "server/memory/store/fact_graph.py::_edge_set_sql": (
        "the edges of `facts.path`: `_path_frontier_sql` places the test over the pairs;"
        " a path over typed triples crosses every open triple, a documented limit"
    ),
    "server/memory/store/graph_reads.py::TOP_ENTITIES_SQL": (
        "ranks the entities of `namespace.summary`: `graph_entities` lists a name only"
        " after `named_statements` found a pair a live row names for it"
    ),
}


def _sites() -> dict[str, str]:
    """`path::name` of each site that reads one of the two tables, with its source."""
    found: dict[str, str] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        if not _READS.search(text):
            continue

        def visit(body: list[ast.stmt], prefix: str, path: Path = path, text: str = text) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    visit(node.body, f"{prefix}{node.name}.")
                    continue
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = node.name
                elif isinstance(node, ast.Assign):
                    name = ast.unparse(node.targets[0])
                elif isinstance(node, ast.AnnAssign):
                    name = ast.unparse(node.target)
                else:
                    continue
                source = ast.get_source_segment(text, node) or ""
                if _READS.search(source):
                    found[f"{path.relative_to(ROOT).as_posix()}::{prefix}{name}"] = source

        visit(ast.parse(text).body, "")
    return found


def test_every_serving_read_of_the_graph_tables_uses_the_support_fragment() -> None:
    # Fails when a statement that selects from the two observation tables neither
    # places the support test nor is listed above: a new reader that serves a deleted
    # memory's facts, or one that restates the rule with its own join.
    sites = _sites()
    listed = NOT_SERVING | TESTED_ELSEWHERE
    untested = sorted(
        site
        for site, source in sites.items()
        if site not in listed and not _PLACES_THE_TEST.search(source)
    )
    assert untested == [], (
        "these read loom.entity_triples or loom.entity_edges with no support test: build the"
        " statement with graph_support.support_sql, or list a statement that serves no fact"
        f" in NOT_SERVING with what it is for: {untested}"
    )


def test_the_lists_name_only_statements_that_exist_and_place_no_test() -> None:
    # Fails when a listed site is gone or renamed, or places the test itself: the
    # lists only shrink, so a stale line cannot excuse a later statement of that name.
    sites = _sites()
    assert not set(NOT_SERVING) & set(TESTED_ELSEWHERE)
    for site in NOT_SERVING | TESTED_ELSEWHERE:
        assert site in sites, f"{site} reads neither table any more: remove its line"
        assert not _PLACES_THE_TEST.search(sites[site]), f"{site} places the test: remove its line"


def test_the_readers_of_this_inventory_place_the_test() -> None:
    # Fails when a reader the inventory counts on is moved out of sight of it: each of
    # these serves facts and must be found reading a table under the test.
    sites = _sites()
    serving = {
        "server/memory/store/fact_graph.py::_traverse_hop_sql",
        "server/memory/store/fact_relations.py::list_sql",
        "server/memory/store/fact_relations.py::related_sql",
        "server/memory/store/fact_relations.py::related_window_sql",
        "server/memory/store/graph_reads.py::expansion_hop_sql",
        "server/memory/store/graph_reads.py::triple_match_sql",
        "server/memory/store/graph_reads.py::community_pairs_sql",
        "server/memory/store/graph_reads.py::export_pairs_sql",
        "server/memory/store/graph_reads.py::export_relations_sql",
    }
    assert serving <= set(sites)
    assert all(_PLACES_THE_TEST.search(sites[site]) for site in serving)
