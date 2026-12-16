"""A pull request's post-image as a transient overlay on the index.

The index describes the branch tip. A PR that ADDS a function has no row for
it: `code.impact` cannot seed from it, `code.callers` cannot find it, and the
call sites the PR itself introduces are edges nobody wrote. This module
parses the PR's post-image files with the same
tree-sitter extractors the ingest runs, classifies each function as `added`
(no indexed row of that qualified name in the changed paths), `modified` (a
new-side hunk overlaps its span) or `unchanged`, and binds the files' call
sites against the index's name table WITH the PR's own definitions added —
so an added function is a seed and a caller inside the PR is an edge.

The post-image comes from one of two places. A caller holding the PR's checkout
sends it (`pr_files` / `pr_diff`, set for the request by `reads_post_image`):
then no diff is read from git, so any Loom on the service places the PR's
lines, one with no mirror (yet) included; the brief of an open PR still reads
the indexed head's blobs for drift. Otherwise it is `refs/pull/N/head` on the
bare mirror, diffed against its merge-base with the entry's branch.

Nothing is written. The read paths merge the overlay's rows over the index's
at request time and say so (`overlay: true`); `epistemic` is untouched — an
overlay edge is a parser-tier edge like any other, and a call site the PR
deletes is not removed from the index's rows (disclosed here, not hidden).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, NamedTuple, cast

from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger("loom.code_index.pr_overlay")

OVERLAY_TIER = "overlay"
MAX_FILES = 50
MAX_DIFF_BYTES = 1_500_000
MAX_NAMES = 8000
NAME_CHUNK = 2000
_CACHE_MAX = 16
_HUNK_RE = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

HEAD_NOT_IN_MIRROR = "head_not_in_mirror"
NO_REPO = "no_repo_entry"
NO_MERGE_BASE = "no_merge_base"
# In a live overlay's note: changed files a later request may still read
NOT_REACHED = "not reached"
# A Loom with no git mirror and no post-image in the request: `mirrors.history_dir`
# answers `no_git_mirror: …` while the mirror is not here, and `no_git_history: …` on a
# host that keeps none (LOOM_GIT_HISTORY=none).
NO_GIT_MIRROR = "no_git_mirror"
NO_GIT_HISTORY = "no_git_history"
# The overlay could not be read: a mirror or store read failed, or its load raised.
LOAD_FAILED = "error"
# `overlay_head_sha` of a post-image sent without its head commit.
POSTED_PREFIX = "posted:"
# In an open brief's `overlay_note`: the overlay parsed another head than the brief's diff.
HEAD_MOVED = "head moved"


def overlay_off(note: str) -> bool:
    """Whether an `overlay_note` is why the overlay was off (`PrOverlay.reason`), not what
    a live overlay left out (`_note_left_out`)."""
    off = (NO_REPO, HEAD_NOT_IN_MIRROR, NO_MERGE_BASE, LOAD_FAILED)
    return note in off or note.startswith((NO_GIT_MIRROR, NO_GIT_HISTORY))


def note_may_change(note: str) -> bool:
    """Whether an `overlay_note` names what a later read may change: the overlay was off,
    a changed file was not reached (its parse time spent, or its parse could not run
    here), or another head was parsed. A file over the size cap, or whose parse raised or
    ran past its limits, reads the same way again, so a note of that alone is not."""
    return overlay_off(note) or NOT_REACHED in note or HEAD_MOVED in note


@dataclass(frozen=True)
class OverlaySymbol:
    symbol_id: str
    qualified_name: str
    name: str
    kind: str
    signature: str
    path: str
    start_line: int
    end_line: int
    status: str  # added | modified | unchanged

    def row(self) -> dict[str, Any]:
        """The shape `CodeRepo.functions_for_paths` returns, tier `overlay`."""
        return {
            "symbol_id": self.symbol_id,
            "qualified_name": self.qualified_name,
            "name": self.name,
            "signature": self.signature,
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "tier": OVERLAY_TIER,
            "kind": self.kind,
            "overlay_status": self.status,
        }


@dataclass(frozen=True)
class OverlayEdge:
    edge_kind: str
    from_symbol_id: str
    to_symbol_id: str
    from_qualified_name: str
    to_qualified_name: str
    path: str
    line: int
    confidence: float

    def row(self) -> dict[str, Any]:
        """The shape `CodeRepo.edges_for_symbols` returns, tier `overlay`."""
        return {
            "tier": OVERLAY_TIER,
            "edge_kind": self.edge_kind,
            "to_symbol_id": self.to_symbol_id,
            "from_symbol_id": self.from_symbol_id,
            "path": self.path,
            "line": self.line,
            "from_qualified_name": self.from_qualified_name,
            "to_qualified_name": self.to_qualified_name,
            "confidence": self.confidence,
            "is_live": 1,
        }


@dataclass
class PrOverlay:
    pr_number: int
    head_sha: str = ""
    base_sha: str = ""
    changed_paths: list[str] = field(default_factory=list)
    diff: str = ""
    hunks: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    symbols: list[OverlaySymbol] = field(default_factory=list)
    edges: list[OverlayEdge] = field(default_factory=list)
    reason: str = ""  # '' when the overlay is live
    note: str = ""  # what a live overlay left out
    unreached: int = 0  # changed files whose parse it did not get back: a later request reads them
    # The changed files whose post-image parsed whole, within its limits: `symbols` holds
    # every function of each, so a line the diff adds there sits in one of them or in none
    parsed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.reason and bool(self.head_sha)

    @property
    def added(self) -> list[OverlaySymbol]:
        return [s for s in self.symbols if s.status == "added"]

    def symbols_named(self, name: str) -> list[OverlaySymbol]:
        """Definitions the PR's post-image holds under `name`: the exact
        qualified name, a `::`-suffix of it, or the bare name."""
        name = name.strip()
        if not name:
            return []
        out = [s for s in self.symbols if s.qualified_name == name]
        if not out:
            out = [s for s in self.symbols if s.qualified_name.endswith("::" + name)]
        if not out and "::" not in name:
            out = [s for s in self.symbols if s.name == name]
        return out

    def edge_rows(self, ids: list[str], *, direction: str) -> list[dict[str, Any]]:
        """The overlay's edges whose near end is one of `ids` — `callers`
        matches `to_symbol_id`, `callees` matches `from_symbol_id`."""
        wanted = set(ids)
        key = "to_symbol_id" if direction == "callers" else "from_symbol_id"
        return [e.row() for e in self.edges if getattr(e, key) in wanted]

    def disclosure(self) -> dict[str, Any]:
        return {
            "overlay": self.ok,
            "overlay_head_sha": self.head_sha if self.ok else "",
            "overlay_added": len(self.added) if self.ok else 0,
            "overlay_note": self.reason or self.note,
        }


@dataclass(frozen=True)
class PostImage:
    """An open PR's post-image as its caller sent it: changed files' text at the
    head, and the PR's diff. Lives for one request."""

    pr_number: int
    files: dict[str, str]
    diff: str
    head_sha: str = ""
    base_sha: str = ""

    def digest(self) -> str:
        h = hashlib.sha256()
        for path in sorted(self.files):
            h.update(path.encode() + b"\0" + self.files[path].encode() + b"\0")
        h.update(self.diff.encode())
        return h.hexdigest()

    def changed_paths(self) -> list[str]:
        """The paths the diff names, in its order; the posted files' when it names none."""
        return diff_paths(self.diff) or list(self.files)


