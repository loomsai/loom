"""The change diagram: the symbols a merged or open pull request, or a diff, touches, read
as code.impact reads a change (`diff_touch`), with their direct callers and callees.

A merged PR is looked for first (the PR ledger, then the mirror): its diff is mapped as
the review brief maps it, reversed so its old side is the merge commit and placed on the
indexed head, so a squash merge inside the head is drawn on the lines the index holds, not
on its parent's. Otherwise the PR is an open one, read through its post-image overlay.
Either diff is read up to code.impact's cap, whole files first, and the source files past
it are counted."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.code.api.models_diagram import CodeDiagramInput
from server.code.api.models_symbol import CodeCallersInput
from server.code.app.diagram.calls import WALK_EDGES_MAX, located
from server.code.app.index.mirrors import history_dir
from server.code.app.index.pr_overlay import cut_diff, open_pr_tips
from server.code.app.index.review_brief import MAX_DIFF_CHARS
from server.code.app.index.review_brief_build import cut_paths, merged_diff, reversed_on_index
from server.code.app.review_brief import merged_pr_facts
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.coverage import (
    _declined_safe,
    _graph_paths,
    _scip_coverage,
    _unindexed_paths,
)
from server.code.app.symbol.diff import Hunk, _parse_unified_diff_full, unplaced_runs
from server.code.app.symbol.edges import _pr_overlay, _walk_edges
from server.code.app.symbol.impact import DiffTouch, diff_touch
from server.code.app.symbol.resolve import _seed_ids_of
from server.code.domain.diagram import CAUSE_DRIFTED, CHANGE_TOUCHED_MAX, DiagramGraph, change_graph
from server.code.domain.index.blame_range import sha_text
from server.code.domain.index.epistemic import envelope
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.index.verdicts import is_graphed_path
from server.code.store.index import CodeRepo
from server.core.errors import NotFoundError
from server.observability import degradations


@dataclass(frozen=True)
class ChangeSource:
    """Where a change diagram's diff comes from, resolved before the cache is read, with
    no graph read. A raw diff (no `pr_number`) is the caller's session content, which the
    shared per-commit cache may not keep."""

    pr_number: int = 0
    cfg: Any = None
    merge_sha: str = ""  # a merged PR's merge commit
    files: tuple[str, ...] = ()  # its changed files, as the ledger or the mirror lists them
    head_sha: str = ""  # an open PR's head and merge base, as the mirror holds them
    base_sha: str = ""
    overlay: Any = None  # an open PR's overlay, when it had to be loaded to be named

    @property
    def cache_parts(self) -> dict[str, str]:
        """The parts of the cache key that name the change: the merge commit, or the open
        PR's range."""
        if self.merge_sha:
            return {"merge_sha": self.merge_sha}
        if self.pr_number:
            return {"pr_head": self.head_sha, "pr_base": self.base_sha}
        return {}


async def change_source(repo: CodeRepo, org: str, ns: str, input: CodeDiagramInput) -> ChangeSource:
    """The source of `input`'s change: a raw diff, a PR merged inside the indexed head, or
    an open PR named by the head and merge base the mirror holds (`open_pr_tips`), so a
    cached diagram is found without loading the overlay. A PR that is neither is a 404."""
    if not input.pr_number:
        return ChangeSource()
    n = input.pr_number
    cfg = repo_for_namespace(org, ns)
    if cfg is None:
        raise NotFoundError(f"PR #{n}: namespace {ns!r} has no repository entry to read it from")
    with code_span("diagram.change.source"):
        if facts := await merged_pr_facts(repo, org, ns, cfg, pr_number=n):
            sha = sha_text(facts.get("merge_sha"))
            files = tuple(str(f) for f in facts.get("files") or ())
            return ChangeSource(n, cfg, merge_sha=sha, files=files)
        if (tips := await open_pr_tips(cfg, n)) is not None:
            return ChangeSource(n, cfg, head_sha=tips.head_sha, base_sha=tips.base_sha)
        overlay = await _pr_overlay(repo, org, ns, n)
    if not overlay.ok:
        raise NotFoundError(_not_open(n, overlay.reason))
    return ChangeSource(
        n, cfg, head_sha=overlay.head_sha, base_sha=overlay.base_sha, overlay=overlay
    )


