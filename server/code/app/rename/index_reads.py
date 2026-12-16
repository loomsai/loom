"""What a rename plan reads from the index: the other definitions of the old and new
names, the edges into the old name's definitions by line, a member target's class
family, each file's resolved includes and the files that import it, and which files the
index holds as of their blobs. Every read is an existing `CodeRepo` statement, scoped to
the caller's (org, namespace)."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from server.code.domain.extract.treesitter import file_symbol_id
from server.code.domain.rename.index_facts import Def, EdgeHit, Family
from server.code.domain.rename.limits import (
    FAMILY_DEPTH,
    MAX_EDGE_ROWS,
    MAX_FAMILY,
    MAX_SAME_NAME_DEFS,
)
from server.code.store.index import CodeRepo
from server.code.store.index.edges import EDGE_READ_IDS_MAX

# The edges whose sites read a definition by name.
_USE_EDGES = ["calls", "uses_type", "reads", "writes", "fixture_use"]
_INCLUDES_PER_READ = 50_000  # include rows of one batch of files
# A file's own import resolves at 1.0; the ingest's forward through a TypeScript barrel it
# imports (`lang_typescript_imports.BARREL_CONFIDENCE`) names no specifier the file writes.
_DIRECT_INCLUDE = 1.0
_OVERRIDES = 200  # override edges each way


def def_of(row: Mapping[str, Any]) -> Def:
    """One definition row (after `_prefer_scip`), with the ids of its other tiers' rows."""
    qualified = str(row["qualified_name"])
    ids = [str(row["symbol_id"]), *(str(i) for i in row.get("tier_ids") or ())]
    return Def(
        qualified_name=qualified,
        name=qualified.rpartition("::")[2],
        kind=str(row.get("kind") or ""),
        path=str(row.get("path") or ""),
        start_line=int(row.get("start_line") or 0),
        end_line=int(row.get("end_line") or 0),
        ids=tuple(dict.fromkeys(ids)),
    )


async def defs_named(repo: CodeRepo, org: str, ns: str, name: str) -> tuple[tuple[Def, ...], bool]:
    """(every definition whose own name is `name`, whether there are more than
    MAX_SAME_NAME_DEFS)."""
    rows = await repo.symbols_by_name(org, ns, name, limit=MAX_SAME_NAME_DEFS + 1)
    defs = tuple(d for d in map(def_of, rows) if d.name == name)
    return defs[:MAX_SAME_NAME_DEFS], len(rows) > MAX_SAME_NAME_DEFS


async def qualified_rows(repo: CodeRepo, org: str, ns: str, qualified: str) -> list[dict[str, Any]]:
    """The rows of the definition whose qualified name is `qualified`."""
    rows = await repo.symbols_by_name(org, ns, qualified)
    return [r for r in rows if str(r["qualified_name"]) == qualified]


async def _edge_rows(
    repo: CodeRepo,
    org: str,
    ns: str,
    ids: Iterable[str],
    *,
    direction: str,
    kinds: list[str],
    limit: int,
) -> list[dict[str, Any]]:
    wanted = list(dict.fromkeys(ids))[:EDGE_READ_IDS_MAX]
    if not wanted:
        return []
    return await repo.edges_for_symbols(
        org, ns, wanted, direction=direction, edge_kinds=kinds, limit=limit
    )


async def use_edges(
    repo: CodeRepo,
    org: str,
    ns: str,
    target: Sequence[Def],
    same_name: Sequence[Def],
    *,
    too_common: bool,
) -> tuple[dict[tuple[str, int], tuple[EdgeHit, ...]], tuple[str, ...]]:
    """((path, line) -> the edges into a definition of the old name there, the plan causes
    of the read). One read takes the target's ids, then every other definition's; when the
    census was cut at MAX_SAME_NAME_DEFS or holds more ids than the read takes, only the
    target's own edges are read and the plan gets `name_too_common`."""
    own = [i for d in target for i in d.ids]
    ids = list(dict.fromkeys([*own, *(i for d in same_name for i in d.ids)]))
    too_common = too_common or len(ids) > EDGE_READ_IDS_MAX
    rows = await _edge_rows(
        repo,
        org,
        ns,
        own if too_common else ids,
        direction="callers",
        kinds=_USE_EDGES,
        limit=MAX_EDGE_ROWS,
    )
    at: dict[tuple[str, int], list[EdgeHit]] = {}
    for r in rows:
        hit = EdgeHit(
            to_id=str(r["to_symbol_id"]),
            from_id=str(r["from_symbol_id"]),
            kind=str(r["edge_kind"]),
            tier=str(r["tier"]),
            confidence=float(r["confidence"]),
        )
        at.setdefault((str(r["path"]), int(r["line"])), []).append(hit)
    causes = ("name_too_common",) * too_common + ("edges_capped",) * (len(rows) >= MAX_EDGE_ROWS)
    return {k: tuple(v) for k, v in at.items()}, causes


