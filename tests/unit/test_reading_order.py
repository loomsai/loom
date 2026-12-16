"""The reading order of a review brief's touched definitions: entry points in file order,
each followed depth first by what it calls, a definition read once, cycles broken where
they are first read again, and the PR's test files last."""

from __future__ import annotations

import random

from server.code.domain.reading_order import Node, Step, reading_order

A = Node("src/a.py", 1, "a")
B = Node("src/b.py", 1, "b")
C = Node("src/c.py", 1, "c")
D = Node("src/d.py", 1, "d")


def _order(steps: list[Step]) -> list[tuple[str, int, str]]:
    return [(s.qualified_name or s.path, s.depth, s.role) for s in steps]


def test_a_call_chain_reads_in_call_order_then_its_test() -> None:
    steps = reading_order([C, A, B], [(A, B), (B, C)], ["tests/test_a.py"])
    assert _order(steps) == [
        ("a", 0, "entry"),
        ("b", 1, "callee"),
        ("c", 2, "callee"),
        ("tests/test_a.py", 0, "test"),
    ]
    assert steps[-1] == Step("test", "tests/test_a.py", "", 0, 0, "test", ())
    assert steps[1] == Step("symbol", "src/b.py", "b", 1, 1, "callee", ("a",))


def test_a_diamond_reads_the_shared_callee_once_where_it_is_first_reached() -> None:
    steps = reading_order([A, B, C], [(A, B), (A, C), (B, C)], [])
    assert _order(steps) == [("a", 0, "entry"), ("b", 1, "callee"), ("c", 2, "callee")]
    assert steps[2].called_by == ("a", "b")


def test_entry_points_come_in_file_order() -> None:
    late, early = Node("src/z.py", 1, "z"), Node("src/m.py", 30, "m")
    first = Node("src/m.py", 4, "first")
    steps = reading_order([late, early, first], [], [])
    assert [s.qualified_name for s in steps] == ["first", "m", "z"]
    assert {s.role for s in steps} == {"entry"}


def test_a_cycle_no_one_else_calls_starts_at_its_first_node_in_file_order() -> None:
    steps = reading_order([C, B], [(B, C), (C, B)], [])
    assert _order(steps) == [("b", 0, "entry"), ("c", 1, "callee")]
    # a cycle an entry point reaches is read from there, once
    steps = reading_order([A, B, C], [(A, C), (B, C), (C, B)], [])
    assert _order(steps) == [("a", 0, "entry"), ("c", 1, "callee"), ("b", 2, "callee")]


def test_a_callee_ahead_of_its_calling_cycle_in_file_order_is_read_after_the_cycle() -> None:
    z, p, q = Node("src/a.py", 1, "z"), Node("src/b.py", 1, "p"), Node("src/c.py", 1, "q")
    steps = reading_order([z, p, q], [(p, q), (q, p), (p, z)], [])
    assert _order(steps) == [("p", 0, "entry"), ("z", 1, "callee"), ("q", 1, "callee")]
    # a cycle another cycle calls is read from the calling one, wherever it is in file order
    r, t = Node("src/d.py", 1, "r"), Node("src/e.py", 1, "t")
    steps = reading_order([p, q, r, t], [(p, q), (q, p), (r, t), (t, r), (r, q)], [])
    assert _order(steps) == [
        ("r", 0, "entry"),
        ("q", 1, "callee"),
        ("p", 2, "callee"),
        ("t", 1, "callee"),
    ]


def test_self_calls_and_calls_outside_the_nodes_are_ignored() -> None:
    steps = reading_order([A, B], [(A, A), (A, D), (D, B)], [])
    assert _order(steps) == [("a", 0, "entry"), ("b", 0, "entry")]
    assert all(s.called_by == () for s in steps)


def test_nodes_without_edges_are_entries_and_tests_sort_last() -> None:
    steps = reading_order([B, A], [], ["tests/z.py", "tests/a.py", "tests/z.py"])
    assert _order(steps) == [
        ("a", 0, "entry"),
        ("b", 0, "entry"),
        ("tests/a.py", 0, "test"),
        ("tests/z.py", 0, "test"),
    ]


def test_called_by_names_at_most_three_callers_in_file_order() -> None:
    callers = [Node(f"src/caller_{i}.py", 1, f"c{i}") for i in range(5)]
    steps = reading_order([*callers, D], [(c, D) for c in reversed(callers)], [])
    by_name = {s.qualified_name: s for s in steps}
    assert by_name["d"].called_by == ("c0", "c1", "c2")
    assert (by_name["d"].depth, by_name["d"].role) == (1, "callee")


def test_a_shuffled_input_gives_the_same_steps() -> None:
    nodes = [Node(f"src/{p}.py", line, f"{p}{line}") for p in "abcde" for line in (1, 9)]
    edges = [(nodes[i], nodes[(i * 3 + 1) % len(nodes)]) for i in range(len(nodes))]
    edges += [(nodes[2], nodes[7]), (nodes[7], nodes[2])]
    tests = ["tests/test_b.py", "tests/test_a.py"]
    expected = reading_order(nodes, edges, tests)
    rng = random.Random(7)
    for _ in range(20):
        shuffled_nodes, shuffled_edges = nodes[:], edges[:]
        rng.shuffle(shuffled_nodes)
        rng.shuffle(shuffled_edges)
        assert reading_order(shuffled_nodes, shuffled_edges, tests[::-1]) == expected
    # every node is read once
    assert sorted(s.qualified_name for s in expected if s.kind == "symbol") == sorted(
        n.qualified_name for n in nodes
    )
