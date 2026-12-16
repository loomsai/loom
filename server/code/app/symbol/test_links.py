"""The tests the index links to a set of touched definitions, and what a coverage run
measured of each: the reverse walk through the call graph, the test files that call the
other definitions of the edited files, and the imported execution evidence. Every
consumer reads them here, so `code.test_gate`, `code.impact`, `code.edit_context` and
`code.coverage_claim` name the same tests for a definition and say the same of it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from server.code.app.coverage_freshness import measured_definitions, partition_coverage_rows
from server.code.app.symbol.diff import DEFINITION_KINDS
from server.code.app.symbol.edges import _GRAPH_EDGE_KINDS
from server.code.app.symbol.resolve import lent_definitions, owning, walk_ids
from server.code.domain.index import coverage_runs as cr
from server.code.domain.index import test_conventions as tcv
from server.code.domain.index.test_gate import (
    Gate,
    GateInputs,
    build_gate,
    is_test_path,
)
from server.code.store.index import CodeRepo
from server.code.store.index import prefer_scip_edges as _prefer_scip_edges
from server.settings import settings

# A Python class call ends at the class symbol: a test that builds the object runs these.
_CONSTRUCTORS = ("__init__", "__new__")
# The depth of the walk behind every consumer's links: code.test_gate's default.
LINK_DEPTH = 2
# The edges that say the node at their source runs the definition at their target.
_CALL_EDGE_KINDS = ("calls", "fixture_use")
# The edges that say their source uses the definition at their target itself: a call, a
# fixture, a read or a write of it. An override or a subclass is no use of it.
_USE_EDGE_KINDS = ("calls", "fixture_use", "reads", "writes")
# What a chain of calls ends at or passes, the surest first: the touched definition
# itself, a fixture on the way, the class of a touched constructor, the function a
# touched nested function is defined in (a call of it need not run the nested one).
CHAIN_ENDS = ("", "fixture", "constructor", "enclosing")
# Edges read per hop of the walk.
READ_LIMIT = 300
# Test-map rows `code.test_gate` reads for a change's source paths, and `definition_gate`
# for a definition's.
# not a setting: `definition_gate`'s answer is the gate's for those definitions
TEST_MAP_ROWS = 200


@dataclass
class Links:
    # reverse-edge reach: {symbol_id: {qualified_name, path, hop, tier, confidence, roots,
    # [via], [call_hop, call_via], [direct], [callees]}}, where roots is the touched symbol
    # ids the node reaches and via is `constructor`, `enclosing` or `fixture`. A node that a
    # chain of calls alone links to a touched definition carries the length of the shortest
    # one (`call_hop`) and what it ends at (`call_via`, one of `CHAIN_ENDS`). A node with an
    # edge of `_USE_EDGE_KINDS` to a touched definition, or to the class of a touched
    # constructor, says `direct`: it uses the change itself. A call of the function a
    # touched nested function is defined in is not one: it need not run the nested one.
    # `callees` lists the other reached nodes a node calls or takes as a fixture, so a
    # reader can tell a test helper from a test (`test_gate.use_nodes`).
    impacted: dict[str, dict[str, Any]] = field(default_factory=dict)
    # True when a hop's read hit its row limit, or the coverage rows read were cut
    capped: bool = False
    # {path, callees}: test files calling other definitions of the edited files
    neighbors: list[dict[str, Any]] = field(default_factory=list)
    # touched symbol_id -> {executed, commit, body}, for the definitions a verified run
    # measured
    measured: dict[str, dict[str, Any]] = field(default_factory=dict)
    # {test_path, roots, confidence}: test files a verified run measured executing touched
    # definitions, with the highest specificity among the map rows that say so
    coverage: list[dict[str, Any]] = field(default_factory=list)
    # test file -> the edited Python module it is named after
    named: dict[str, str] = field(default_factory=dict)


def _seed_roots(
    touched: list[dict[str, Any]], symbol_rows: list[dict[str, Any]]
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """(seed id -> the touched symbol ids it stands for, seed id -> how it stands for a
    definition it is not). A touched definition is seeded by every id a walk from it
    seeds (`walk_ids`). Two kinds of definition have no callers of their own in a call
    graph, so another definition's callers are theirs: the class of a touched `__init__`
    or `__new__` (`constructor`), and every function a touched nested function is defined
    in (`enclosing`)."""
    roots: dict[str, set[str]] = {}
    for r in touched:
        for sid in walk_ids(r):
            roots.setdefault(str(sid), set()).add(str(r["symbol_id"]))
    own = set(roots)
    by_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in symbol_rows:
        by_name.setdefault((str(row["path"]), str(row["qualified_name"])), []).append(row)
    stands: dict[str, str] = {}

    def holder(r: dict[str, Any], owner: str) -> dict[str, Any] | None:
        """The row named `owner` that `r` is defined in: of rows that share the name (the
        arms of a conditional definition) the one whose span holds it, else the first."""
        named = by_name.get((str(r["path"]), owner), [])
        line = int(r["start_line"] or 0)
        inside = [n for n in named if int(n["start_line"] or 0) <= line <= int(n["end_line"] or 0)]
        found = inside or named
        return found[0] if found else None

    def alias(row: dict[str, Any], root: str, how: str) -> None:
        for sid in walk_ids(row):
            roots.setdefault(str(sid), set()).add(root)
            if str(sid) not in own:
                stands.setdefault(str(sid), how)

    for r in touched:
        owner, _, name = str(r["qualified_name"]).rpartition("::")
        parent = holder(r, owner)
        if parent is not None and str(parent.get("kind")) == "class":
            if name in _CONSTRUCTORS:
                alias(parent, str(r["symbol_id"]), "constructor")
            continue
        while parent is not None and str(parent.get("kind")) != "class":
            alias(parent, str(r["symbol_id"]), "enclosing")
            owner = owner.rpartition("::")[0]
            parent = holder(r, owner)
    return roots, stands


def _chain_step(
    chains: dict[str, tuple[int, bool, int]],
    node: dict[str, Any],
    sid: str,
    to: str,
    kind: str,
    hop: int,
) -> None:
    """Carry a chain of calls one edge back, over the edge of `kind` from the node `sid`
    to `to`, read at `hop` (0 for the seeds' callers). `chains` holds, for a seed and for
    every node a chain links to one, (the chain's length, whether the node is a class
    that stands for a constructor and is not itself called, the index in `CHAIN_ENDS` of
    what the chain ends at). A `calls` or `fixture_use` edge extends a chain. An
    `inherits` edge into a class that stands for a constructor makes the subclass stand
    for it too: building the subclass runs the inherited constructor. An `overrides` edge
    carries none: a caller of the override does not run what it overrides. A chain is
    followed through a node only when it reached the node at the hop the walk first did,
    whose callers are the ones read. The node keeps the shortest chain, a call before a
    class that only stands, then the surest end."""
    length, stands, end = chains.get(to, (-1, False, 0))
    if length != hop:
        return
    if kind in _CALL_EDGE_KINDS:
        found = (hop + 1, False, max(end, int(kind == "fixture_use")))
    elif kind == "inherits" and stands:
        found = (hop + 1, True, end)
    else:
        return
    if sid not in chains or found < chains[sid]:
        chains[sid] = found
        if not found[1]:
            node["call_hop"], node["call_via"] = found[0], CHAIN_ENDS[found[2]]


async def _walk(
    repo: CodeRepo,
    org: str,
    ns: str,
    roots: dict[str, set[str]],
    stands: dict[str, str],
    *,
    depth: int,
    read_limit: int,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Reverse edges from the seeds, depth <= 3. Every reached node remembers which touched
    symbols it reaches (`roots`), so a test is credited to the definitions it links to,
    and the chain of calls that links it to one when there is one (`_chain_step`).
    Returns (impacted, capped): capped when a hop's read hit `read_limit`."""
    roots_of = {sid: set(ids) for sid, ids in roots.items()}
    chains = {
        sid: (0, stands.get(sid) == "constructor", CHAIN_ENDS.index(stands.get(sid, "")))
        for sid in roots
    }
    impacted: dict[str, dict[str, Any]] = {}
    frontier = list(roots)
    capped = False
    for hop in range(max(1, min(depth, 3))):
        if not frontier:
            break
        rows = await repo.edges_for_symbols(
            org,
            ns,
            frontier,
            direction="callers",
            edge_kinds=_GRAPH_EDGE_KINDS,
            limit=read_limit,
        )
        capped = capped or len(rows) >= read_limit
        nxt: list[str] = []
        for r in _prefer_scip_edges(rows):
            sid, to = str(r["from_symbol_id"]), str(r["to_symbol_id"])
            if sid in roots and sid not in impacted:
                continue  # a seed calling a seed
            kind = str(r.get("edge_kind") or "")
            if sid not in impacted:
                impacted[sid] = {
                    "qualified_name": str(r["from_qualified_name"]),
                    "path": str(r["path"]),
                    "hop": hop + 1,
                    "tier": str(r["tier"]),
                    "confidence": float(r["confidence"]),
                    "roots": [],
                }
                if kind == "fixture_use":
                    impacted[sid]["via"] = "fixture"
                elif to in stands:
                    impacted[sid]["via"] = stands[to]
                nxt.append(sid)
            if hop == 0 and kind in _USE_EDGE_KINDS and stands.get(to) != "enclosing":
                impacted[sid]["direct"] = True
                if impacted[sid].get("via") == "enclosing":
                    del impacted[sid]["via"]  # it uses a touched definition itself too
            if kind in _CALL_EDGE_KINDS and to in impacted and to != sid:
                callees = impacted[sid].setdefault("callees", [])
                if to not in callees:
                    callees.append(to)
            _chain_step(chains, impacted[sid], sid, to, kind, hop)
            merged = roots_of.setdefault(sid, set())
            merged |= roots_of.get(to) or set()
            impacted[sid]["roots"] = sorted(merged)
        frontier = nxt
    return impacted, capped


async def _coverage(
    repo: CodeRepo, org: str, ns: str, touched: list[dict[str, Any]]
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], bool]:
    """(what a verified coverage run measured of each touched definition, the test files it
    measured executing them, whether the rows read were cut). The definitions' identity
    and the lines the run is read against are settled by `measured_definitions`; a test
    row also needs its own file at the run's commit."""
    measured = await measured_definitions(repo, org, ns, touched)
    executed: dict[str, list[tuple[str, list[cr.Range]]]] = {}  # path -> (symbol_id, body)
    for r in touched:
        run = measured.get(str(r["symbol_id"]))
        if run and run["executed"]:
            executed.setdefault(str(r["path"]), []).append((str(r["symbol_id"]), run["body"]))
    if not executed:
        return measured, [], False
    rows, capped = await repo.coverage_rows_for(org, ns, list(executed))
    current, _ = await partition_coverage_rows(repo, org, ns, rows)
    tests: dict[str, dict[str, Any]] = {}
    for row in current:
        ranges = cr.evidence_ranges(str(row.get("evidence") or ""))
        for sid, body in executed.get(str(row.get("src_path") or ""), ()):
            if any(cr.intersects(ranges, start, end) for start, end in body):
                test = tests.setdefault(
                    str(row.get("test_path") or ""), {"roots": set(), "confidence": 0.0}
                )
                test["roots"].add(sid)
                test["confidence"] = max(test["confidence"], float(row.get("confidence") or 0.0))
    found = [
        {"test_path": tp, "roots": sorted(t["roots"]), "confidence": t["confidence"]}
        for tp, t in tests.items()
        if tp
    ]
    return measured, found, capped