async def _defs_by_ids(repo: CodeRepo, org: str, ns: str, ids: Collection[str]) -> tuple[Def, ...]:
    rows = await repo.symbols_by_ids(org, ns, list(ids)) if ids else []
    return tuple(map(def_of, rows))


async def family(
    repo: CodeRepo, org: str, ns: str, owner: Def, target: Sequence[Def], same_name: Sequence[Def]
) -> Family:
    """A member target's class family: the owner's subclasses FAMILY_DEPTH deep and its
    bases by inherits edges, and the members of the old name they define or that override
    edges join. `external_bases` is left to the plan, which reads the bases as written.
    The family is complete when no level's read reached MAX_FAMILY and a read one level
    past the deepest finds no class beyond it."""
    seen = set(owner.ids)
    level = list(owner.ids)
    subclasses: list[Def] = []
    complete = True
    for depth in range(FAMILY_DEPTH + 1):
        rows = await _edge_rows(
            repo, org, ns, level, direction="callers", kinds=["inherits"], limit=MAX_FAMILY
        )
        level = [i for i in dict.fromkeys(str(r["from_symbol_id"]) for r in rows) if i not in seen]
        beyond = depth == FAMILY_DEPTH
        complete = complete and len(rows) < MAX_FAMILY and not (beyond and level)
        if not level or beyond:
            break
        seen.update(level)
        subclasses += await _defs_by_ids(repo, org, ns, level)
    target_ids = [i for d in target for i in d.ids]
    up, into, out_of = await asyncio.gather(
        _edge_rows(
            repo, org, ns, owner.ids, direction="callees", kinds=["inherits"], limit=MAX_FAMILY
        ),
        _edge_rows(
            repo, org, ns, target_ids, direction="callers", kinds=["overrides"], limit=_OVERRIDES
        ),
        _edge_rows(
            repo, org, ns, target_ids, direction="callees", kinds=["overrides"], limit=_OVERRIDES
        ),
    )
    bases = await _defs_by_ids(repo, org, ns, {str(r["to_symbol_id"]) for r in up})
    by_id = {i: d for d in same_name for i in d.ids}
    below = {d.qualified_name for d in subclasses}
    above = {d.qualified_name for d in bases}
    return Family(
        owner=owner,
        subclasses=tuple(subclasses),
        bases=bases,
        external_bases=(),
        overriders=_members(same_name, below, by_id, (str(r["from_symbol_id"]) for r in into)),
        overridden=_members(same_name, above, by_id, (str(r["to_symbol_id"]) for r in out_of)),
        complete=complete,
    )


def _members(
    same_name: Sequence[Def],
    classes: Collection[str],
    by_id: Mapping[str, Def],
    edge_ids: Iterable[str],
) -> tuple[Def, ...]:
    """The definitions of the old name in `classes`, and those an override edge names."""
    found = [d for d in same_name if d.parent in classes]
    found += [by_id[i] for i in edge_ids if i in by_id]
    return tuple(dict.fromkeys(found))


async def _include_reads(
    repo: CodeRepo,
    org: str,
    ns: str,
    paths: Collection[str],
    *,
    direction: str,
    min_confidence: float = 0.0,
) -> list[list[dict[str, Any]]]:
    """The include edges out of `paths` ("callees") or into them ("callers"), one read of
    at most _INCLUDES_PER_READ rows per batch of files; an edge's path is its importer's."""
    ids = [file_symbol_id(p) for p in dict.fromkeys(paths)]
    return await asyncio.gather(
        *(
            repo.edges_for_symbols(
                org,
                ns,
                list(batch),
                direction=direction,
                edge_kinds=["includes"],
                limit=_INCLUDES_PER_READ,
                min_confidence=min_confidence,
            )
            for batch in itertools.batched(ids, EDGE_READ_IDS_MAX)
        )
    )


async def includes(
    repo: CodeRepo, org: str, ns: str, paths: Collection[str]
) -> dict[str, frozenset[str]]:
    """path -> the files its imports resolve to, by the index's direct include edges: a
    barrel's forwards are left out, so no specifier resolves to one (`modules`)."""
    out: dict[str, set[str]] = {}
    reads = await _include_reads(
        repo, org, ns, paths, direction="callees", min_confidence=_DIRECT_INCLUDE
    )
    for rows in reads:
        for r in rows:
            out.setdefault(str(r["path"]), set()).add(str(r["to_qualified_name"]))
    return {path: frozenset(found) for path, found in out.items()}


async def importers(
    repo: CodeRepo, org: str, ns: str, paths: Collection[str]
) -> tuple[frozenset[str], bool]:
    """(the files an import of which resolves to one of `paths`, by the index's include
    edges; whether a read stopped at _INCLUDES_PER_READ rows, which may leave some out)."""
    reads = await _include_reads(repo, org, ns, paths, direction="callers")
    found = frozenset(str(r["path"]) for rows in reads for r in rows)
    return found, any(len(rows) >= _INCLUDES_PER_READ for rows in reads)
