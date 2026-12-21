"""The pure half of a `facts.traverse` closure (`server.memory.domain.graph_closure`): the
order a walk reaches names in, the chain behind each node, the hop and node caps, the
`truncated` flag, identity clusters and hidden names."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.memory.domain.graph_closure import ClosureWalk
from server.memory.domain.graph_path import PathEdge, Side


def _row(src: str, dst: str, w: int, relation: str = "depend_on") -> dict[str, Any]:
    return {
        "src": src,
        "dst": dst,
        "relation": relation,
        "direction": "out",
        "pair_co_occur": w,
        "provenance": "extracted",
        "valid_from": None,
        "valid_to": None,
    }


def _walk(max_hops: int = 4, max_nodes: int = 400, seeds: Sequence[str] = ("s",)) -> ClosureWalk:
    return ClosureWalk(
        Side(root=seeds[0], spellings=tuple(seeds[1:])), max_hops=max_hops, max_nodes=max_nodes
    )


def _seen(
    walk: ClosureWalk,
    rows: Sequence[Mapping[str, Any]],
    clusters: Mapping[str, Sequence[str]] | None = None,
    hidden: Iterable[str] = (),
) -> dict[str, Sequence[str]]:
    """What `see` answers for the hop's fresh names: each visible one with its cluster."""
    gone = set(hidden)
    return {n: (clusters or {}).get(n, (n,)) for n in walk.fresh(rows) if n not in gone}


def _hop(
    walk: ClosureWalk,
    rows: Sequence[Mapping[str, Any]],
    clusters: Mapping[str, Sequence[str]] | None = None,
    hidden: Iterable[str] = (),
) -> None:
    """One hop as the handler runs it: `see` about the fresh names, then take."""
    walk.take(rows, _seen(walk, rows, clusters, hidden))


def _graph(walk: ClosureWalk, edges: Mapping[str, list[tuple[str, int]]]) -> None:
    """Walk `edges` (src -> [(dst, weight)]) to the end, each frontier's rows as the hop
    statement returns them: the names it binds as visited left out."""
    while not walk.done():
        visited = set(walk.visited())
        rows = [
            _row(src, dst, w)
            for src in walk.frontier()
            for dst, w in edges.get(src, [])
            if dst not in visited
        ]
        _hop(walk, rows)


def test_each_name_is_reached_at_its_first_hop_by_its_strongest_edge() -> None:
    # Fails when a node is listed at a later hop than the first that reaches it, or its
    # chain runs through the weaker of two parents.
    walk = _walk()
    _graph(walk, {"s": [("b", 3), ("c", 5)], "b": [("d", 2)], "c": [("d", 1)], "d": [("e", 1)]})
    assert [(n.entity, n.hop) for n in walk.nodes.values()] == [
        ("c", 1),
        ("b", 1),
        ("d", 2),
        ("e", 3),
    ]
    path, edges = walk.chain("e")
    assert path == ["s", "b", "d", "e"]
    assert edges == [
        PathEdge("s", "b", "depend_on", "out", 3),
        PathEdge("b", "d", "depend_on", "out", 2),
        PathEdge("d", "e", "depend_on", "out", 1),
    ]


def test_a_cycle_is_not_followed_back() -> None:
    walk = _walk()
    _graph(walk, {"s": [("b", 1)], "b": [("c", 1)], "c": [("s", 1), ("b", 1)]})
    assert list(walk.nodes) == ["b", "c"]
    assert walk.done() and not walk.truncated and walk.hop == 3


def test_the_walk_stops_at_max_hops() -> None:
    walk = _walk(max_hops=2)
    _graph(walk, {"s": [("a", 1)], "a": [("b", 1)], "b": [("c", 1)]})
    assert list(walk.nodes) == ["a", "b"]
    assert walk.hop == 2 and not walk.truncated


def test_one_node_reached_by_several_relations_and_parents_takes_one_place() -> None:
    # Fails when `truncated` counts rows or edges, not new names.
    walk = _walk(max_nodes=2)
    rows = [
        _row("s", "x", 5, "depend_on"),
        _row("s", "x", 3, "require"),
        _row("t", "x", 4),
        _row("s", "y", 2),
    ]
    _hop(walk, rows)
    assert list(walk.nodes) == ["x", "y"] and not walk.truncated
    assert walk.chain("x")[1] == [PathEdge("s", "x", "depend_on", "out", 5)]


