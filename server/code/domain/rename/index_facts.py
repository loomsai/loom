"""What the index knows that a rename plan cross-checks its parse against: the target's
rows, the other definitions of the old and new names, the edges into them by line, each
file's resolved includes and import roots, and a member target's class family. The app
reads them from the index, and Pass B reads them here. Pure."""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass

STRONG_CONFIDENCE = 0.9  # a tree-sitter edge at or above it binds a site on its own
CALL_EDGE_KINDS = frozenset({"calls", "reads", "writes"})


@dataclass(frozen=True, slots=True)
class Def:
    """One definition row, after the compiler tier's rows are preferred."""

    qualified_name: str
    name: str
    kind: str
    path: str
    start_line: int
    end_line: int
    ids: tuple[str, ...]  # its symbol_id and the ids of its other tiers' rows

    @property
    def parent(self) -> str:
        """The qualified name of what defines it: `m::C` of `m::C::f`."""
        return self.qualified_name.rpartition("::")[0]


@dataclass(frozen=True, slots=True)
class EdgeHit:
    to_id: str
    from_id: str
    kind: str
    tier: str
    confidence: float


@dataclass(frozen=True, slots=True)
class Family:
    owner: Def  # the class holding a member target
    subclasses: tuple[Def, ...]  # by inherits edges into the owner, FAMILY_DEPTH deep
    bases: tuple[Def, ...]  # by inherits edges out of the owner
    external_bases: tuple[str, ...]  # the owner's bases as written that no inherits edge reaches
    overriders: tuple[Def, ...]  # members named old in subclasses, and `overrides` into the target
    overridden: tuple[Def, ...]  # members named old in bases, and `overrides` out of the target
    # `subclasses` are all of them: no level read stopped at MAX_FAMILY, and no inherits
    # edge leads into the deepest level read
    complete: bool


@dataclass(frozen=True, slots=True)
class IndexFacts:
    target: tuple[Def, ...]  # every row of the target's qualified name
    same_name: tuple[Def, ...]  # every definition named old (at most MAX_SAME_NAME_DEFS)
    new_name_defs: tuple[Def, ...]  # every definition named new (at most MAX_SAME_NAME_DEFS)
    # (path, line) -> edges into same-name ids
    edges_at: Mapping[tuple[str, int], tuple[EdgeHit, ...]]
    includes: Mapping[str, frozenset[str]]  # path -> the paths its imports resolve to
    # path -> the roots its manifests and conftest files declare, where its absolute
    # imports may start (`py_layouts.Layout.roots_for`)
    roots: Mapping[str, tuple[str, ...]]
    # paths with a live code_files row: imports resolve against them as the ingest's
    # ladder does, for the package markers above a file and a package's submodules
    indexed: frozenset[str]
    scip_stale: frozenset[str]  # files whose compiler-tier rows predate their blob
    family: Family | None
    # plan causes the reads met: edges_capped, name_too_common, new_name_too_common
    causes: tuple[str, ...]

    def target_ids(self) -> frozenset[str]:
        return frozenset(i for d in self.target for i in d.ids)

    def other_ids(self) -> frozenset[str]:
        """The ids of every other definition named old."""
        return frozenset(i for d in self.same_name for i in d.ids) - self.target_ids()


def strong(edge: EdgeHit, path: str, scip_stale: Set[str]) -> bool:
    """A compiler-tier edge in a file whose compiler rows are current, or a tree-sitter
    edge of high confidence: evidence enough to bind a site on its own."""
    if edge.tier == "scip":
        return path not in scip_stale
    return edge.tier == "treesitter" and edge.confidence >= STRONG_CONFIDENCE