async def build_change(
    repo: CodeRepo,
    org: str,
    ns: str,
    input: CodeDiagramInput,
    source: ChangeSource,
    *,
    head: str,
) -> DiagramGraph:
    """The change diagram of `source` at the indexed `head`: the touched symbols, one hop
    of callers and callees of the first CHANGE_TOUCHED_MAX, walked together, the runs of
    changed lines no touched symbol holds in `unplaced` (`unplaced_runs`), and the source
    files past the diff's cap counted."""
    overlay, diff = source.overlay, input.diff
    merged = MergedChange(diff, "", {}, False)  # no merge: no parent, nothing drifted
    with code_span("diagram.change.touch") as sp:
        if source.merge_sha:
            merged = await _merged(repo, org, ns, source, head)
            diff = merged.diff
        elif source.pr_number:
            overlay = overlay or await _open_overlay(repo, org, ns, source)
            diff = overlay.diff
        diff, cut = _cut(diff, tuple(source.cfg.path_prefixes) if source.cfg else ())
        touch = await diff_touch(
            repo,
            org,
            ns,
            files=[],
            diff=diff,
            overlay=overlay,
            new_side_sha=merged.new_side_sha,
            exclude_paths=merged.drifted_lines.keys(),
        )
        span_attrs(sp, results=len(touch.touched_rows))
    # an id names no file, so two files' rows of one name share it: one node, both walked
    ids = list(dict.fromkeys(str(r["symbol_id"]) for r in touch.touched_rows))
    walked = set(ids[:CHANGE_TOUCHED_MAX])
    kept = [r for r in touch.touched_rows if str(r["symbol_id"]) in walked]
    walk_input = CodeCallersInput(
        depth=1,
        max_nodes=min(WALK_EDGES_MAX, 2 * input.max_edges),
        edge_kinds=["calls"],
        include_lessons=False,
    )
    seed_ids = _seed_ids_of(kept)
    with code_span("diagram.change.walk", seeds=len(seed_ids)) as sp:
        walks = await asyncio.gather(
            *(
                _walk_edges(
                    repo,
                    org,
                    ns,
                    walk_input,
                    direction=d,
                    seed_ids=seed_ids,
                    via_for={},
                    overlay=overlay,
                    via_member={},
                )
                for d in ("callers", "callees")
                if seed_ids  # a change that touches no symbol has nothing to walk
            )
        )
        span_attrs(sp, edges=sum(len(w[0]) for w in walks))
    edges = [e for w in walks for e in w[0]]
    # a touched symbol past the cap that a walk reaches is drawn at its touched row;
    # an open PR's post-image symbols locate the ends the index does not hold
    known = touch.touched_rows
    if overlay is not None:
        known = [*known, *(s.row() for s in overlay.symbols)]
    at, (causes, unindexed) = await asyncio.gather(
        located(repo, org, ns, known, edges), _envelope(repo, org, ns, kept, touch)
    )
    # a file whose new side was not read (a raw diff's, a PR's past the 50 read or not
    # parsed) has a run it adds placed where the old side holds it; `gate_rows[1]` are the
    # definitions of the source files, classes included
    unplaced = unplaced_runs(
        touch.unmapped,
        touch.changes,
        definitions=touch.gate_rows[1],
        touched=touch.touched_rows,
        new_side=touch.new_side,
    )
    return change_graph(
        ids,
        [at.site(e) for e in edges],
        symbols=at.symbols,
        old_lines={p: [r for h in hunks for r in h.removed] for p, hunks in touch.changes.items()},
        new_lines={p: _new_side_lines(hunks) for p, hunks in touch.changes.items()},
        title=_title(source, overlay),
        pr_number=source.pr_number,
        merged=bool(source.merge_sha),
        max_nodes=input.max_nodes,
        max_edges=input.max_edges,
        causes=[*causes, *touch.causes, *([CAUSE_DRIFTED] if merged.drifted else [])],
        walk_cap=walk_input.max_nodes if any(w[1] for w in walks) else 0,
        unplaced=[f"{p}:{n}" for p, n in unplaced],
        drifted=[f"{p}:{a}" for p, a in sorted(merged.drifted_lines.items())],
        unindexed=unindexed,
        cut_files=len(cut - merged.drifted_lines.keys()),  # a drifted file is in `unplaced`
    )


class MergedChange(NamedTuple):
    """A merged PR's change as the diagram reads it (`_merged`)."""

    # its diff reversed and placed on the indexed head, test files' hunks included
    diff: str
    # the diff's new side: the merge's parent
    new_side_sha: str
    # the first old-side line of each changed source file not placeable on the head
    drifted_lines: dict[str, int]
    # such a file has a hunk, or the drift since the merge was not read
    drifted: bool


async def _merged(
    repo: CodeRepo, org: str, ns: str, source: ChangeSource, head: str
) -> MergedChange:
    """The merged PR's change placed on `head`, as the review brief maps it, test files
    included since the diagram draws test functions. A diff the mirror cannot give is a
    404: no diagram is drawn from a file list alone."""
    git_dir, gap = await history_dir(source.cfg, clone=False)
    m = await merged_diff(
        repo,
        org,
        ns,
        git_dir=git_dir,
        gap=gap,
        merge_sha=source.merge_sha,
        parent_sha="",
        changed_paths=list(source.files),
        path_prefixes=tuple(source.cfg.path_prefixes),
        rows_at=head,
        tests=True,
    )
    if m.diff_failed:
        raise NotFoundError(
            f"PR #{source.pr_number}: the merge's diff could not be read ({m.diff_failed})"
        )
    diff, not_placed = reversed_on_index(m.diff, m.since)
    placed = m.since.keys() - not_placed
    unplaced = {p for p in m.drifted if is_graphed_path(p) and p not in placed}
    first = _first_old_lines(diff, unplaced) if unplaced else {}
    return MergedChange(diff, m.parent_sha, first, bool(first or m.drift_failed))