def test_more_new_names_than_room_keeps_the_strongest_and_truncates() -> None:
    walk = _walk(max_nodes=2)
    _hop(walk, [_row("s", "x", 5), _row("s", "z", 1), _row("s", "y", 2)])
    assert walk.truncated and walk.done()
    assert list(walk.nodes) == ["x", "y"]
    # The name left out is neither reached nor hidden.
    assert "z" not in walk.side.parents and "z" not in walk.hidden


def test_room_zero_still_reads_whether_more_exist() -> None:
    walk = _walk(max_nodes=1)
    _hop(walk, [_row("s", "x", 1)])
    assert walk.room() == 0 and not walk.done()
    _hop(walk, [])
    assert not walk.truncated
    walk = _walk(max_nodes=1)
    _hop(walk, [_row("s", "x", 1)])
    _hop(walk, [_row("x", "y", 1)])
    assert walk.truncated and list(walk.nodes) == ["x"]


def test_visited_names_the_statement_could_not_bind_neither_count_nor_return() -> None:
    # The statement binds the visited names that fit one parameter; the others can come
    # back, once each, and `cap` leaves them room so `truncated` stays exact.
    walk = _walk(max_nodes=3)
    _hop(walk, [_row("s", "a", 3), _row("s", "b", 2)])
    visited = walk.visited()
    assert visited == ["s", "a", "b"]
    bound = 1  # only "s" fit
    assert walk.cap(bound) == walk.room() + 1 + 2 == 4
    rows = [_row("a", "b", 9), _row("b", "a", 8), _row("a", "c", 1), _row("b", "s", 7)]
    assert walk.fresh(rows) == ["c"]
    _hop(walk, rows)
    assert not walk.truncated
    assert list(walk.nodes) == ["a", "b", "c"]


def test_a_name_two_chunks_return_is_one_node_through_the_stronger_edge() -> None:
    walk = _walk(seeds=("s", "s2"))
    first_chunk = [_row("s", "x", 1), _row("s", "y", 4)]
    second_chunk = [_row("s2", "x", 6)]
    _hop(walk, first_chunk + second_chunk)
    assert list(walk.nodes) == ["x", "y"]
    assert walk.chain("x") == (["s2", "x"], [PathEdge("s2", "x", "depend_on", "out", 6)])


def test_a_cluster_is_one_node_and_walks_on_from_every_name() -> None:
    walk = _walk()
    _hop(walk, [_row("s", "x", 2)], clusters={"x": ("X", "x", "x2")})
    assert set(walk.frontier()) == {"x", "X", "x2"}
    _hop(walk, [_row("x2", "y", 1)])
    assert [(n.entity, n.spellings) for n in walk.nodes.values()] == [("X", ["x"]), ("y", ["y"])]
    path, edges = walk.chain("y")
    assert path == ["s", "X", "y"]
    assert [(e.entity_a, e.entity_b) for e in edges] == [("s", "x"), ("x2", "y")]


def test_room_counts_listed_nodes_not_spellings() -> None:
    # Two names of one cluster reached in one hop are one node; the cluster's names the
    # walk joined take no place.
    walk = _walk(max_nodes=3)
    cluster = ("X", "x", "x2", "x3")
    _hop(walk, [_row("s", "x", 2), _row("s", "x2", 1)], clusters={"x": cluster, "x2": cluster})
    assert [(n.entity, n.spellings) for n in walk.nodes.values()] == [("X", ["x", "x2"])]
    assert walk.room() == 2
    assert set(walk.frontier()) == {"x", "x2", "X", "x3"}


def test_the_node_cap_cuts_by_cluster_after_see() -> None:
    # Fails when the cap is cut on stored names before `see` folds them: x and x2 are one
    # node, so X and y fit under max_nodes=2, and only a third node truncates.
    cluster = ("X", "x", "x2")
    for extra, truncated in (([], False), ([_row("s", "z", 2)], True)):
        walk = _walk(max_nodes=2)
        rows = [_row("s", "x", 5), _row("s", "x2", 4), _row("s", "y", 3), *extra]
        clusters = {"x": cluster, "x2": cluster}
        assert walk.overflows(rows, _seen(walk, rows, clusters)) is truncated
        _hop(walk, rows, clusters=clusters)
        assert [(n.entity, n.spellings) for n in walk.nodes.values()] == [
            ("X", ["x", "x2"]),
            ("y", ["y"]),
        ]
        assert walk.truncated is truncated
        assert "z" not in walk.side.parents and "z" not in walk.hidden