_POSTED: ContextVar[PostImage | None] = ContextVar("loom_pr_post_image", default=None)


def posted(pr_number: int) -> PostImage | None:
    """The post-image this request sent for `pr_number`, if any."""
    img = _POSTED.get()
    return img if img is not None and img.pr_number == int(pr_number) else None


def post_image_of(inp: Any) -> PostImage | None:
    """The post-image an op input carries (`pr_files` / `pr_diff`), or None."""
    files = dict(getattr(inp, "pr_files", None) or {})
    diff = str(getattr(inp, "pr_diff", "") or "")
    if not (files or diff):
        return None
    return PostImage(
        pr_number=int(getattr(inp, "pr_number", 0) or 0),
        files=files,
        diff=diff,
        head_sha=str(getattr(inp, "pr_head_sha", "") or "").strip().lower(),
        base_sha=str(getattr(inp, "pr_base_sha", "") or "").strip().lower(),
    )


def reads_post_image[H: Callable[..., Awaitable[Any]]](handler: H) -> H:
    """Make the input's post-image the request's for the handler's run, so every
    overlay read inside it (the brief's nested impact read too) parses what the
    caller sent. An input without one leaves an outer request's in place."""

    @functools.wraps(handler)
    async def run(inp: Any, *args: Any, **kwargs: Any) -> Any:
        img = post_image_of(inp)
        if img is None:
            return await handler(inp, *args, **kwargs)
        token = _POSTED.set(img)
        try:
            return await handler(inp, *args, **kwargs)
        finally:
            _POSTED.reset(token)

    return run  # type: ignore[return-value]


def diff_paths(diff: str) -> list[str]:
    """Every path a unified diff names (`diff --git a/x b/y`, both sides), in
    order: a deleted file is named although it has no post-image."""
    out: list[str] = []
    for line in diff.splitlines():
        if not line.startswith("diff --git "):
            continue
        for part in line[len("diff --git ") :].split(" "):
            p = part[2:] if part.startswith(("a/", "b/")) else part
            if p and p != "/dev/null" and p not in out:
                out.append(p)
    return out


# ---- pure pieces ---------------------------------------------------------------


