"""facts.traverse closure: what one transitive relation reaches from a seed.

The pure half of a bounded breadth-first walk over one relation in one direction. The
handler fetches each frontier's edges from ClickHouse (one hop statement per frontier
chunk); this module decides which reached names are new, stops at the hop or node cap,
keeps out the names a person hides, and rebuilds the chain of edges behind each node. It
is built on `graph_path`: `Side` holds each name's parent, `absorb` applies the
first-parent rule, `join` merges identity clusters and `chain_to_root` rebuilds a chain.
Any walk over one relation can reuse it (entity-type subsumption over `parent_type`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.memory.domain.graph_path import PathEdge, Side, absorb, chain_to_root, join


@dataclass
class ClosureNode:
    """One node the closure lists: a cluster of the namespace's identity."""

    entity: str  # the cluster's display name
    hop: int
    reached: str  # the stored name the walk reached it by; its chain ends there
    provenance: str  # the provenance tier of the edge that reached it
    spellings: list[str]  # the stored names reached for it, `reached` first


def _strongest_first(row: Mapping[str, Any]) -> tuple[int, str, str]:
    return (-int(row.get("pair_co_occur") or 0), str(row.get("src") or ""), str(row["dst"]))


@dataclass
class ClosureWalk:
    """A bounded one-direction breadth-first closure. Each hop: the handler asks `see`
    about the `fresh` names the rows of every frontier chunk reach, and `take` records the
    hop with what it answered; `done` says when to stop.

    Each name is reached once, at its first hop, through its strongest edge, so each
    node's chain is a shortest one and the same on every run. A name reached before, or
    hidden, is never reached or expanded again, so a cycle ends the chain it closes. The
    node cap counts nodes: the names of one cluster take one place, a hidden name none."""

    side: Side  # roots: the seed's names
    max_hops: int
    max_nodes: int
    truncated: bool = False
    # Reached and hidden: never listed, expanded or reached again.
    hidden: set[str] = field(default_factory=set)
    # By display name, in the order the walk listed them.
    nodes: dict[str, ClosureNode] = field(default_factory=dict)
    # Each reached or joined stored name -> the display name of its node.
    _entity_of: dict[str, str] = field(default_factory=dict)

    @property
    def hop(self) -> int:
        return self.side.depth

    def frontier(self) -> list[str]:
        return list(self.side.frontier)

    def visited(self) -> list[str]:
        """What the hop statement leaves out: every name reached, the seed's and the
        hidden ones included, in a stable order."""
        return [*self.side.roots, *self.side.parents, *sorted(self.hidden)]

    def done(self) -> bool:
        return self.truncated or self.hop >= self.max_hops or not self.side.frontier

    def room(self) -> int:
        """Nodes the answer may still list."""
        return self.max_nodes - len(self.nodes)

    def cap(self, bound: int) -> int:
        """The rows a hop statement returns: one past `room`, plus the visited names it
        could not bind (only `bound` of them fit one parameter), which it may return and
        `fresh` drops. A statement that returns fewer returned every new name of its
        chunk; one that returns `cap` holds more than `room` new names, which may still
        make `room` nodes or fewer (`overflows`) and so may cut a node the hop keeps."""
        return self.room() + 1 + len(self.visited()) - bound

    def fresh(self, rows: Iterable[Mapping[str, Any]]) -> list[str]:
        """The names `rows` reach that the walk has not, strongest first: what the handler
        asks `see` about."""
        return list(self._first(rows))

    def overflows(
        self, rows: Iterable[Mapping[str, Any]], clusters: Mapping[str, Sequence[str]]
    ) -> bool:
        """Whether the new names `rows` reach make more new nodes than `room`, by what
        `see` answered for them in `clusters` (each visible name with its cluster's names,
        the display name first; a name it leaves out is hidden and takes no place)."""
        found = (clusters.get(name) for name in self._first(rows))
        entities = {names[0] for names in found if names is not None}
        return len(entities - self.nodes.keys()) > self.room()

    def take(
        self, rows: Iterable[Mapping[str, Any]], clusters: Mapping[str, Sequence[str]]
    ) -> None:
        """Record one hop: the rows of every frontier chunk, and `clusters`, what `see`
        answered for their `fresh` names; a name it leaves out is hidden. Each new name is
        kept once, through its strongest edge from the frontier, under its cluster's
        display name: two names of one cluster are one node, and a name of a node already
        listed takes no place. Past `room` new nodes the strongest are kept, the walk is
        `truncated`, and the other names are not recorded. The cluster's other names join
        the frontier through the same edge."""
        first = self._first(rows)
        self.hidden.update(n for n in first if n not in clusters)
        listed = set(self.nodes)
        kept: dict[str, Mapping[str, Any]] = {}
        for name, row in first.items():
            names = clusters.get(name)
            if names is None:  # hidden
                continue
            if names[0] not in listed:
                if len(listed) >= self.max_nodes:
                    self.truncated = True
                    continue
                listed.add(names[0])
            kept[name] = row
        for name in absorb(self.side, kept.values()):
            names = clusters[name]
            entity = names[0]
            node = self.nodes.get(entity)
            if node is None:
                provenance = str(kept[name].get("provenance") or "")
                self.nodes[entity] = ClosureNode(entity, self.hop, name, provenance, [name])
            else:
                node.spellings.append(name)
            for other in (name, *names):
                self._entity_of.setdefault(other, entity)
        join(
            self.side,
            {n: [c for c in clusters[n] if c not in self.hidden] for n in self.side.frontier},
        )

    def _first(self, rows: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
        """Each name `rows` reach that the walk has not, with its strongest edge from the
        frontier, strongest first."""
        seen = self.side.visited | self.hidden
        frontier = set(self.side.frontier)
        first: dict[str, Mapping[str, Any]] = {}
        for row in sorted(rows, key=_strongest_first):
            dst = str(row["dst"])
            if dst and dst not in seen and dst not in first and row.get("src") in frontier:
                first[dst] = row
        return first

    def chain(self, name: str) -> tuple[list[str], list[PathEdge]]:
        """The path to the stored name `name`, the seed's stored name first and each node
        after it by its display name, and the edges along it, each oriented from the end
        nearer the seed."""
        stored, edges = chain_to_root(self.side, name)
        return [stored[0], *(self._entity_of.get(n, n) for n in stored[1:])], edges