def test_a_hidden_name_takes_no_place_at_the_cap() -> None:
    walk = _walk(max_nodes=1)
    rows = [_row("s", "h", 5), _row("s", "x", 4)]
    assert not walk.overflows(rows, _seen(walk, rows, hidden={"h"}))
    _hop(walk, rows, hidden={"h"})
    assert list(walk.nodes) == ["x"] and not walk.truncated


def test_overflows_counts_the_names_of_the_rows_it_is_given() -> None:
    # Fails when one chunk's names count against another's: `see` answered for both
    # chunks, and only the second chunk's names make more nodes than the room of 2.
    walk = _walk(max_nodes=2)
    a = [_row("s", "a", 7)]
    b = [_row("s", "b1", 5), _row("s", "b2", 4), _row("s", "b3", 3)]
    seen = _seen(walk, a + b)
    assert not walk.overflows(a, seen)
    assert walk.overflows(b, seen)
    assert not walk.overflows(b, _seen(walk, b, hidden={"b3"}))


def test_a_new_name_of_a_listed_node_takes_no_place() -> None:
    # A name the cluster's join did not reach comes back a hop later: it is a spelling of
    # the node, not a new node, even with no room left.
    walk = _walk(max_nodes=1)
    _hop(walk, [_row("s", "x", 2)])
    rows = [_row("x", "x9", 1)]
    seen = _seen(walk, rows, clusters={"x9": ("x", "x9")})
    assert not walk.overflows(rows, seen)
    walk.take(rows, seen)
    assert [(n.entity, n.spellings) for n in walk.nodes.values()] == [("x", ["x", "x9"])]
    assert not walk.truncated and walk.frontier() == ["x9"]


def test_max_nodes_lists_that_many_nodes_from_a_graph_of_clusters() -> None:
    # Fails when the cap is spent on the names of each cluster: hop 1 joins 15 names, and
    # hop 2 still has room for five nodes.
    for extra, truncated in ((0, False), (1, True)):
        walk = _walk(max_nodes=10)
        clusters = {f"c{i}": (f"C{i}", f"c{i}", f"c{i}a", f"c{i}b") for i in range(5)}
        _hop(walk, [_row("s", f"c{i}", 10 - i) for i in range(5)], clusters=clusters)
        assert walk.room() == 5
        rows = [_row(f"c{i % 5}a", f"d{i}", 6 - i) for i in range(5 + extra)]
        _hop(walk, rows)
        assert len(walk.nodes) == 10 and walk.truncated is truncated


def test_a_hidden_name_is_not_listed_expanded_reached_again_or_chained_through() -> None:
    walk = _walk()
    _hop(walk, [_row("s", "h", 5), _row("s", "x", 1)], hidden={"h"})
    assert list(walk.nodes) == ["x"]
    assert walk.frontier() == ["x"]
    assert "h" not in walk.side.parents and "h" in walk.visited()
    # Reached again from another node, and a row from it: neither is taken nor counted.
    rows = [_row("x", "h", 9), _row("h", "y", 9)]
    assert walk.fresh(rows) == []
    _hop(walk, rows)
    assert list(walk.nodes) == ["x"]
    assert walk.done()


def test_a_hidden_name_spends_no_room() -> None:
    walk = _walk(max_nodes=2)
    _hop(walk, [_row("s", "h", 5), _row("s", "x", 1)], hidden={"h"})
    assert walk.room() == 1 and not walk.truncated
    _hop(walk, [_row("h", "y", 9), _row("x", "z", 1)])
    assert list(walk.nodes) == ["x", "z"] and not walk.truncated


def test_each_node_keeps_the_provenance_of_its_edge() -> None:
    walk = _walk()
    _hop(walk, [_row("s", "x", 2) | {"provenance": "facet"}])
    assert walk.nodes["x"].provenance == "facet"
