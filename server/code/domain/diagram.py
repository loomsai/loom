"""What code.diagram draws before it is Mermaid text: each kind's graph from index rows
(a repository group's contract edges for `service`), the caps that fold what does not fit
into one "N more not shown" node, and the one-line summary of what was cut and how to
narrow. Pure: the handler reads the rows and renders the text with `server/code/domain/mermaid.py`.

Nodes and edges are kept in keep order, the order each kind's caps rank them in, so the
reply-size fit (`trim`) drops the weakest from the end.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from server.code.domain.contracts import MATCH_IDL, MATCH_PACKAGE, MATCH_ROUTE, ContractEdge
from server.code.domain.dir_scope import counted
from server.code.domain.index.epistemic import (
    CAUSE_CONTRACT_MATCH,
    CAUSE_DEPLOYMENT_UNKNOWN,
    CAUSE_NEW_SIDE_FAILED,
    CAUSE_NEW_SIDE_UNREAD,
    CAUSE_PLACEMENT_PENDING,
    CAUSE_TREESITTER,
    CAUSE_TRUNCATED,
    CAUSE_UNMAPPED,
    CAUSES,
)
from server.code.domain.mermaid import (
    LABEL_MAX,
    SUBGRAPHS_MAX,
    Direction,
    EdgeStyle,
    MEdge,
    MNode,
    MSubgraph,
    node_ids,
)
from server.code.domain.units import reply_chars

# Diagram-local causes; `epistemic.CAUSES` stays the graph envelope's closed set.
CAUSE_CALLS_ONLY = "calls_only"  # module: only bound call edges are drawn
CAUSE_MODULE_EDGES_SKIPPED = "module_edges_skipped"  # a scope over MODULE_EDGE_FILES_MAX files
CAUSE_MODULE_EDGES_CAPPED = "module_edges_capped"  # an edge read or the fold stopped at a cap
CAUSE_TOUCHED_CAPPED = "touched_symbols_capped"  # change: touched past CHANGE_TOUCHED_MAX
CAUSE_DRIFTED = "drifted_since_merge"  # change: a merged PR's file not placed on the head
# change: a source file past the diff's cap, the review brief's cause for the same cut
CAUSE_DIFF_CUT = "diff_cut"
DIAGRAM_CAUSES: tuple[str, ...] = (
    CAUSE_CALLS_ONLY,
    CAUSE_MODULE_EDGES_SKIPPED,
    CAUSE_MODULE_EDGES_CAPPED,
    CAUSE_TOUCHED_CAPPED,
    CAUSE_DRIFTED,
    CAUSE_DIFF_CUT,
)
# Every cause a code.diagram reply may carry, and every `tier` besides "": a change
# diagram's include code.impact's for the lines it did not place, and the service kind's
# the cross-repository leg's (`contract_match` is an envelope cause already).
REPLY_CAUSES: tuple[str, ...] = (
    *CAUSES,
    CAUSE_UNMAPPED,
    CAUSE_NEW_SIDE_UNREAD,
    CAUSE_NEW_SIDE_FAILED,
    CAUSE_PLACEMENT_PENDING,
    *DIAGRAM_CAUSES,
    CAUSE_DEPLOYMENT_UNKNOWN,
)
REPLY_TIERS: tuple[str, ...] = ("scip", "treesitter", "mixed", "contract")

MODULE_DEPTH = 2  # directory levels a module diagram draws by default
CALLS_DEPTH = 1  # hops a calls diagram walks by default
CALLS_DEPTH_TOP = 3  # the walk's own bound (code.callers' `depth`)
MAX_NODES_TOP = 200  # not a setting: `max_nodes`' input bound, which the summary names
MAX_EDGES_TOP = 400  # not a setting: `max_edges`' input bound, which the summary names
# The touched symbols a change diagram walks from and draws first, ranked as code.impact
# lists them; a later one is drawn where a walk reaches it.
# not a setting: the change shape's latency budget is priced at this many walk seeds
CHANGE_TOUCHED_MAX = 40
# Entries of a change diagram's `unplaced`, and the characters they take in the reply.
# not a setting: with both, the floor of the reply-size fit stays far under the cap
UNPLACED_MAX = 50
UNPLACED_MAX_CHARS = 6_000  # not a setting: as UNPLACED_MAX
# The tier of an open PR's post-image edges (`pr_overlay.OVERLAY_TIER`): their call lines
# are the PR head's, the new side of its diff.
POST_IMAGE_TIER = "overlay"
# not a setting: the module diagram's latency bound; a scope of more files draws no edges.
MODULE_EDGE_FILES_MAX = 20_000
# not a setting: rows of the module edge read (directory, callee), strongest first.
MODULE_PAIR_ROWS = 200_000
# not a setting: (directory, callee directory) pairs folded from them, strongest first.
MODULE_EDGE_ROWS = 20_000
# Directory rows of the tree read: a wider tree is read a level shallower, and at depth 1
# the read keeps the directories with the most files.
MODULE_TREE_ROWS = 5_000  # not a setting: one read's row bound, past any max_nodes
# The most directories outside the scope a module diagram draws (fewer under a small
# `max_nodes`: one in five nodes).
EXTERNALS_MAX = 12  # not a setting: what keeps the drawing legible, not a cost
# An edge whose best evidence is under this confidence is name-resolved only: drawn dotted.
SOLID_CONFIDENCE = 0.8
SUMMARY_MAX = 300  # not a setting: the summary is one line of at most this many characters
# A narrowing sentence longer than this names no path: the summary's head keeps the rest.
_ADVICE_MAX = SUMMARY_MAX // 2
SHORT_NAME_MAX = 40  # not a setting: a node's symbol name, before its path:line
_PATH_SHOWN = 60  # characters of a path a summary quotes
_MORE_KEY = "\0more"  # the `more` node's key: no path or symbol id holds a NUL


@dataclass
class DiagramGraph:
    """One diagram before its text. `nodes` (the `more` node aside) and `edges` are in
    keep order; `notes` are the summary's clauses of what was cut, and `advice` the
    sentence naming the levers still open, or `levers` the levers a closing sentence names,
    as many as fit."""

    nodes: list[MNode]
    edges: list[MEdge]
    subgraphs: list[MSubgraph] = field(default_factory=list)
    direction: Direction = "LR"
    title: str = ""  # the summary's head, before the counts
    noun: tuple[str, str] = ("node", "nodes")  # what the summary counts the nodes as
    edge_noun: tuple[str, str] = ("edge", "edges")  # and the edges
    # when set, the summary counts the touched nodes as `noun` and the others as this
    rest_noun: tuple[str, str] | None = None
    more_noun: str = ""  # what the `more` node says it stands for ("directories")
    edge_note: str = ""  # after the summary's edge count
    notes: list[str] = field(default_factory=list)
    advice: str = ""
    # the levers the summary's closing sentence names, the first that fit in SUMMARY_MAX
    levers: list[str] = field(default_factory=list)
    omitted_nodes: int = 0
    omitted_edges: int = 0
    truncated: bool = False
    epistemic: str = "lower_bound"
    causes: list[str] = field(default_factory=list)
    # (src, dst) -> the tiers of an edge's evidence; `tier` reads the drawn edges'
    edge_tiers: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)
    symbol_ids: dict[str, str] = field(default_factory=dict)  # MNode.key -> symbol id
    # "path:line" of each run of changed lines no symbol holds (`unplaced_sites`)
    unplaced: list[str] = field(default_factory=list)
    fit_nodes: int = 0  # nodes and edges `trim` dropped to fit the reply size
    fit_edges: int = 0

    def mermaid_nodes(self) -> list[MNode]:
        """The drawn nodes plus the `more` node that stands for the omitted ones."""
        if not self.omitted_nodes:
            return list(self.nodes)
        noun = f"{self.more_noun} " if self.more_noun else ""
        label = f"{self.omitted_nodes:,} more {noun}not shown"
        return [*self.nodes, MNode(key=_MORE_KEY, label=label, cls="more")]

    @property
    def tier(self) -> str:
        """scip when every drawn edge is compiler-resolved, contract when every one is a
        contract match, treesitter when none is either, mixed otherwise, '' with no edge."""
        tiers = set().union(*(self.edge_tiers.get((e.src, e.dst), ()) for e in self.edges))
        if not tiers:
            return ""
        if len(tiers) == 1 and (only := next(iter(tiers))) in REPLY_TIERS:
            return only
        return "mixed" if "scip" in tiers else "treesitter"


def trim(graph: DiagramGraph, *, keep_nodes: int, keep_edges: int) -> DiagramGraph:
    """`graph` with its first `keep_nodes` nodes and first `keep_edges` edges: the dropped
    nodes join the `more` node, an edge with a dropped end goes too, and a subgraph left
    holding no node, directly or in a child, is dropped."""
    nodes = graph.nodes[:keep_nodes]
    kept = {n.key for n in nodes}
    edges = [e for e in graph.edges[:keep_edges] if e.src in kept and e.dst in kept]
    dropped_nodes = len(graph.nodes) - len(nodes)
    dropped_edges = len(graph.edges) - len(edges)
    held = {n.group for n in nodes if n.group}
    parents = {s.key: s.parent for s in graph.subgraphs}
    for group in list(held):
        while group := parents.get(group, ""):
            held.add(group)
    return replace(
        graph,
        nodes=nodes,
        edges=edges,
        subgraphs=[s for s in graph.subgraphs if s.key in held],
        omitted_nodes=graph.omitted_nodes + dropped_nodes,
        omitted_edges=graph.omitted_edges + dropped_edges,
        truncated=True,
        epistemic="lower_bound",
        causes=[*graph.causes, *([] if CAUSE_TRUNCATED in graph.causes else [CAUSE_TRUNCATED])],
        fit_nodes=graph.fit_nodes + dropped_nodes,
        fit_edges=graph.fit_edges + dropped_edges,
    )


def summary_for(graph: DiagramGraph) -> str:
    """The reply's first line: what was drawn, what was cut and, when something was,
    the levers still open; at most SUMMARY_MAX characters. Past that `levers` yield first,
    from the last, then the clauses, whole and from the last, so no count is shown in part,
    and then the head is cut. `advice` stays whole, since a cut path would name a prefix
    that matches nothing."""
    nodes = counted(len(graph.nodes), *graph.noun)
    if graph.rest_noun:
        touched = sum(n.cls == "touched" for n in graph.nodes)
        rest = counted(len(graph.nodes) - touched, *graph.rest_noun)
        nodes = f"{counted(touched, *graph.noun)}, {rest}"
    edges = counted(len(graph.edges), *graph.edge_noun)
    head = f"{graph.title}: {nodes}, {edges}{graph.edge_note}"
    if thick := sum(e.style == "thick" for e in graph.edges):
        head += f" ({thick:,} at a changed call site, drawn thick)"
    clauses = list(graph.notes)
    if graph.fit_nodes or graph.fit_edges:
        clauses.append(
            f"{counted(graph.fit_nodes, 'node', 'nodes')} and "
            f"{counted(graph.fit_edges, 'edge', 'edges')} dropped to fit the reply size"
        )
    text = head + "".join(f"; {c}" for c in clauses) + "."
    advice = f" {graph.advice}" if clauses and graph.advice else ""
    levers = graph.levers[:]
    while levers and len(text + advice + _levers_sentence(levers)) > SUMMARY_MAX:
        levers.pop()
    advice += _levers_sentence(levers) if levers else ""
    room = SUMMARY_MAX - len(advice)
    while len(text) > room and clauses:
        clauses.pop()
        text = head + "".join(f"; {c}" for c in clauses) + "…"
    return (text if len(text) <= room else text[: room - 1] + "…") + advice


def _levers_sentence(levers: Sequence[str]) -> str:
    alternatives = ", ".join(levers[:-1]) + " or " if len(levers) > 1 else ""
    return f" To see the rest: {alternatives}{levers[-1]}."


# ---- paths ----------------------------------------------------------------------------


def _cut(key: str, depth: int) -> str:
    """A directory key (`a/b/c`, relative to the base) cut to its first `depth` levels."""
    return "/".join(key.split("/")[:depth]) if key else ""


def _tail(path: str, limit: int = _PATH_SHOWN) -> str:
    return path if len(path) <= limit else "…" + path[-(limit - 1) :]


def external_bucket(base: str, callee_dir: str) -> str:
    """Where an edge leaving the scope points: the directories `base` and `callee_dir`
    share, plus the next directory of `callee_dir` (`server/code/` and `server/core/x`
    give `server/core/`); "" for a callee in the root directory."""
    have, want = base.removesuffix("/").split("/"), callee_dir.split("/") if callee_dir else []
    shared = 0
    while shared < min(len(have), len(want)) and have[shared] == want[shared]:
        shared += 1
    keep = want[: shared + 1]
    return "/".join(keep) + "/" if keep else ""


# ---- module ---------------------------------------------------------------------------


class ModuleDir(NamedTuple):
    """One directory key of the tree read: its path under the base, cut to the read's
    depth ("" for the files directly in the base), and its live indexed files."""

    key: str
    files: int


class ModuleEdge(NamedTuple):
    """Call sites from the files of one directory key into one callee directory."""

    src_key: str
    callee_dir: str  # the callee's directory relative to the base when in scope, else whole
    in_scope: bool  # the callee's file is under the prefix
    sites: int
    top_confidence: float
    compiler_seen: bool  # at least one site the compiler tier resolved


def fold_module_edges(
    pairs: Iterable[Mapping[str, Any]],
    paths: Mapping[str, str],
    *,
    prefix: str,
    base: str,
    limit: int = MODULE_EDGE_ROWS,
) -> tuple[list[ModuleEdge], bool]:
    """(edges, capped): the edge read's (src_key, to_symbol_id) rows folded per callee
    directory, strongest first and cut at `limit`. A pair whose callee has no live
    definition (`paths`, from `callee_paths`) is dropped."""
    folded: dict[tuple[str, str, bool], tuple[int, float, bool]] = {}
    for pair in pairs:
        path = paths.get(str(pair["to_symbol_id"]))
        if path is None:
            continue
        in_scope = path.startswith(prefix)
        callee_dir = path[: path.rfind("/") + 1]
        if in_scope:
            callee_dir = callee_dir[len(base) :]
        key = (str(pair["src_key"]), callee_dir.removesuffix("/"), in_scope)
        sites, conf, seen = folded.get(key, (0, 0.0, False))
        folded[key] = (
            sites + int(pair["sites"]),
            max(conf, float(pair["top_confidence"])),
            seen or bool(pair["compiler_seen"]),
        )
    rows = sorted(
        (ModuleEdge(*key, *value) for key, value in folded.items()),
        key=lambda e: (-e.sites, e.src_key, e.callee_dir, not e.in_scope),
    )
    return rows[:limit], len(rows) > limit


def module_graph(
    dirs: Sequence[ModuleDir],
    edges: Sequence[ModuleEdge],
    *,
    base: str,
    depth: int,
    requested_depth: int,
    max_nodes: int,
    max_edges: int,
    scope_files: int,
    keys_total: int,
    edges_skipped: bool = False,
    edges_capped: bool = False,
) -> DiagramGraph:
    """The module diagram: one node per directory under `base` to `depth` levels (the
    tree read's depth, below `requested_depth` when the read itself was lowered), the
    call sites between them, and up to EXTERNALS_MAX directories outside the scope. A
    tree too wide for `max_nodes` is drawn a level shallower, down to one level, then
    keeps the directories with the most files and folds the rest into the `more` node.
    `keys_total` counts the tree read's keys: past `len(dirs)` the read was cut, which
    only happens at depth 1 with more keys than any `max_nodes`, and the keys it left
    out are folded too."""
    externals = _externals(edges, base, max_nodes)
    d = depth
    while d > 1 and len(_dirs_at(dirs, d)) + len(externals) > max_nodes:
        d -= 1
    at_d = _dirs_at(dirs, d)
    shown = sorted(at_d.items(), key=lambda kv: (-kv[1], kv[0]))
    folded = keys_total - len(dirs)
    if len(shown) + len(externals) > max_nodes:
        keep = max_nodes - 1 - len(externals)
        folded, shown = folded + len(shown) - keep, shown[:keep]
    groups = _shared_levels([k for k, _ in shown])
    nodes = [
        MNode(
            key=f"d:{k}",
            label=f"{f'{k}/' if k else base or '(root)'} ({counted(files, 'file', 'files')})",
            path=f"{base}{k}/" if k else base,
            group=k.split("/")[0] if k.split("/")[0] in groups else "",
        )
        for k, files in shown
    ]
    nodes += [
        MNode(key=f"x:{b}", label=f"{b or '(root)'} (outside)", path=b, cls="external")
        for b in externals
    ]
    pairs = _module_pairs(edges, base, d, at_d)
    ids = _positions(nodes)
    inside = sorted(
        ((pair, v) for pair, v in pairs.items() if pair[0] in ids and pair[1] in ids),
        key=lambda pv: (-pv[1][0], ids[pv[0][0]], ids[pv[0][1]]),
    )
    drawn = inside[:max_edges]
    capped_edges = len(inside) - len(drawn)
    undrawn_ends = len(pairs) - len(inside)
    omitted_edges = len(pairs) - len(drawn)
    truncated = bool(folded or omitted_edges or edges_skipped or edges_capped)
    notes: list[str] = []
    if folded:
        notes.append(f"{folded:,} more directories folded")
    if d < requested_depth:
        notes.append(f"depth lowered from {requested_depth} to fit {max_nodes} nodes")
    if capped_edges:
        notes.append(f"{counted(capped_edges, 'edge', 'edges')} past the cap")
    if undrawn_ends:
        notes.append(f"{counted(undrawn_ends, 'edge', 'edges')} to or from directories not drawn")
    if edges_skipped:
        notes.append(f"{scope_files:,} files in scope, so no call edges were read")
    if edges_capped:
        notes.append("not every call edge was read")
    causes = [CAUSE_CALLS_ONLY]
    if any(not seen for _, (_, _, seen) in drawn):
        causes.append(CAUSE_TREESITTER)
    if edges_skipped:
        causes.append(CAUSE_MODULE_EDGES_SKIPPED)
    if edges_capped:
        causes.append(CAUSE_MODULE_EDGES_CAPPED)
    if truncated:
        causes.append(CAUSE_TRUNCATED)
    narrower = _narrower(dirs, scope_files)
    advice = f"Narrow with prefix={base}{narrower}/." if narrower else ""
    if len(advice) > _ADVICE_MAX:
        advice = "Narrow with prefix set to a directory path from node_index."
    return DiagramGraph(
        nodes=nodes,
        edges=[
            MEdge(src, dst, counted(sites, "call", "calls"), _style(conf))
            for (src, dst), (sites, conf, _) in drawn
        ],
        subgraphs=[MSubgraph(g, f"{base}{g}/") for g in groups],
        direction="TB",
        title=f"Module diagram of {_tail(base) or '(root)'} to depth {d}",
        noun=("directory", "directories"),
        more_noun="directories",
        edge_note=" (call sites aggregated)",
        notes=notes,
        advice=advice,
        omitted_nodes=folded,
        omitted_edges=omitted_edges,
        truncated=truncated,
        causes=causes,
        edge_tiers={
            pair: frozenset({"scip" if seen else "treesitter"}) for pair, (_, _, seen) in drawn
        },
    )


def _narrower(dirs: Sequence[ModuleDir], scope_files: int) -> str:
    """The directory key a narrowing prefix names: the one with the most files at the
    shallowest level whose largest holds fewer than all `scope_files`; '' when no level
    the read holds has one. A directory holding every file is the scope itself, so a
    prefix naming it would read the same files again."""
    level = 1
    while at := [
        (k, n) for k, n in _dirs_at(dirs, level).items() if k and k.count("/") == level - 1
    ]:
        key, files = min(at, key=lambda kv: (-kv[1], kv[0]))
        if files < scope_files:
            return key
        level += 1
    return ""


def _dirs_at(dirs: Sequence[ModuleDir], depth: int) -> dict[str, int]:
    """{key cut to `depth` levels: the files under it}."""
    out: defaultdict[str, int] = defaultdict(int)
    for d in dirs:
        out[_cut(d.key, depth)] += d.files
    return dict(out)


def _externals(edges: Sequence[ModuleEdge], base: str, max_nodes: int) -> list[str]:
    """The directories outside the scope a module diagram draws: the ones its edges reach
    with the most sites, at most EXTERNALS_MAX and one in five of `max_nodes`."""
    sites: defaultdict[str, int] = defaultdict(int)
    for e in edges:
        if not e.in_scope:
            sites[external_bucket(base, e.callee_dir)] += e.sites
    ranked = sorted(sites, key=lambda b: (-sites[b], b))
    return ranked[: min(EXTERNALS_MAX, max_nodes // 5)]


def _module_pairs(
    edges: Sequence[ModuleEdge], base: str, depth: int, keys: Mapping[str, int]
) -> dict[tuple[str, str], tuple[int, float, bool]]:
    """Every edge as the pair of node keys it joins at `depth`, duplicates merged (sites
    summed, the best confidence and compiler evidence kept). An edge inside one directory
    is left out: the node's file count stands for it. An in-scope callee is drawn on its
    directory, or the nearest one above it the tree holds; one with none, an edge into an
    external directory not drawn and an edge from or to a folded directory make pairs no
    node joins, which the caller counts as omitted."""
    out: dict[tuple[str, str], tuple[int, float, bool]] = {}
    for e in edges:
        src = f"d:{_cut(e.src_key, depth)}"
        if not e.in_scope:
            dst = f"x:{external_bucket(base, e.callee_dir)}"
        else:
            key = _cut(e.callee_dir, depth)
            while key not in keys and key:
                key = key.rpartition("/")[0]
            dst = f"d:{key}" if key in keys else f"?:{e.callee_dir}"
        if src == dst:
            continue
        sites, conf, seen = out.get((src, dst), (0, 0.0, False))
        out[(src, dst)] = (sites + e.sites, max(conf, e.top_confidence), seen or e.compiler_seen)
    return out


def _shared_levels(keys: Sequence[str]) -> list[str]:
    """The first directory levels at least two of `keys` share, at most SUBGRAPHS_MAX,
    the ones holding the most first: each is a subgraph."""
    held: defaultdict[str, int] = defaultdict(int)
    for k in keys:
        if k:
            held[k.split("/")[0]] += 1
    return sorted((g for g, n in held.items() if n >= 2), key=lambda g: (-held[g], g))[
        :SUBGRAPHS_MAX
    ]


# ---- calls ----------------------------------------------------------------------------


class Site(NamedTuple):
    """One edge a callers or callees walk read: caller to callee, at a call site."""

    src: str
    dst: str
    path: str
    line: int
    confidence: float
    tier: str


class Symbol(NamedTuple):
    """Where a node's symbol is defined; an external symbol has no path."""

    qualified_name: str
    path: str = ""
    line: int = 0
    tier: str = ""


def calls_graph(
    walks: Mapping[str, Sequence[Site]],
    *,
    starts: Mapping[str, Sequence[str]],
    subjects: Sequence[str],
    symbols: Mapping[str, Symbol],
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    causes: Sequence[str] = (),
    walk_cap: int = 0,
) -> DiagramGraph:
    """The calls diagram of `subjects` from the walks of each direction asked
    (`walks["callers"]`, `walks["callees"]`), each started from `starts[direction]`.
    Nodes rank by hop, then by their strongest edge, compiler-resolved first, then by
    place; past `max_nodes` the rest fold into the `more` node and their edges are counted
    as omitted. `causes` is the walks' envelope; `walk_cap` the edge cap a walk stopped
    at, 0 when none did."""
    hop = _hops(walks, starts)
    pairs: dict[tuple[str, str], list[Site]] = defaultdict(list)
    for sites in walks.values():
        for s in sites:
            pairs[(s.src, s.dst)].append(s)
    keys = list(dict.fromkeys([*subjects, *(k for pair in pairs for k in pair)]))
    strongest: defaultdict[str, float] = defaultdict(float)
    for (src, dst), sites in pairs.items():
        conf = max(s.confidence for s in sites)
        strongest[src] = max(strongest[src], conf)
        strongest[dst] = max(strongest[dst], conf)
    touched = set(subjects)
    unreached = depth + 1
    nodes = sorted(
        (_symbol_node(k, symbols.get(k) or Symbol(k), touched) for k in keys),
        key=lambda n: (
            hop.get(n.key, unreached),
            -strongest[n.key],
            _TIER_RANK.get((symbols.get(n.key) or Symbol(n.key)).tier, 2),
            n.path,
            n.line,
            n.label,
        ),
    )
    folded = max(len(nodes) - max_nodes, 0)
    if folded:
        folded += 1  # the `more` node takes the last place
        nodes = nodes[: max_nodes - 1]
    kept = {n.key for n in nodes}
    groups = _file_subgraphs(nodes)
    nodes = [replace(n, group=n.path) if n.path in groups else n for n in nodes]
    ids = _positions(nodes)
    inside = [(pair, sites) for pair, sites in pairs.items() if pair[0] in kept and pair[1] in kept]
    ranked = sorted(
        inside,
        key=lambda ps: (
            min(hop.get(ps[0][0], unreached), hop.get(ps[0][1], unreached)),
            -_site_count(ps[1]),
            ids[ps[0][0]],
            ids[ps[0][1]],
        ),
    )
    capped_edges = max(len(ranked) - max_edges, 0)
    drawn = ranked[:max_edges]
    omitted_edges = len(pairs) - len(drawn)
    truncated = bool(folded or omitted_edges or walk_cap)
    merged_causes = [c for c in CAUSES if c in causes or (c == CAUSE_TRUNCATED and truncated)]
    notes: list[str] = []
    if folded:
        notes.append(f"{folded:,} more not shown{_calls_levers(direction, depth, max_nodes)}")
    if capped_edges:
        notes.append(f"{counted(capped_edges, 'edge', 'edges')} past the cap")
    if walk_cap:
        notes.append(f"walk truncated at {walk_cap:,} edges")
    return DiagramGraph(
        nodes=nodes,
        edges=[
            MEdge(
                src, dst, _sites_label(_site_count(sites)), _style(max(s.confidence for s in sites))
            )
            for (src, dst), sites in drawn
        ],
        subgraphs=[MSubgraph(p, p) for p in groups],
        title=f"Calls diagram of {_subject_name(subjects, symbols)} "
        f"({'both directions' if direction == 'both' else direction}, depth {depth})",
        notes=notes,
        omitted_nodes=folded,
        omitted_edges=omitted_edges,
        truncated=truncated,
        epistemic="lower_bound" if merged_causes else "exact",
        causes=merged_causes,
        edge_tiers={pair: frozenset(s.tier for s in sites) for pair, sites in drawn},
        symbol_ids={n.key: n.key for n in nodes},
    )


_TIER_RANK = {"scip": 0, "treesitter": 1}


def _hops(
    walks: Mapping[str, Sequence[Site]], starts: Mapping[str, Sequence[str]]
) -> dict[str, int]:
    """Each node's hop distance from its walk's start, breadth first over that walk's
    edges (callers: callee to caller; callees: caller to callee); the smaller of the two."""
    out: dict[str, int] = {}
    for direction, sites in walks.items():
        step: defaultdict[str, list[str]] = defaultdict(list)
        for s in sites:
            near, far = (s.dst, s.src) if direction == "callers" else (s.src, s.dst)
            step[near].append(far)
        seen = dict.fromkeys(starts.get(direction, ()), 0)
        queue = deque(seen)
        while queue:
            near = queue.popleft()
            for far in step[near]:
                if far not in seen:
                    seen[far] = seen[near] + 1
                    queue.append(far)
        for key, h in seen.items():
            out[key] = min(out.get(key, h), h)
    return out


def _calls_levers(direction: str, depth: int, max_nodes: int) -> str:
    """The levers a calls diagram that folded nodes still has: a narrower direction or
    depth, else a higher `max_nodes`, else none."""
    narrow: list[str] = []
    if direction == "both":
        narrow.append("direction=callers")
    if depth > 1:
        narrow.append("depth=1")
    if narrow:
        return " — narrow with " + " or ".join(narrow)
    if max_nodes < MAX_NODES_TOP:
        return f" — raise max_nodes (up to {MAX_NODES_TOP})"
    return ""


def _subject_name(subjects: Sequence[str], symbols: Mapping[str, Symbol]) -> str:
    first = symbols.get(subjects[0]) if subjects else None
    name = short_name(first.qualified_name, module=not first.path) if first else "?"
    return name if len(subjects) <= 1 else f"{name} and {len(subjects) - 1:,} more"


def _symbol_node(key: str, symbol: Symbol, touched: set[str]) -> MNode:
    name = short_name(symbol.qualified_name, module=not symbol.path)
    if not symbol.path:
        return MNode(key=key, label=name, cls="touched" if key in touched else "external")
    return MNode(
        key=key,
        label=node_label(name, symbol.path, symbol.line),
        path=symbol.path,
        line=symbol.line,
        cls="touched" if key in touched else "",
    )


def _file_subgraphs(nodes: Sequence[MNode]) -> list[str]:
    """The files holding at least two drawn nodes, at most SUBGRAPHS_MAX, fullest first."""
    held: defaultdict[str, int] = defaultdict(int)
    for n in nodes:
        if n.path:
            held[n.path] += 1
    shared = sorted((p for p, n in held.items() if n >= 2), key=lambda p: (-held[p], p))
    return shared[:SUBGRAPHS_MAX]


def _site_count(sites: Sequence[Site]) -> int:
    return len({(s.path, s.line) for s in sites})


def _sites_label(sites: int) -> str:
    return f"{sites:,} calls" if sites > 1 else ""


# ---- service --------------------------------------------------------------------------

# How a service edge's label names its contract kind; another kind is shown as stored.
SERVICE_KIND_WORDS = {MATCH_ROUTE: "HTTP", MATCH_IDL: "IDL", MATCH_PACKAGE: "package"}


def service_graph(
    edges: Iterable[ContractEdge],
    members: Sequence[str],
    *,
    group: str,
    lead: str,
    max_nodes: int,
    max_edges: int,
) -> DiagramGraph:
    """The service diagram of repository group `group`: one node per member, `lead` (the
    member the request named, '' for none) touched, and one dotted edge per (consumer,
    provider, contract kind), from the consumer to the provider, labelled with the kind
    and its sites summed over the contract's keys. Members rank by `lead` first, then by
    the sites on their edges, then by name; past `max_nodes` the rest fold into the
    `more` node. Edges rank by sites; past `max_edges` the rest are counted. Every edge
    is a static match, so the diagram is a lower bound."""
    sites: Counter[tuple[str, str, str]] = Counter()
    for e in edges:
        sites[(e.src_ns, e.dst_ns, e.kind)] += e.count
    weight: Counter[str] = Counter()
    for (src, dst, _), n in sites.items():
        weight[src] += n
        weight[dst] += n
    ranked = sorted(members, key=lambda m: (m != lead, -weight[m], m))
    folded = 0
    if len(ranked) > max_nodes:
        folded = len(ranked) - max_nodes + 1  # the `more` node takes the last place
        ranked = ranked[: max_nodes - 1]
    kept = set(ranked)
    inside = sorted(
        ((key, n) for key, n in sites.items() if key[0] in kept and key[1] in kept),
        key=lambda kn: (-kn[1], kn[0]),
    )
    drawn = inside[:max_edges]
    capped_edges = len(inside) - len(drawn)
    omitted_edges = len(sites) - len(drawn)
    truncated = bool(folded or omitted_edges)
    notes: list[str] = []
    advice = ""
    if not sites:
        notes.append("no contract between the members is indexed")
        advice = (
            "Repositories indexed before contract facets need loom code backfill --contract-facets."
        )
    if capped_edges:
        lever = f" — raise max_edges (up to {MAX_EDGES_TOP})" if max_edges < MAX_EDGES_TOP else ""
        notes.append(f"{counted(capped_edges, 'edge', 'edges')} past the cap{lever}")
    if folded:
        notes.append(
            f"{counted(folded, 'repository', 'repositories')} not drawn — raise max_nodes "
            f"to {len(members)}"
        )
    return DiagramGraph(
        nodes=[MNode(key=m, label=m, cls="touched" if m == lead else "") for m in ranked],
        edges=[
            MEdge(src, dst, f"{SERVICE_KIND_WORDS.get(kind, kind)} {n:,}", "dotted")
            for (src, dst, kind), n in drawn
        ],
        title=f"Service diagram of {group}",
        noun=("repository", "repositories"),
        edge_noun=("contract edge", "contract edges"),
        more_noun="repositories",
        edge_note=" (a lower bound)",
        notes=notes,
        advice=advice,
        omitted_nodes=folded,
        omitted_edges=omitted_edges,
        truncated=truncated,
        causes=[
            CAUSE_CONTRACT_MATCH,
            CAUSE_DEPLOYMENT_UNKNOWN,
            *([CAUSE_TRUNCATED] if truncated else []),
        ],
        edge_tiers={(src, dst): frozenset({"contract"}) for (src, dst, _), _ in drawn},
    )


# ---- change ---------------------------------------------------------------------------


def change_graph(
    touched: Sequence[str],
    sites: Sequence[Site],
    *,
    symbols: Mapping[str, Symbol],
    old_lines: Mapping[str, Sequence[tuple[int, int]]],
    new_lines: Mapping[str, Sequence[tuple[int, int]]],
    title: str,
    pr_number: int,
    merged: bool,
    max_nodes: int,
    max_edges: int,
    causes: Sequence[str] = (),
    walk_cap: int = 0,
    unplaced: Sequence[str] = (),
    drifted: Sequence[str] = (),
    unindexed: int = 0,
    cut_files: int = 0,
) -> DiagramGraph:
    """The change diagram: the first CHANGE_TOUCHED_MAX of the `touched` symbols (distinct
    ids, in the order given), then the callers and callees the one-hop walks from them
    read (`sites`): those joined to a walked symbol at a call site the change touched
    (`changed_call_site`, against the diff's `old_lines` and `new_lines`) first, so they
    fold last, then those joined to more walked symbols, then by their strongest edge and
    place; a later touched symbol a walk reaches is ranked so and drawn touched. Past
    `max_nodes` the rest fold into the `more` node, with the touched symbols no walk
    reached. An edge with a call site the change touched is drawn thick and kept first.
    `causes` are the walk's envelope and why a changed line was not placed; `unplaced` the
    runs of changed lines no touched symbol holds (`symbol.diff.unplaced_runs`), and
    `drifted` a merged PR's files changed since the merge in a way their lines cannot be
    placed, both listed in `unplaced` in that order; `unindexed` the changed files the
    index does not hold; `cut_files` the source files the diff's cap left out
    (`diff_cut`); `pr_number` and `merged` (a merged PR's) pick the call the summary names
    for the touched symbols not drawn."""
    pairs: dict[tuple[str, str], list[Site]] = defaultdict(list)
    for s in sites:
        pairs[(s.src, s.dst)].append(s)
    marked = set(touched)
    walked = touched[:CHANGE_TOUCHED_MAX]
    seeds = set(walked)
    changed = {
        pair
        for pair, group in pairs.items()
        if any(changed_call_site(s, old_lines, new_lines) for s in group)
    }
    joined: defaultdict[str, set[str]] = defaultdict(set)
    strongest: defaultdict[str, float] = defaultdict(float)
    on_changed: set[str] = set()  # joined to a walked symbol at a changed call site
    for (src, dst), group in pairs.items():
        at_change = (src, dst) in changed
        for near, far in ((src, dst), (dst, src)):
            if near not in seeds:
                joined[near] |= {far} & seeds
                strongest[near] = max(strongest[near], *(s.confidence for s in group))
                if at_change and far in seeds:
                    on_changed.add(near)
    first = [_symbol_node(k, symbols.get(k) or Symbol(k), marked) for k in walked]
    neighbours = sorted(
        (_symbol_node(k, symbols.get(k) or Symbol(k), marked) for k in joined),
        key=lambda n: (
            n.key not in on_changed,
            -len(joined[n.key]),
            -strongest[n.key],
            n.path,
            n.line,
            n.label,
        ),
    )
    ordered = [*first, *neighbours]
    unreached = len(marked - {n.key for n in ordered})
    nodes = ordered[: max_nodes - 1] if len(ordered) > max_nodes or unreached else ordered
    cut = ordered[len(nodes) :]
    folded_touched = sum(n.key in marked for n in cut)
    folded = unreached + len(cut)
    kept = {n.key for n in nodes}
    groups = _file_subgraphs(nodes)
    nodes = [replace(n, group=n.path) if n.path in groups else n for n in nodes]
    ids = _positions(nodes)
    inside = {pair: group for pair, group in pairs.items() if pair[0] in kept and pair[1] in kept}
    thick = changed & inside.keys()
    ranked = sorted(
        inside.items(),
        key=lambda pg: (pg[0] not in thick, -_site_count(pg[1]), ids[pg[0][0]], ids[pg[0][1]]),
    )
    drawn = ranked[:max_edges]
    omitted_edges = len(pairs) - len(drawn)
    capped = len(marked) > len(seeds)  # the touched symbols past the cap were not walked
    truncated = bool(folded or omitted_edges or walk_cap or capped)
    named = [c for c in CAUSES if c in causes or (c == CAUSE_TRUNCATED and truncated)]
    named += [c for c in dict.fromkeys(causes) if c not in CAUSES]
    named += [CAUSE_TOUCHED_CAPPED] if capped else []
    named += [CAUSE_DIFF_CUT] if cut_files else []
    listed = unplaced_sites([*unplaced, *drifted])
    notes, levers = _change_summary(
        drawn_touched=len(marked & kept),
        touched_total=len(marked),
        folded_touched=folded_touched,
        folded_near=len(cut) - folded_touched,
        capped_edges=len(ranked) - len(drawn),
        walk_cap=walk_cap,
        unplaced_runs=len(unplaced),
        drifted=len(drifted),
        listed=len(listed),
        unindexed=unindexed,
        cut_files=cut_files,
        pr_number=pr_number,
        merged=merged,
        max_nodes=max_nodes,
        max_edges=max_edges,
    )
    return DiagramGraph(
        nodes=nodes,
        edges=[
            MEdge(
                src,
                dst,
                _sites_label(_site_count(group)),
                "thick" if (src, dst) in thick else _style(max(s.confidence for s in group)),
            )
            for (src, dst), group in drawn
        ],
        subgraphs=[MSubgraph(p, p) for p in groups],
        title=title,
        noun=("touched symbol", "touched symbols"),
        rest_noun=("neighbour", "neighbours"),
        notes=notes,
        levers=levers,
        omitted_nodes=folded,
        omitted_edges=omitted_edges,
        truncated=truncated,
        epistemic="lower_bound" if named else "exact",
        causes=named,
        edge_tiers={pair: frozenset(s.tier for s in group) for pair, group in drawn},
        symbol_ids={n.key: n.key for n in nodes},
        unplaced=listed,
    )


_FEWER_FILES = "pass a diff of fewer files"


def _change_summary(
    *,
    drawn_touched: int,
    touched_total: int,
    folded_touched: int,
    folded_near: int,
    capped_edges: int,
    walk_cap: int,
    unplaced_runs: int,
    drifted: int,
    listed: int,
    unindexed: int,
    cut_files: int,
    pr_number: int,
    merged: bool,
    max_nodes: int,
    max_edges: int,
) -> tuple[list[str], list[str]]:
    """(the change summary's clauses of what was cut, the levers still open), from the
    touched symbols (drawn, in all, folded into the `more` node) and the `unplaced`
    entries (runs, drifted files, listed). The counts no other field carries come first
    and fit within SUMMARY_MAX together, so a summary too long for every clause drops only
    counts `unplaced`, `omitted_nodes`, `omitted_edges` and `truncated` also carry."""
    notes = []
    if drawn_touched < touched_total:
        notes.append(f"{drawn_touched:,} of {touched_total:,} touched symbols drawn")
    if cut_files:
        notes.append(f"{counted(cut_files, 'file', 'files')} cut from the diff")
    if unplaced_runs:
        notes.append(counted(unplaced_runs, "unplaced run", "unplaced runs"))
    if drifted:
        notes.append(f"{counted(drifted, 'file', 'files')} changed since the merge")
    if unindexed:
        notes.append(f"{counted(unindexed, 'changed file', 'changed files')} not indexed")
    if listed < unplaced_runs + drifted:
        notes.append(f"unplaced lists the first {listed:,}")
    if folded_near:
        notes.append(f"{counted(folded_near, 'neighbour', 'neighbours')} folded")
    if capped_edges:
        notes.append(f"{counted(capped_edges, 'edge', 'edges')} past the cap")
    if walk_cap:
        notes.append(f"walk truncated at {walk_cap:,} edges")
    levers = []
    if drawn_touched < touched_total:
        levers.append(_touched_lever(pr_number, merged))
    if (folded_touched or folded_near) and max_nodes < MAX_NODES_TOP:
        levers.append(f"raise max_nodes (up to {MAX_NODES_TOP})")
    if folded_near:
        levers.append(_FEWER_FILES)
    if capped_edges and max_edges < MAX_EDGES_TOP:
        levers.append(f"raise max_edges (up to {MAX_EDGES_TOP})")
    return notes, list(dict.fromkeys(levers))


def _touched_lever(pr_number: int, merged: bool) -> str:
    """Where the touched symbols a change diagram did not draw are listed: code.impact
    reads an open PR's range, and a merged PR's review brief lists the definitions its
    hunks touch."""
    if not pr_number:
        return _FEWER_FILES
    if merged:
        return f'call code.review_brief pr_number={pr_number} sections=["symbols"]'
    return f"call code.impact pr_number={pr_number} for every touched symbol"


def changed_call_site(
    site: Site,
    old_lines: Mapping[str, Sequence[tuple[int, int]]],
    new_lines: Mapping[str, Sequence[tuple[int, int]]],
) -> bool:
    """Whether a change touched `site`'s call line: an index edge's line among the old-side
    lines the diff removes or replaces (the revision the index holds; a merged PR's
    reversed diff has the merge there), a post-image edge's among the new-side lines the
    diff adds (the PR head's)."""
    ranges = new_lines if site.tier == POST_IMAGE_TIER else old_lines
    return any(first <= site.line <= last for first, last in ranges.get(site.path, ()))


def unplaced_sites(sites: Iterable[str]) -> list[str]:
    """The first of `sites` while they are fewer than UNPLACED_MAX and take at most
    UNPLACED_MAX_CHARS characters in the reply as the transport writes it, in order."""
    kept: list[str] = []
    for site in sites:
        if len(kept) == UNPLACED_MAX or reply_chars([*kept, site]) > UNPLACED_MAX_CHARS:
            break
        kept.append(site)
    return kept


# ---- labels ---------------------------------------------------------------------------


def short_name(qualified_name: str, *, module: bool = True) -> str:
    """A symbol's last two name segments, with the separator its name uses (`::`, else
    `.`), at most SHORT_NAME_MAX characters with a leading "…" when cut. With
    `module=False` a leading dotted module (`pkg.models::Foo::bar`) is dropped first: the
    node's path already names it."""
    sep = "::" if "::" in qualified_name else "."
    parts = qualified_name.split(sep)
    if not module and sep == "::" and len(parts) > 1 and "." in parts[0]:
        parts = parts[1:]
    name = sep.join(parts[-2:])
    return name if len(name) <= SHORT_NAME_MAX else "…" + name[-(SHORT_NAME_MAX - 1) :]


def node_label(name: str, path: str, line: int) -> str:
    """`name (path:line)`, the path cut to its tail after "…/" when the label would pass
    LABEL_MAX characters."""
    label = f"{name} ({path}:{line})"
    over = len(label) - LABEL_MAX
    if over > 0:
        path = "…/" + path[over + 2 :]
    return f"{name} ({path}:{line})"


def _style(confidence: float) -> EdgeStyle:
    return "solid" if confidence >= SOLID_CONFIDENCE else "dotted"


def _positions(nodes: Sequence[MNode]) -> dict[str, int]:
    """Each node key's Mermaid id number, the order edges tie-break on."""
    ids, _ = node_ids(nodes)
    return {key: int(nid[1:]) for key, nid in ids.items()}