def new_side_hunks(diff: str) -> dict[str, list[tuple[int, int]]]:
    """path → NEW-side line ranges from `+++ b/…` headers and `@@` hunks
    (a `-U0` diff makes the ranges exactly the changed lines)."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            p = line[4:].strip()
            p = p[2:] if p.startswith("b/") else p
            path = "" if p == "/dev/null" else p
            if path:
                ranges.setdefault(path, [])
        elif path and line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2) or 1)
                ranges[path].append((start, max(start, start + count - 1)))
    return ranges


def cut_diff(diff: str, max_bytes: int) -> tuple[str, bool]:
    """Cut at a file boundary when longer than `max_bytes` (the conventions diff's
    rule)."""
    if len(diff) <= max_bytes:
        return diff, False
    cut = diff.rfind("\ndiff --git ", 0, max_bytes)
    return (diff[:cut] if cut > 0 else diff[:max_bytes]), True


def classify_symbols(
    pf_symbols: list[Any],
    indexed: set[str],
    hunks: list[tuple[int, int]],
) -> list[OverlaySymbol]:
    """The post-image functions of one file against the qualified names the
    index defines anywhere (`indexed`, from the name-keyed side table — a
    point read, so a hub file cannot starve the answer): `added` when the
    index holds no definition of the qualified name, `modified` when a
    new-side hunk overlaps the span, else `unchanged`. A second definition
    of a name the index already has is not `added`: the index's row is the
    seed the walk continues from."""
    from server.code.domain.extract.treesitter import symbol_id

    out: list[OverlaySymbol] = []
    for s in pf_symbols:
        if s.kind not in ("function", "method") or not getattr(s, "has_body", True):
            continue
        if s.qualified_name not in indexed:
            status = "added"
        elif any(a <= s.end_line and b >= s.start_line for a, b in hunks):
            status = "modified"
        else:
            status = "unchanged"
        out.append(
            OverlaySymbol(
                symbol_id=symbol_id(s.qualified_name, s.signature),
                qualified_name=s.qualified_name,
                name=s.name,
                kind=s.kind,
                signature=s.signature,
                path=s.path,
                start_line=int(s.start_line),
                end_line=int(s.end_line),
                status=status,
            )
        )
    return out


def merge_name_table(
    master: dict[str, list[tuple[str, str, str]]],
    symbols: list[OverlaySymbol],
) -> dict[str, list[tuple[str, str, str]]]:
    """The index's name table plus the PR's definitions the index lacks — a
    qualified name the table already holds keeps the index's id, so a call
    to an existing function binds to the row the walk can continue from."""
    table = {k: list(v) for k, v in master.items()}
    for s in symbols:
        cands = table.setdefault(s.name, [])
        if not any(c[1] == s.qualified_name for c in cands):
            cands.append((s.symbol_id, s.qualified_name, s.kind))
    return table


def merge_edge_rows(
    master_rows: list[dict[str, Any]],
    overlay_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Index rows first, then the overlay's rows whose (from, to, path) the
    index does not already carry — a call site both saw counts once, the
    index's tier winning; a site the PR adds counts once, as `overlay`."""
    seen = {
        (str(r["from_qualified_name"]), str(r["to_qualified_name"]), str(r["path"]))
        for r in master_rows
    }
    out = list(master_rows)
    for r in overlay_rows:
        key = (str(r["from_qualified_name"]), str(r["to_qualified_name"]), str(r["path"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def parsable_paths(
    paths: list[str],
    prefixes: tuple[str, ...],
    hunks: dict[str, list[tuple[int, int]]],
) -> list[str]:
    """The changed paths worth parsing: post-image files (a path with a
    `+++` header — a deletion has none) under the indexed prefixes."""
    present = set(hunks)
    out = [p for p in paths if p in present and (not prefixes or p.startswith(prefixes))]
    return out[:MAX_FILES]


# ---- the load ------------------------------------------------------------------

# One overlay per what it depends on, so any of those moving misses at once:
#   ("<org>/<ns>@<mirror>", PR, PR head, target branch tip, indexed commit, state
#    generation, path scope, diff cut)
# The tip fixes the merge-base and so the diff; the indexed commit and the state generation
# (`CodeRepo.state_generation`, which moves when a reconcile or a compiler-tier apply
# rewrites the name table at the same commit) fix the name table that classifies the
# functions and binds the calls; the scope and the cut fix which files and how much of the
# diff is read. A posted post-image keys on
#   ("posted:<org>/<ns>", PR, content digest, head, base, indexed commit, state generation,
#    path scope, diff cut)
# An overlay whose indexed commit or state generation did not read is not kept; a mirror
# read whose indexed commit does not read is not placed (`history_bound.pull_tips`).
_CACHE: TtlCache[tuple[Any, ...], PrOverlay] = TtlCache(
    lambda: settings.code_pr_overlay_cache_ttl_s, name="code.pr_overlay", maxsize=_CACHE_MAX
)


def reset_cache_for_tests() -> None:
    _CACHE.clear()
    _RUNNING.clear()
    _FILE_FACTS.clear()
    _FILE_EDGES.clear()
    _NAMES.clear()


async def load_pr_overlay(
    repo: Any,
    org: str,
    ns: str,
    *,
    git_dir: str,
    pr_number: int,
    branch: str,
    path_prefixes: tuple[str, ...] = (),
    diff_max_bytes: int = MAX_DIFF_BYTES,
) -> PrOverlay:
    """The overlay of one PR from the mirror. A head the mirror lacks, a PR merged after
    the indexed head (`history_bound.pull_tips`: the same answer), or a range with no
    merge-base, returns an overlay whose `reason` says so and whose `ok` is False; a
    failed head, merge-base or diff read returns one whose `reason` is `error`
    (`LOAD_FAILED`), noted and not cached. A failed read of a changed file raises, and
    the caller answers `error` for it (`edges._pr_overlay`). Cached for
    `code_pr_overlay_cache_ttl_s` under everything the result depends on (`_CACHE`), so
    the brief's impact read parses once, unless it left changed files unreached. The
    branches of one repository share the mirror, so the key carries the namespace the
    overlay classifies against and the target branch's tip."""
    from server.code.app.index import gitrepo, history_bound

    ov = PrOverlay(pr_number=int(pr_number))
    if not git_dir:
        ov.reason = NO_REPO
        return ov
    try:
        head, tip, index_head = await history_bound.pull_tips(
            repo, org, ns, git_dir, branch, pr_number
        )
    except Exception as e:  # noqa: BLE001 — a head the mirror or the store cannot place is not read
        logger.warning("pr_overlay: head of PR %s not placed: %s", pr_number, e)
        degradations.partial("code_index", "pr_head_unread", e)
        ov.reason = LOAD_FAILED
        return ov
    if not head:
        ov.reason = HEAD_NOT_IN_MIRROR
        return ov
    ov.head_sha = head
    if not tip:  # the mirror lacks the branch
        ov.reason = NO_MERGE_BASE
        return ov
    generation = await _state_generation(repo, org, ns)
    key = (
        (
            f"{org}/{ns}@{git_dir}",
            int(pr_number),
            head,
            tip,
            index_head,
            generation,
            path_prefixes,
            diff_max_bytes,
        )
        if generation is not None
        else None
    )
    hit = _CACHE.get(key) if key else None
    if hit is not None:
        return hit
    try:
        base = await gitrepo.merge_base(git_dir, head, tip)
    except gitrepo.GitError as e:
        logger.info("pr_overlay: merge base of PR %s not read: %s", pr_number, e)
        degradations.partial("git_mirror", "merge_base_unread", e)
        ov.reason = LOAD_FAILED
        return ov
    if not base:
        ov.reason = NO_MERGE_BASE
        return ov
    ov.base_sha = base
    try:
        raw = await gitrepo.run(git_dir, "diff", "--no-renames", "-U0", base, head)
    except gitrepo.GitError as e:
        # no diff is no empty PR: off and not cached, so a later read reads it
        logger.info("pr_overlay: diff of PR %s failed: %s", pr_number, e)
        degradations.partial("git_mirror", "overlay_diff_unread", e)
        ov.reason = LOAD_FAILED
        return ov
    ov.diff, _ = cut_diff(raw, diff_max_bytes)
    ov.hunks = new_side_hunks(ov.diff)

    async def from_mirror(path: str) -> bytes | None:
        # a file over the cap raises BlobTooLarge, which `_capped_read` catches
        return await gitrepo.show_file(
            git_dir, head, path, max_bytes=settings.code_ingest_max_file_bytes
        )

    with degradations.unit():
        try:
            ov.changed_paths = await gitrepo.diff_name_only(git_dir, base, head)
        except gitrepo.GitError as e:
            # the hunks miss deleted, binary and cut files: noted, so the overlay is not cached
            degradations.partial("git_mirror", "overlay_paths_unread", e)
            ov.changed_paths = list(ov.hunks)
        await _parse_post_image(
            repo,
            org,
            ns,
            ov,
            read=from_mirror,
            path_prefixes=path_prefixes,
            table_at=_table_at(index_head, generation),
        )
        # the next request finishes a partial one, or one a failed read left smaller
        if key and not ov.unreached and degradations.keepable():
            _CACHE.put(key, ov)
    return ov


async def load_posted_overlay(
    repo: Any,
    org: str,
    ns: str,
    img: PostImage,
    *,
    path_prefixes: tuple[str, ...] = (),
    diff_max_bytes: int = MAX_DIFF_BYTES,
) -> PrOverlay:
    """The overlay of one PR from the post-image its caller sent: no git read.
    The sent files are the post-image; the diff's hunks classify `modified` and
    its paths add the deletions. Cached for `code_pr_overlay_cache_ttl_s` under the
    content's digest and the rest of what the result depends on (`_CACHE`), so the calls
    of one review parse once, unless it left changed files unreached. Never raises."""
    digest = img.digest()
    index_head = await _index_head(repo, org, ns)
    generation = await _state_generation(repo, org, ns)
    key = (
        (
            f"{POSTED_PREFIX}{org}/{ns}",
            int(img.pr_number),
            digest,
            img.head_sha,
            img.base_sha,
            index_head,
            generation,
            path_prefixes,
            diff_max_bytes,
        )
        if index_head is not None and generation is not None
        else None
    )
    hit = _CACHE.get(key) if key else None
    if hit is not None:
        return hit
    ov = PrOverlay(
        pr_number=int(img.pr_number),
        head_sha=img.head_sha or f"{POSTED_PREFIX}{digest[:12]}",
        base_sha=img.base_sha,
    )
    ov.diff, _ = cut_diff(img.diff, diff_max_bytes)
    ov.hunks = new_side_hunks(ov.diff)
    for path in img.files:
        ov.hunks.setdefault(path, [])  # a sent file is a post-image, in the diff or not
    ov.changed_paths = list(dict.fromkeys([*img.files, *diff_paths(ov.diff)]))

    async def from_request(path: str) -> bytes | None:
        text = img.files.get(path)
        return None if text is None else text.encode()

    with degradations.unit():
        await _parse_post_image(
            repo,
            org,
            ns,
            ov,
            read=from_request,
            path_prefixes=path_prefixes,
            table_at=_table_at(index_head, generation),
        )
        if key and not ov.unreached and degradations.keepable():
            _CACHE.put(key, ov)
    return ov


class _Facts(NamedTuple):
    symbols: tuple[Any, ...]
    names: frozenset[str]  # the names it defines or calls
    timed_out: bool  # its parse ran past its limits
    degraded: bool = False  # its parse failed or ran past its limits: `symbols` is not all
    calls_failed: bool = False  # its calls could not be listed: it binds fewer edges


# Per file, so a push that changes one file of a PR re-parses that file alone, for
# `code_pr_overlay_file_ttl_s`: a parse that raised or ran past its limits too, which the
# same content does again. Only small results are kept (a parsed file holds its tree and
# source).
# (path, content digest) -> its facts.
_FILE_FACTS: TtlCache[tuple[str, str], _Facts] = TtlCache(
    lambda: settings.code_pr_overlay_file_ttl_s, name="code.pr_file_facts", maxsize=512
)


# (path, content digest, digest of the name-table rows its names bind to) -> (edges,
# whether their extraction raised, which the same file and rows do again).
_FILE_EDGES: TtlCache[tuple[str, str, str], tuple[tuple[OverlayEdge, ...], bool]] = TtlCache(
    lambda: settings.code_pr_overlay_file_ttl_s, name="code.pr_file_edges", maxsize=512
)
# (org, ns, (index head, state generation), name) -> the index's definitions of that name.
_NAMES: TtlCache[tuple[str, str, tuple[str, int], str], tuple[tuple[str, str, str], ...]] = (
    TtlCache(
        lambda: settings.code_pr_overlay_file_ttl_s, name="code.index_definitions", maxsize=200_000
    )
)
# (org, ns) -> (cache key, future) of the one overlay parse in progress for it in this
# server process (each web worker, `LOOM_WEB_WORKERS`, has its own)
_RUNNING: dict[tuple[str, str], tuple[Any, asyncio.Future[Any]]] = {}
# Overlay parses run here, not in the default executor, so they never hold back other
# threaded work; one thread, since parses run one at a time per process (`bounded_parse`):
# a queued job checks whether it is too late when it can start
_PARSE_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-overlay-parse")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _binding_digest(names: frozenset[str], table: dict[str, list[tuple[str, str, str]]]) -> str:
    """What a file's edges depend on besides its text: the rows its names bind to
    (the index's and the PR's own definitions)."""
    h = hashlib.sha256()
    for n in sorted(names):
        for c in sorted(table.get(n) or ()):
            h.update("\0".join((n, *c)).encode() + b"\n")
    return h.hexdigest()


async def _in_turn[T](
    scope: tuple[str, str],
    key: Any,
    deadline: float,
    store: Callable[[T], None],
    fn: Callable[..., T | None],
    *args: Any,
) -> T | None:
    """`fn(*args)` on the parse pool, `store`d when it finishes with a result; None when
    `deadline` passes before it can start, a parse deadline after that before it ends, or
    `fn` returns None, which is not stored. Parsing is CPU work: one overlay parse runs at
    a time per namespace in this process (`scope`; every parse also waits for the others
    across the process, `bounded_parse`), the event loop runs at each of the parser's
    reads, and a request asking for the key already running awaits that one."""
    while (current := _RUNNING.get(scope)) is not None and current[0] != key:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        await asyncio.wait({current[1]}, timeout=left)
    if current is not None:
        task = current[1]
    else:
        if time.monotonic() > deadline:
            return None
        # a request waits for its parse until one parse deadline after its own; a job the
        # full pool starts later than that is dropped unrun, also for a later request
        # that joined it (that file then counts as not reached for both)
        late = deadline + settings.code_parse_timeout_s
        context = contextvars.copy_context()

        def call() -> T | None:
            return None if time.monotonic() > late else context.run(fn, *args)

        task = asyncio.get_running_loop().run_in_executor(_PARSE_POOL, call)
        _RUNNING[scope] = (key, task)

        def finished(t: asyncio.Future[Any]) -> None:
            _RUNNING.pop(scope, None)
            if not t.cancelled() and t.exception() is None and t.result() is not None:
                store(t.result())  # kept even when every request waiting on it went away

        task.add_done_callback(finished)
    wait = max(0.0, deadline + settings.code_parse_timeout_s - time.monotonic())
    done, _ = await asyncio.wait({task}, timeout=wait)
    return cast("T", task.result()) if done else None


async def _file_facts(
    scope: tuple[str, str], path: str, source: bytes, digest: str, deadline: float
) -> tuple[Any, _Facts] | None:
    """(parsed file or None when cached, facts) of one post-image file; None when it is
    not cached and `deadline` passes before its parse can start, its parse has not ended
    one parse deadline after it, or its parse could not run here, which a later read may
    change and none of which is kept. A parse that raised or ran past its limits is kept:
    the same content does so again."""
    key = (path, digest)
    hit = _FILE_FACTS.get(key)
    if hit is not None:
        return None, hit

    def keep(result: tuple[Any, _Facts]) -> None:
        _FILE_FACTS.put(key, result[1])

    return await _in_turn(
        scope,
        key,
        deadline,
        keep,
        _parsed_facts,
        path,
        source,
    )


async def parse_symbols(
    org: str, ns: str, path: str, source: bytes, deadline: float
) -> tuple[tuple[Any, ...], bool] | None:
    """(the symbols of one file as the ingest parses it, whether that parse raised or ran
    past its limits, which the same source does again), on the overlay's parse pool in the
    namespace's turn and through its per-file cache (`_file_facts`); None when `deadline`
    passes before the parse starts or one parse deadline after it, or the parse could not
    run here, which a later read may change."""
    got = await _file_facts((org, ns), path, source, _digest(source), deadline)
    return None if got is None else (got[1].symbols, got[1].degraded)


def _parsed_facts(path: str, source: bytes) -> tuple[Any, _Facts] | None:
    """(the parse, its facts) of one file; None when the parse could not run here."""
    from server.code.app.index.ingest_parse import parse_timed_out, parse_with_outcome
    from server.code.domain.extract.edges_treesitter import collect_call_names

    pf, err, ran = parse_with_outcome(path, source)
    if not ran:
        return None
    timed_out = parse_timed_out(err)
    if pf is None or not pf.symbols:
        return None, _Facts((), frozenset(), timed_out, bool(err))
    names = {s.name for s in pf.symbols if s.kind in ("function", "method")}
    calls_failed = False
    try:
        names |= collect_call_names(pf)
    except Exception as e:  # noqa: BLE001 — a file whose calls cannot be listed binds nothing
        logger.debug("pr_overlay: call names of %s failed: %s", path, e)
        calls_failed = True
    return pf, _Facts(tuple(pf.symbols), frozenset(names), timed_out, bool(err), calls_failed)


def _parsed_edges(
    path: str, source: bytes, table: dict[str, list[tuple[str, str, str]]]
) -> tuple[tuple[OverlayEdge, ...], bool] | None:
    """`_file_edges` of a file this request holds no parse of, whose cached facts hold
    symbols: the same content parsed within its limits, so a parse of it that fails now
    (past its limits, raised, or could not run) is the machine's, not the file's, and
    None, which a later read may change."""
    from server.code.app.index.ingest_parse import parse_for_ingest

    pf, err = parse_for_ingest(path, source)
    return None if err or pf is None else _file_edges(pf, path, source, table)


def _file_edges(
    pf: Any, path: str, source: bytes, table: dict[str, list[tuple[str, str, str]]]
) -> tuple[tuple[OverlayEdge, ...], bool]:
    """(the calls and inherits edges of one post-image file, from its parse `pf`; whether
    their extraction raised)."""
    from server.code.domain.extract.edges_treesitter import extract_edges_and_misses

    try:
        edges, _misses = extract_edges_and_misses(pf, table, None)
    except Exception as e:  # noqa: BLE001 — per file, never the overlay
        logger.debug("pr_overlay: edges of %s failed: %s", path, e)
        return (), True
    found = tuple(
        OverlayEdge(
            edge_kind=ed.edge_kind,
            from_symbol_id=ed.from_symbol_id,
            to_symbol_id=ed.to_symbol_id,
            from_qualified_name=ed.from_qualified_name,
            to_qualified_name=ed.to_qualified_name,
            path=ed.path,
            line=int(ed.line),
            confidence=float(ed.confidence),
        )
        for ed in edges
        if ed.edge_kind in ("calls", "inherits")
    )
    return found, False


async def _parse_post_image(
    repo: Any,
    org: str,
    ns: str,
    ov: PrOverlay,
    *,
    read: Callable[[str], Awaitable[bytes | None]],
    path_prefixes: tuple[str, ...],
    table_at: tuple[str, int] | None,
) -> None:
    """Parse the post-image into `ov`, classifying and binding against the name table
    `table_at` names (`_table_at`; None: its answers are read, not kept). An overlay starts
    no parse once `code_pr_overlay_parse_window_s` have passed since it began. A file over
    `code_ingest_max_file_bytes` is not parsed, as the ingest parses none; the note counts
    it when a brief would place its added lines (`diff.new_side_paths`)."""
    paths = parsable_paths(ov.changed_paths, path_prefixes, ov.hunks)
    if not paths:
        return
    # path -> (source, digest, parsed file this request already holds, symbols, names)
    files: dict[str, tuple[bytes, str, Any, tuple[Any, ...], frozenset[str]]] = {}
    names: set[str] = set()
    deadline = time.monotonic() + settings.code_pr_overlay_parse_window_s
    timed_out = failed = 0
    over_cap_paths: set[str] = set()
    calls_failed: set[str] = set()  # the files whose calls or edges could not be extracted
    for p in paths:
        # adds p to over_cap_paths when it is over the cap (a tuple result would push this
        # function past the statement limit)
        source = await _capped_read(read, p, over_cap_paths)
        if source is None:
            continue
        digest = _digest(source)
        got = await _file_facts((org, ns), p, source, digest, deadline)
        if got is None:
            ov.unreached += 1
            continue
        pf, (symbols, file_names, file_timed_out, degraded, file_calls_failed) = got
        timed_out += file_timed_out
        failed += degraded and not file_timed_out
        if not degraded:
            ov.parsed.append(p)
        if file_calls_failed:
            calls_failed.add(p)
        if not symbols:
            continue
        files[p] = (source, digest, pf, symbols, file_names)
        names |= file_names
    if not files:
        _note_left_out(ov, timed_out, failed, len(calls_failed), over_cap_paths)
        return
    # one name-keyed read serves both questions: which post-image functions
    # the index already defines (classification) and what the files' call
    # sites may bind to (edges)
    master_table = await _name_table(
        repo, org, ns, sorted(names), pr_number=ov.pr_number, table_at=table_at
    )
    indexed = {c[1] for cands in master_table.values() for c in cands}
    for p, (_, _, _, symbols, _) in files.items():
        ov.symbols.extend(classify_symbols(list(symbols), indexed, ov.hunks.get(p, [])))
    table = merge_name_table(master_table, ov.symbols)
    for p, (source, digest, pf, _, file_names) in files.items():
        key = (p, digest, _binding_digest(file_names, table))
        edges = _FILE_EDGES.get(key)
        if edges is None and pf is not None:
            # binding the tree in hand is no parse: in a thread, outside the turn
            edges = await asyncio.to_thread(_file_edges, pf, p, source, table)
            _FILE_EDGES.put(key, edges)
        elif edges is None:
            edges = await _in_turn(
                (org, ns),
                key,
                deadline,
                functools.partial(_FILE_EDGES.put, key),
                _parsed_edges,
                p,
                source,
                table,
            )
            if edges is None:
                ov.unreached += 1
                continue
        found, edges_failed = edges
        if edges_failed:
            calls_failed.add(p)
        ov.edges.extend(found)
    _note_left_out(ov, timed_out, failed, len(calls_failed), over_cap_paths)


async def _capped_read(
    read: Callable[[str], Awaitable[bytes | None]], path: str, over_cap: set[str]
) -> bytes | None:
    """The post-image of `path`, or None when there is none or it is over
    `code_ingest_max_file_bytes` (0: no cap), which adds `path` to `over_cap`. A mirror read
    raises BlobTooLarge for such a file; a posted one is measured here."""
    from server.code.app.index import gitrepo

    cap = settings.code_ingest_max_file_bytes
    try:
        source = await read(path)
        over = source is not None and bool(cap) and len(source) > cap
    except gitrepo.BlobTooLarge:
        source, over = None, True
    if over:
        over_cap.add(path)
        return None
    return source


def _note_left_out(
    ov: PrOverlay, timed_out: int, failed: int, calls_failed: int, over_cap: set[str]
) -> None:
    """`ov.note`: what the overlay left out. A file over the size cap, a parse past its
    limits or one that raised, and calls the extractor could not list, fail the same way for
    the same content: an overlay with only those is cached with this note, and `degraded`
    does not list them. A file not reached keeps the overlay out of the cache
    (`load_pr_overlay`)."""
    from server.code.app.symbol.diff import _parse_unified_diff_full, new_side_paths

    parts = []
    # the files whose added lines a brief would place (`impact._new_side`)
    placed = new_side_paths(_parse_unified_diff_full(ov.diff)[2]) if over_cap else []
    oversized = len(over_cap.intersection(placed))
    if oversized:
        parts.append(f"{oversized} changed file(s) over code_ingest_max_file_bytes, not parsed")
    if timed_out:
        parts.append(f"{timed_out} changed file(s) whose parse ran past its limits")
    if failed:
        parts.append(f"{failed} changed file(s) whose parse failed")
    if calls_failed:
        parts.append(f"{calls_failed} changed file(s) whose calls could not be extracted")
    if ov.unreached:
        parts.append(
            f"{ov.unreached} changed file(s) {NOT_REACHED}: the request's parse time was spent"
            " or a parse could not run"
        )
    ov.note = "; ".join(parts)


async def _name_table(
    repo: Any,
    org: str,
    ns: str,
    names: list[str],
    *,
    pr_number: int,
    table_at: tuple[str, int] | None,
) -> dict[str, list[tuple[str, str, str]]]:
    """`CodeRepo.name_candidates` over `names` in chunks (bare name →
    [(symbol_id, qualified_name, kind)], repo-wide, both tiers); a failed
    chunk contributes nothing — the PR's own definitions still bind. Each
    name's answer is kept per `table_at`, so a later review of the same PR
    reads only the names it has not asked about of this name table."""
    names = names[:MAX_NAMES]
    table: dict[str, list[tuple[str, str, str]]] = {}
    missing: list[str] = []
    for n in names:
        hit = _NAMES.get((org, ns, table_at, n)) if table_at else None
        if hit is None:
            missing.append(n)
        elif hit:
            table[n] = list(hit)
    for i in range(0, len(missing), NAME_CHUNK):
        chunk = missing[i : i + NAME_CHUNK]
        try:
            got = await repo.name_candidates(org, ns, chunk)
        except Exception as e:  # noqa: BLE001 — a failed chunk adds nothing; the PR's own names still bind
            logger.info("pr_overlay: name table read failed for PR %s: %s", pr_number, e)
            degradations.partial("code_index", "overlay_names_unread", e)
            continue
        for n in chunk:
            rows = list(got.get(n) or [])
            if rows:
                table.setdefault(n, []).extend(rows)
            if table_at:
                _NAMES.put((org, ns, table_at, n), tuple(rows))
    return table


async def _index_head(repo: Any, org: str, ns: str) -> str | None:
    """The indexed commit the name answers and the overlay are kept under: '' when the
    namespace indexes nothing (the names are read, not kept), None when the head does not
    read (nothing is kept)."""
    try:
        return str(await repo.get_state(org, ns, "git_head") or "")
    except Exception:  # noqa: BLE001 — unknown head: read the names, keep nothing
        return None


async def _state_generation(repo: Any, org: str, ns: str) -> int | None:
    """The namespace's state generation (`CodeRepo.state_generation`), read before the
    name table so the answers kept under it are at least that new; None when it does not
    read (nothing is kept)."""
    try:
        return int(await repo.state_generation(org, ns))
    except Exception:  # noqa: BLE001 — unknown generation: read the names, keep nothing
        return None


def _table_at(index_head: str | None, generation: int | None) -> tuple[str, int] | None:
    """The name table the answers are kept under: the indexed commit and the state
    generation. None when the namespace indexes nothing or either did not read."""
    return (index_head, generation) if index_head and generation is not None else None


async def overlay_for_namespace(repo: Any, org: str, ns: str, pr_number: int) -> PrOverlay:
    """The overlay through the namespace's repo entry (mirror, branch,
    indexed prefixes): the request's posted post-image when it sent one, else
    the mirror's. `no_repo_entry` when the namespace has none, `no_git_mirror: …`
    (`mirrors.history_dir`) on a host without the mirror the caller sent nothing to."""
    from server.code.domain.index.repos import repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    if cfg is None:
        return PrOverlay(pr_number=int(pr_number), reason=NO_REPO)
    img = posted(pr_number)
    if img is not None:
        return await load_posted_overlay(repo, org, ns, img, path_prefixes=tuple(cfg.path_prefixes))
    from server.code.app.index.mirrors import history_dir

    git_dir, gap = await history_dir(cfg)
    if gap:
        return PrOverlay(pr_number=int(pr_number), reason=gap)
    return await load_pr_overlay(
        repo,
        org,
        ns,
        git_dir=git_dir,
        pr_number=pr_number,
        branch=cfg.git_branch,
        path_prefixes=tuple(cfg.path_prefixes),
    )


class PrTips(NamedTuple):
    """An open PR's head on the mirror and its merge base with the indexed branch's tip:
    the range `load_pr_overlay` reads."""

    head_sha: str
    base_sha: str  # '' when the mirror lacks the branch or the histories are unrelated


async def open_pr_tips(cfg: Any, pr_number: int) -> PrTips | None:
    """`PrTips` of PR `pr_number` from the namespace's mirror as it stands: two git reads,
    no clone, fetch or overlay build, so a caller can key a result on the PR's range
    before it loads the overlay. None without a mirror here, without the PR's head ref,
    or when git fails: the overlay's own load answers then."""
    from server.code.app.index import gitrepo
    from server.code.app.index.mirrors import history_dir

    git_dir, gap = await history_dir(cfg, clone=False)
    if gap:
        return None
    pull, branch = gitrepo.pull_head_ref(pr_number), f"refs/heads/{cfg.git_branch}"
    try:
        tips = await gitrepo.ref_tips(git_dir, pull, branch)
        head, tip = tips.get(pull, ""), tips.get(branch, "")
        base = await gitrepo.merge_base(git_dir, head, tip) if head and tip else ""
    except gitrepo.GitError as e:
        logger.info("pr_overlay: tips of PR %s not read: %s", pr_number, e)
        return None
    return PrTips(head, base) if head else None


__all__ = [
    "HEAD_MOVED",
    "HEAD_NOT_IN_MIRROR",
    "LOAD_FAILED",
    "NO_GIT_MIRROR",
    "NO_MERGE_BASE",
    "NOT_REACHED",
    "NO_REPO",
    "OVERLAY_TIER",
    "POSTED_PREFIX",
    "OverlayEdge",
    "OverlaySymbol",
    "PostImage",
    "PrOverlay",
    "PrTips",
    "classify_symbols",
    "cut_diff",
    "diff_paths",
    "load_posted_overlay",
    "load_pr_overlay",
    "merge_edge_rows",
    "merge_name_table",
    "new_side_hunks",
    "open_pr_tips",
    "overlay_for_namespace",
    "overlay_off",
    "parsable_paths",
    "parse_symbols",
    "post_image_of",
    "posted",
    "reads_post_image",
    "reset_cache_for_tests",
]
