"""The order a reviewer reads a pull request's touched definitions in: each entry point
(a definition no other touched definition calls), in file order, followed depth first by
the touched definitions it calls, then the PR's test files. Pure: the review brief reads
the definitions and the calls among them (`server/code/app/review_brief_reading.py`)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

# not a setting: the callers a step names, enough to say where it is reached from
CALLED_BY_MAX = 3


@dataclass(frozen=True, slots=True, order=True)
class Node:
    """A touched definition, ordered by file order: path, first line, then name."""

    path: str
    start_line: int
    qualified_name: str


@dataclass(frozen=True, slots=True)
class Step:
    """One step of the reading order. A test file's step has no name, line or caller."""

    kind: Literal["symbol", "test"]
    path: str
    qualified_name: str
    start_line: int
    # calls from the step's entry point; 0 for an entry point and a test file
    depth: int
    role: Literal["entry", "callee", "test"]
    # the touched definitions that call it, in file order, at most CALLED_BY_MAX
    called_by: tuple[str, ...]


def reading_order(
    nodes: Sequence[Node], edges: Iterable[tuple[Node, Node]], tests: Sequence[str]
) -> list[Step]:
    """The steps over `nodes`, given the `(caller, callee)` calls among them: the entry
    points in file order, each followed depth first by its callees in file order, a
    definition read once, where it is first reached. Then each cycle no node outside it
    calls, in file order, from its first node in file order, so a definition is never read
    ahead of the cycle that calls it; a call to itself, or to a definition outside
    `nodes`, is ignored. The test files follow, sorted. The input order does not matter."""
    order = sorted(set(nodes))
    callees: dict[Node, set[Node]] = {n: set() for n in order}
    callers: dict[Node, set[Node]] = {n: set() for n in order}
    for caller, callee in edges:
        if caller != callee and caller in callees and callee in callees:
            callees[caller].add(callee)
            callers[callee].add(caller)
    visited: set[Node] = set()
    steps: list[Step] = []

    def walk(root: Node) -> None:
        # pre-order, as the recursive walk: a node pushed twice is read where it is popped
        # first, and its callees are pushed last first, so the first is read first
        stack = [(root, 0)]
        while stack:
            node, depth = stack.pop()
            if node in visited:
                continue
            visited.add(node)
            by = tuple(c.qualified_name for c in sorted(callers[node])[:CALLED_BY_MAX])
            role: Literal["entry", "callee"] = "callee" if depth else "entry"
            steps.append(
                Step("symbol", node.path, node.qualified_name, node.start_line, depth, role, by)
            )
            stack.extend(
                (c, depth + 1) for c in sorted(callees[node], reverse=True) if c not in visited
            )

    for node in order:
        if not callers[node]:
            walk(node)
    # What is left is called only from cycles: walking from each cycle nothing outside it
    # calls reads it all, since every node left is reached from one.
    rest = [n for n in order if n not in visited]
    reach = {n: _reachable(n, callees) for n in rest}
    for node in rest:
        if node not in visited and _starts_a_cycle_nothing_else_calls(node, rest, reach):
            walk(node)
    return steps + [Step("test", p, "", 0, 0, "test", ()) for p in sorted(set(tests))]


def _starts_a_cycle_nothing_else_calls(
    node: Node, rest: list[Node], reach: dict[Node, set[Node]]
) -> bool:
    """Whether `node` is in a cycle no node of `rest` outside it calls: `node` reaches every
    node of `rest` that reaches it."""
    return all(m in reach[node] for m in rest if node in reach[m])


def _reachable(root: Node, callees: dict[Node, set[Node]]) -> set[Node]:
    """The nodes `root` reaches through one call or more."""
    seen: set[Node] = set()
    stack = [root]
    while stack:
        for callee in callees[stack.pop()]:
            if callee not in seen:
                seen.add(callee)
                stack.append(callee)
    return seen