def _cut(diff: str, prefixes: tuple[str, ...]) -> tuple[str, set[str]]:
    """(`diff` within MAX_DIFF_CHARS, what code.impact reads of a diff, cut at a file
    boundary (`cut_diff`) or, in a first file longer than that, before the first hunk that
    does not fit, so no hunk is read in part: a hunk header without its lines reads as
    changing its whole range, and a file header without a hunk as changing the whole file,
    so with no hunk that fits nothing is read; the source files inside the indexed
    `prefixes` it leaves out in whole or in part)."""
    kept, cut = cut_diff(diff, MAX_DIFF_CHARS)
    if not cut:
        return diff, set()
    if len(kept) == MAX_DIFF_CHARS:  # `cut_diff` found no file boundary under the cap
        end = kept.rfind("\n@@ ")
        kept = kept[:end] if kept.find("\n@@ ") < end else ""
    return kept, {
        p
        for p in cut_paths(diff, kept)
        if is_graphed_path(p) and (not prefixes or p.startswith(prefixes))
    }


def _first_old_lines(diff: str, paths: set[str]) -> dict[str, int]:
    """The first old-side line each of `paths` changes in `diff`, by path; a path with no
    hunk is left out."""
    _, _, changes = _parse_unified_diff_full(diff)
    out: dict[str, int] = {}
    for p in paths:
        if hunks := changes.get(p):
            h = hunks[0]
            out[p] = min([a for a, _ in h.removed] + [max(i.after, 1) for i in h.inserted])
    return out


def _new_side_lines(hunks: list[Hunk]) -> list[tuple[int, int]]:
    """The new-side lines `hunks` add, inclusive ranges: each run's, or for a hunk sent
    without its lines (a zero-context diff) its header's new range."""
    out: list[tuple[int, int]] = []
    for h in hunks:
        if h.blocks:
            out += [(b.new, b.new + len(b.added) - 1) for b in h.blocks if b.added]
        elif h.new[1]:
            out.append((h.new[0], h.new[0] + h.new[1] - 1))
    return out


async def _open_overlay(repo: CodeRepo, org: str, ns: str, source: ChangeSource) -> Any:
    """The open PR's overlay, loaded on a cache miss. One the mirror no longer reads is a
    404; one of another range than the source named (the mirror fetched in between) is
    drawn and noted, so it is not kept under the source's key."""
    overlay = await _pr_overlay(repo, org, ns, source.pr_number)
    if not overlay.ok:
        raise NotFoundError(_not_open(source.pr_number, overlay.reason))
    if (overlay.head_sha, overlay.base_sha) != (source.head_sha, source.base_sha):
        degradations.partial("git_mirror", "pr_head_moved", overlay.head_sha[:12])
    return overlay


async def _envelope(
    repo: CodeRepo, org: str, ns: str, kept: list[dict[str, Any]], touch: DiffTouch
) -> tuple[list[str], int]:
    """(the coverage causes of the touched symbols, as code.impact discloses them, how many
    changed files the index does not hold). Each read fails open to a lower bound."""
    paths = list(dict.fromkeys(str(r["path"]) for r in kept))
    touched_paths, _ = _graph_paths(paths, kept)
    _, bare = _graph_paths(touch.seed_paths, touch.symbol_rows)
    (unresolved, ambiguous), covered, unindexed = await asyncio.gather(
        _declined_safe(repo, org, ns, kept),
        _scip_coverage(repo, org, ns, touched_paths, touch.symbol_rows),
        _unindexed_paths(repo, org, ns, bare),
    )
    env = envelope(
        unresolved=unresolved,
        ambiguous=ambiguous,
        seed_paths=[*touched_paths, *sorted(unindexed)],
        scip_paths=covered,
        unindexed_paths=unindexed,
    )
    return env.causes, len(unindexed)


def _title(source: ChangeSource, overlay: Any) -> str:
    if source.merge_sha:
        return f"Change diagram of PR #{source.pr_number} (merged as {source.merge_sha[:7]})"
    if source.pr_number:
        return f"Change diagram of PR #{source.pr_number} (open at {overlay.head_sha[:7]})"
    return "Change diagram of the diff"


def _not_open(pr_number: int, reason: str) -> str:
    return f"no open or merged PR #{pr_number} in this index ({reason})"