def _other_definitions(
    symbol_rows: list[dict[str, Any]], roots: dict[str, set[str]]
) -> dict[str, str]:
    """Edge target id -> the definition it is an id of, for the definitions of the edited
    files the walk does not seed: every id a walk from a row seeds (`walk_ids`). Ordered by
    path and line: the neighbour read takes the first ids."""
    out: dict[str, str] = {}
    for r in sorted(symbol_rows, key=lambda r: (str(r["path"]), int(r["start_line"] or 0))):
        for sid in walk_ids(r):
            if str(sid) not in roots:
                out.setdefault(str(sid), str(r["symbol_id"]))
    return out


async def link_tests(
    repo: CodeRepo,
    org: str,
    ns: str,
    touched: list[dict[str, Any]],
    symbol_rows: list[dict[str, Any]],
    *,
    depth: int,
    read_limit: int,
    neighbors: int,
    walk_only: bool = False,
    others: list[dict[str, Any]] | None = None,
) -> Links:
    """The test links of `touched` (rows of `symbol_rows`, the definitions of the edited
    source files): the walk, at most `neighbors` file neighbours, the measured status and
    the test file named after each edited module, read together. A change that touches no
    definition (module-level lines) still has file neighbours and named tests. With
    `walk_only` the walk is the one read: `impacted` and `capped` are all the links hold.
    The neighbours are the tests calling the ids of `others` (the files' rows, compiler
    rows that own no line included; `symbol_rows` by default) the walk does not seed."""
    if not symbol_rows:
        return Links()
    roots, stands = _seed_roots(touched, symbol_rows)
    walk = _walk(repo, org, ns, roots, stands, depth=depth, read_limit=read_limit)
    if walk_only:
        impacted, capped = await walk
        return Links(impacted=impacted, capped=capped)
    (impacted, capped), near, (measured, coverage, cut), named = await asyncio.gather(
        walk,
        repo.test_files_calling(
            org, ns, _other_definitions(others or symbol_rows, roots), limit=neighbors
        ),
        _coverage(repo, org, ns, touched),
        named_tests(repo, org, ns, _source_paths(symbol_rows)),
    )
    return Links(
        impacted=impacted,
        capped=capped or cut,
        neighbors=[{"path": str(r["path"]), "callees": int(r["callees"])} for r in near],
        measured=measured,
        coverage=coverage,
        named=named,
    )


def _source_paths(rows: list[dict[str, Any]]) -> list[str]:
    """The paths of `rows` that are not test files, once each, in order."""
    paths = (str(r.get("path") or "") for r in rows)
    return list(dict.fromkeys(p for p in paths if p and not is_test_path(p)))


def touched_of(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The touched definition rows as the gate's rules read them, by path and line."""
    return sorted(
        (
            {
                "symbol_id": str(r["symbol_id"]),
                "qualified_name": str(r["qualified_name"]),
                "path": str(r["path"]),
                "start_line": int(r["start_line"] or 0),
                "tier": str(r["tier"]),
            }
            for r in rows
        ),
        key=lambda r: (r["path"], r["start_line"]),
    )


def gate_of(
    links: Links,
    changed_paths: list[str],
    touched: list[dict[str, Any]],
    test_map: list[dict[str, Any]],
    *,
    limit: int,
) -> Gate:
    """The test rows and the status of `touched` (`touched_of` rows) under the gate's
    rules, from the links read for them and the test-map rows of the change."""
    return build_gate(
        GateInputs(
            changed_paths=changed_paths,
            touched=touched,
            impacted=links.impacted,
            test_map=test_map,
            neighbors=links.neighbors,
            named=links.named,
            measured=links.measured,
            coverage=links.coverage,
            run_overrides_json=str(settings.code_test_gate_run_templates),
            limit=limit,
        )
    )


async def definition_links(
    repo: CodeRepo,
    org: str,
    ns: str,
    rows: list[dict[str, Any]],
    *,
    depth: int,
    walk_only: bool = False,
) -> tuple[list[dict[str, Any]], list[str], Links]:
    """(the definitions of `rows` as the gate touches them, their source paths, their test
    links): the links a diff that edits exactly these definitions has. `rows` are resolved
    symbol rows; one in a test file has no test links. A row is matched to its file's
    definition (`definitions_at_head`, the rows a location resolves to) by the first of
    its ids that names one, and the walk seeds every id of it (`walk_ids`). A kind the
    gate reads no row of (a variable, a type alias) is touched as resolved. `walk_only` as
    in `link_tests`, for a caller that reads the call chains alone."""
    paths = _source_paths(rows)
    sources = [r for r in rows if str(r.get("path") or "") in paths]
    if not paths:
        return [], [], Links()
    every = await lent_definitions(repo, org, ns, paths, kinds=DEFINITION_KINDS)
    symbol_rows = owning(every)
    by_id = {str(sid): d for d in symbol_rows for sid in d.get("tier_ids") or [d["symbol_id"]]}
    touched: dict[tuple[str, str], dict[str, Any]] = {}
    unmatched: list[dict[str, Any]] = []
    for r in sources:
        ids = [str(sid) for sid in r.get("tier_ids") or [r["symbol_id"]]]
        row = next((by_id[sid] for sid in ids if sid in by_id), None)
        if row is None:
            unmatched.append(r)
        else:
            touched.setdefault((str(row["path"]), str(row["symbol_id"])), row)
    # an overload's compiler row a name matched is seeded by the overloads that carry it
    lent = {sid for row in touched.values() for sid in row.get("overload_ids") or ()}
    for r in unmatched:
        if str(r["symbol_id"]) not in lent:
            touched.setdefault((str(r["path"]), str(r["symbol_id"])), r)
    found = list(touched.values())
    links = await link_tests(
        repo,
        org,
        ns,
        found,
        symbol_rows or found,
        depth=depth,
        read_limit=READ_LIMIT,
        neighbors=settings.code_test_neighbor_rows,
        walk_only=walk_only,
        others=every,
    )
    return found, paths, links


async def definition_gate(
    repo: CodeRepo, org: str, ns: str, rows: list[dict[str, Any]], *, depth: int, limit: int
) -> Gate:
    """`code.test_gate`'s answer for a diff that edits exactly the definitions `rows`; an
    empty one when every row is in a test file."""
    paths = _source_paths(rows)
    if not paths:
        return Gate()
    (found, _, links), test_map = await asyncio.gather(
        definition_links(repo, org, ns, rows, depth=depth),
        repo.test_map_for(org, ns, paths, limit=TEST_MAP_ROWS),
    )
    return gate_of(links, paths, touched_of(found), test_map, limit=limit)


async def mirror_tests(
    repo: CodeRepo,
    org: str,
    ns: str,
    src_paths: list[str],
    *,
    limit: int | None = tcv.MIRROR_ROWS,
) -> dict[str, list[str]]:
    """Python module path -> the live test modules named after it, the best first and at
    most `limit` (`mirror_test_paths`); a module with none is absent. One read of the
    file table for every path."""
    stems = {p: tcv.mirror_stem(p) for p in dict.fromkeys(src_paths)}
    wanted = sorted({s for s in stems.values() if s})
    if not wanted:
        return {}
    named = await repo.test_paths_named(org, ns, wanted)
    found = {p: tcv.mirror_test_paths(p, named, limit=limit) for p, s in stems.items() if s}
    return {p: tests for p, tests in found.items() if tests}


async def named_tests(repo: CodeRepo, org: str, ns: str, src_paths: list[str]) -> dict[str, str]:
    """Test file -> the Python module among `src_paths` it is named after
    (`named_test_path`), for the modules with one; the first module keeps a file two are
    named for. One read of the file table for every path, none without a Python module."""
    stems = sorted({s for p in src_paths if (s := tcv.mirror_stem(p))})
    if not stems:
        return {}
    candidates = await repo.test_paths_named(org, ns, stems)
    found: dict[str, str] = {}
    for p in src_paths:
        found.setdefault(tcv.named_test_path(p, candidates), p)
    found.pop("", None)
    return found
