"""The follow leg of the `code_doc_anchors` worker: each trunk with work, oldest lag first,
under its repository lease. A trunk advances to its indexed head only once the gate lets
it (`anchor_check.gate`); the follow runs first, then owed baselines and the catch-up in
the repository's slice, then globs and never-resolved names. Every write goes through
`mark_writes.for_each_claimed_wave`, under the documents' claims.

A repository is visited when its head moved, a write stamped it since its last scan, its
last scan is older than RESCAN_S while it holds anchors, a busy document waits on its
retry cursor, a pending sweep is due, a slice left a backlog, or its open marks' flags
follow another `body_marks` option than the one it has held for BODY_MARKS_SETTLE_S; the
pass writes the details that changed in one insert.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import batched, groupby
from operator import itemgetter
from typing import Any

from server.code.app import anchor_follow
from server.code.app import memory_links as code
from server.code.app.anchor_reads import Cursor, RepoReads
from server.code.app.index import shards
from server.code.app.index.gitrepo import CommitRef
from server.code.domain import anchor_globs
from server.code.domain.anchor import Definition, bare_name, resolve
from server.code.domain.declaration import CONTAINER_KINDS, fingerprint_version
from server.code.domain.index import repo_documents
from server.code.domain.index.repos import derived_once, registry_unread, repo_for_namespace
from server.code.domain.index.state import StateEntry
from server.core import leases, org_registry
from server.core.background import bounded_gather
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now, naive_utc_now_ms
from server.core.errors import caller_text
from server.knowledge.app import anchor_baselines, mark_writes
from server.knowledge.app.anchor_subject import MIRROR_LIMITS, DocumentAnchors, Edit
from server.knowledge.domain import anchor_check, anchor_grammar, hidden_text
from server.knowledge.domain.anchor_check import (
    CHECKED_MARK,
    CURSOR_NS,
    PASS_KEY,
    PassDetail,
    pass_details,
)
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, tombstones, version_after
from server.knowledge.domain.marks import WORKER_ACTOR, iso, parsed_at
from server.knowledge.domain.sections import from_record
from server.knowledge.store import document_anchors, document_marks, document_parses, documents
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# one pass checks a repository at a time
LEASE_TTL_S = 900  # not a setting: the takeover wait once a holder dies; a pass renews its lease
DIRTY_GRACE_S = 120  # not a setting: a clock margin, how far a write's version may trail the probe
# uncovered rows a pass rechecks per repository
CATCH_UP_BATCH = 1_000  # not a setting: bounds one catch-up; the next pass takes the rest
REPO_SLICE_S = 20  # not a setting: seconds a repository's baselines and catch-up may take
# how often automatic pending names are expired
PENDING_SWEEP_S = 86_400  # not a setting: the expiry it brings is counted in whole days
# a repository holding anchors is scanned at least this often
RESCAN_S = 3_600  # not a setting: the backstop of the scans a moved head or a write's stamp brings
# a process may still write marks under the previous `body_marks` option, read from its
# cache, this long after the option changed (DIRTY_GRACE_S for a replica behind)
BODY_MARKS_SETTLE_S = mark_writes.BODY_MARKS_TTL_S + DIRTY_GRACE_S
REPOSITORY_ROWS_MAX = 200  # not a setting: bounds the repositories one `workers.status` lists
_STATE_KEYS = (
    "git_head",
    CHECKED_MARK,
    PASS_KEY,
    repo_documents.STATE_KEY,
    repo_documents.HEAD_KEY,
)


@dataclass
class AnchorPassResult:
    repositories: int = 0  # repositories visited
    rechecked: int = 0
    wide_ranges: int = 0
    raised: int = 0  # part entries opened
    advanced: int = 0  # open parts that took a new state or commit
    returned: int = 0
    baselined: int = 0
    baselined_at_head: int = 0  # baselines taken at the head: their commit left the mirror
    resolved: int = 0  # never-resolved names that resolved
    expired: int = 0  # automatic pending names dropped
    busy: int = 0  # documents left to the next pass (claim held)
    reparsed: int = 0  # reconcile: documents re-parsed
    gone: int = 0  # reconcile: documents found deleted, their marks closed
    cleared: int = 0  # parts the reconcile closed
    links_checked: int = 0  # links leg: live edges read
    links_changed: int = 0  # links leg: pages whose edges or source mark it wrote
    source_parts_raised: int = 0  # links leg: source parts raised or advanced
    links_busy: int = 0  # links leg: pages another holder kept, queued for the reconcile
    replaced_closed: int = 0  # mark parts closed `replaced`
    links_cycles: int = 0  # links leg: full cycles over every org's edges finished
    decision_parts_closed: int = 0  # settle focus items: decision parts closed
    errors: list[str] = field(default_factory=list)
    # repositories left alone because this host has no mirror of them, each with why
    skipped: list[str] = field(default_factory=list)

    def skip(self, leg: str, why: str) -> None:
        """A repository not followed because this host has no mirror of it: named once in
        the pass's outcome and the log, and no failure of the pass."""
        entry = f"{leg}: {why}"
        if entry not in self.skipped:
            self.skipped.append(entry)
            log.info("document anchors: %s skipped: %s", leg, why)

    def failed(self, error: str, e: BaseException, leg: str) -> None:
        """A repository, org or document that raised: `error` joins the errors and `e` is
        noted on the worker's pass under `leg`, so the pass counts as partial."""
        self.errors.append(error)
        pass_context.note_failure(e, leg)

    def add(self, other: AnchorPassResult) -> None:
        """Count `other` (one repository's) into this pass's result."""
        for k, v in vars(other).items():
            setattr(self, k, getattr(self, k) + v)

    def as_dict(self) -> dict[str, Any]:
        counts = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        return counts | {"skipped": self.skipped[:5], "errors": len(self.errors)}


def lease_name(org: str, cns: str) -> str:
    return f"doc-anchors:{org}:{cns}"


def _gate_cursor(org: str, cns: str) -> Cursor[dict[str, str]]:
    """When the documents clause first held the repository's gate."""
    return Cursor(f"gate/{org}/{cns}", {}, namespace=CURSOR_NS)


@dataclass(frozen=True)
class _Work:
    """What a pass read of every trunk: the stored details and when each was scanned."""

    details: dict[tuple[str, str], PassDetail]
    written: dict[tuple[str, str], StateEntry]
    heads: dict[tuple[str, str], StateEntry]
    documents: dict[tuple[str, str], StateEntry]  # the repo_documents options
    now_ns: int

    def detail(self, key: tuple[str, str]) -> PassDetail:
        return self.details.get(key, PassDetail.EMPTY)

    def body_marks_due(self, key: tuple[str, str]) -> repo_documents.BodyMarks | None:
        """The `body_marks` option the repository's open marks are reflagged to: its own,
        when they follow another and it was set at least BODY_MARKS_SETTLE_S ago, so no
        mark is written under the one before after the reflag; else None."""
        entry = self.documents.get(key, {})
        wanted = _body_marks(repo_documents.parse(entry.get("detail")))
        settled_ns = self.now_ns - BODY_MARKS_SETTLE_S * 1_000_000_000
        settled = int(entry.get("version", 0)) <= settled_ns
        return wanted if settled and wanted != _applied(self.detail(key)) else None

    def dirty(self, key: tuple[str, str]) -> bool:
        """A write stamped the repository since its last scan, or its last scan is older
        than RESCAN_S while it holds anchors."""
        d = self.detail(key)
        stamped = int(self.written.get(key, {}).get("version", 0)) > d.scanned_until_ns
        stale = d.anchored and d.scanned_until_ns < self.now_ns - RESCAN_S * 1_000_000_000
        return stamped or stale


async def _work(pairs: Sequence[tuple[str, str]] | None = None) -> _Work:
    """The pass details, write stamps, indexed heads and documents options of every
    trunk, or of `pairs`."""
    keys = [PASS_KEY, mark_writes.WRITTEN_KEY, "git_head", repo_documents.STATE_KEY]
    rows, now_ns = await code.state_rows_for_keys(keys, pairs=pairs)
    return _Work(
        pass_details(rows[PASS_KEY]),
        rows[mark_writes.WRITTEN_KEY],
        rows["git_head"],
        rows[repo_documents.STATE_KEY],
        now_ns,
    )


def _body_marks(options: repo_documents.Options | None) -> repo_documents.BodyMarks:
    return options.body_marks if options is not None else repo_documents.BODY_MARKS_DEFAULT


def _applied(d: PassDetail) -> str:
    """The option the repository's open marks' flags follow: the default until a refresh
    stored another."""
    return d.body_marks or repo_documents.BODY_MARKS_DEFAULT


def _sweep_due(d: PassDetail, now: datetime) -> bool:
    if not d.anchored:
        return False
    if not d.pending_swept_at:
        return True
    return (now - parsed_at(d.pending_swept_at)).total_seconds() >= PENDING_SWEEP_S


async def follow_all(result: AnchorPassResult, *, until: float) -> None:
    """Follow every trunk with work, oldest unchecked head first, at most
    `code_doc_anchors_follow_concurrency` at once, until `until` (time.monotonic()). A
    repository that fails keeps its last detail with the failure counted; the details
    that changed are written together."""
    if registry_unread():
        return
    refused = await org_registry.work_refused()
    if refused is None:
        return
    trunks = code.followed_trunks()
    moved = set(await code.unchecked_heads(mark=CHECKED_MARK)) & trunks
    work = await _work()
    retries = await code.worker_cursors("retry/", namespace=CURSOR_NS)
    now = naive_utc_now()
    wanted = moved | {
        k
        for k in trunks
        if work.dirty(k)
        or work.detail(k).backlog
        or f"retry/{k[0]}/{k[1]}" in retries
        or _sweep_due(work.detail(k), now)
        or work.body_marks_due(k) is not None
    }

    def order(k: tuple[str, str]) -> tuple[int, str]:
        head = int(work.heads.get(k, {}).get("version", 0)) if k in moved else work.now_ns
        return head, work.detail(k).behind_since or "~"

    # A workers pod in Postgres mode follows the repositories whose mirrors its shard holds.
    repos = await shards.owned_namespaces(sorted(wanted, key=order))
    states = await code.index_states(repos, _STATE_KEYS)
    changed: dict[tuple[str, str], PassDetail] = {}

    async def one(org: str, cns: str) -> None:
        if time.monotonic() >= until or not org_registry.takes_work(org, refused):
            return
        before = work.detail((org, cns))
        try:
            async with asyncio.timeout(max(0.0, until - time.monotonic())):
                d = await _repository(org, cns, states.get((org, cns), {}), work, result, until)
        except TimeoutError:
            return  # resumes from its cursors
        except Exception as e:  # noqa: BLE001 — one repository's failure never stops the pass or loses the others' details
            log.warning("document anchors: %s/%s failed: %s: %s", org, cns, type(e).__name__, e)
            # `workers.status` answers the detail: the error's kind, its text logged above.
            shown = caller_text(e)
            result.failed(f"anchors {org}/{cns}: {shown}", e, f"{cns}:anchors")
            d = before.failed(shown, at=naive_utc_now())
        if d is not None and d.differs_beyond_at(before):
            changed[(org, cns)] = d

    await bounded_gather(
        int(settings.code_doc_anchors_follow_concurrency),
        [one(o, c) for o, c in repos],
        return_exceptions=True,
    )
    if changed:
        await code.write_states(PASS_KEY, {k: (d.outcome, d.to_json()) for k, d in changed.items()})


async def follow_repository(org: str, cns: str) -> AnchorPassResult | None:
    """Follow one trunk now, for the caller that moved its head: the follow leg's work for
    that repository. None when the worker is off or the trunk holds no anchor. LeaseBusy
    while another pass follows it."""
    if not settings.code_doc_anchors_enabled or not await document_anchors.holds_live(org, cns):
        return None
    result = AnchorPassResult()
    with derived_once():
        work = await _work([(org, cns)])
        states = await code.index_states([(org, cns)], _STATE_KEYS)
        d = await _repository(
            org, cns, states.get((org, cns), {}), work, result, float("inf"), raise_busy=True
        )
    if d is not None and d.differs_beyond_at(work.detail((org, cns))):
        await code.write_states(PASS_KEY, {(org, cns): (d.outcome, d.to_json())})
    return result


async def _repository(
    org: str,
    cns: str,
    state: Mapping[str, StateEntry],
    work: _Work,
    result: AnchorPassResult,
    until: float,
    *,
    raise_busy: bool = False,
) -> PassDetail | None:
    """One repository's pass under its lease, and the detail it leaves; None when another
    pass holds the lease (`raise_busy` lets LeaseBusy through to the caller). What
    it counted joins `result` also when it fails."""
    detail = work.detail((org, cns))
    gap = await code.mirror_gap(org, cns)
    if gap:
        result.skip(f"anchors {org}/{cns}", gap)
        return replace(
            detail,
            outcome="skipped",
            skipped_reason=gap,
            error="",
            failures=0,
            at=iso(naive_utc_now()),
        )
    own = AnchorPassResult(repositories=1)
    try:
        with sequential_reads():
            async with leases.cluster_lease(lease_name(org, cns), ttl_s=LEASE_TTL_S, wait_s=0):
                return await _under_lease(org, cns, state, work, own, until)
    except leases.LeaseBusy:
        if raise_busy:
            raise
        return None
    finally:
        result.add(own)


@dataclass
class _Pass:
    """One repository's pass: its subject, reads and what it did."""

    org: str
    cns: str
    subject: DocumentAnchors
    files: RepoReads
    head: str
    checked: str
    gate: anchor_check.Gate
    result: AnchorPassResult  # this repository's
    before: PassDetail


async def _under_lease(
    org: str,
    cns: str,
    state: Mapping[str, StateEntry],
    work: _Work,
    result: AnchorPassResult,
    until: float,
) -> PassDetail:
    detail = work.detail((org, cns))
    head = str(state.get("git_head", {}).get("value", ""))
    checked = str(state.get(CHECKED_MARK, {}).get("value", ""))
    files = RepoReads(org, cns, limits=MIRROR_LIMITS, label="document anchors")
    options = repo_documents.parse(state.get(repo_documents.STATE_KEY, {}).get("detail"))
    g = await _gate(org, cns, state, options, head, checked, files)
    target = head if g.advance else checked
    cfg = repo_for_namespace(org, cns)
    repo_id = repo_documents.repo_id(cfg.git_remote, cfg.repo) if cfg else ""
    subject = DocumentAnchors(
        org,
        cns,
        files,
        result,
        head=target,
        repo_id=repo_id,
    )
    p = _Pass(org, cns, subject, files, head, checked, g, result, detail)
    if g.advance:  # follow first: owed rows are left out until their baselines are taken
        subject.lag_from = state.get("git_head", {}).get("updated_at")
        await anchor_follow.follow_to(subject, org, cns, checked, head, files, result)
        subject.lag_from = None
    if target:
        await anchor_follow.retry_unparsed(subject, org, cns, target, files, result)
        await subject.retry_busy(target)
    dirty = work.dirty((org, cns)) or detail.backlog
    dirty = dirty or detail.fingerprint_version != fingerprint_version()
    backlog = False
    if dirty or g.advance:
        backlog = await _baselines_and_catch_up(p, target, until)
    if g.advance:
        await _globs(p, checked, head)
    now = naive_utc_now()
    swept = detail.pending_swept_at
    if target and (dirty or g.advance or _sweep_due(detail, now)):
        await _pending(p, target, now)
        swept = iso(now)
    body_marks = detail.body_marks
    due = work.body_marks_due((org, cns))
    if due is not None and await body_marks_refresh(org, repo_id, due):
        body_marks = due  # kept while a document stays busy: the next pass retries
    result.wide_ranges += files.wide_ranges
    anchored = await document_anchors.holds_live(org, cns)
    return _detail(
        p,
        backlog=backlog,
        swept=swept,
        body_marks=body_marks,
        anchored=anchored,
        now_ns=work.now_ns,
        now=now,
    )


async def body_marks_refresh(org: str, repo_id: str, body_marks: repo_documents.BodyMarks) -> bool:
    """Rewrite the flags of the repository's open code marks to follow `body_marks`,
    under their documents' claims: the keys are read without them, a page at a time, and
    each wave reads its open marks again under them, so a mark closed in between is
    never written open. False when a document stayed busy."""

    async def plan(wave: list[mark_writes.DocKey]) -> mark_writes.WavePlan:
        rows = [
            r
            for r in await document_marks.open_rows_of_documents(org, wave)
            if r["cause"] == "code" and repo_id in r["repo_ids"]
        ]
        repos = {rid for r in rows for rid in r["repo_ids"]}
        options = {**await mark_writes.body_marks_of(org, repos), repo_id: body_marks}
        writes = mark_writes.MarkWrites()
        for r in rows:
            identity = document_marks.identity_of(r)
            writes.reflag(org, identity, r, actor=WORKER_ACTOR, body_marks=options)
        return mark_writes.WavePlan(marks=writes)

    busy = False
    async for keys in document_marks.open_key_pages(org, repo_id):
        busy |= bool(await mark_writes.for_each_claimed_wave(org, keys, plan))
    return not busy


async def _gate(
    org: str,
    cns: str,
    state: Mapping[str, StateEntry],
    options: repo_documents.Options | None,
    head: str,
    checked: str,
    files: RepoReads,
) -> anchor_check.Gate:
    documents_head = str(state.get(repo_documents.HEAD_KEY, {}).get("value", ""))
    reach = documents_head not in ("", head) and await files.is_ancestor(head, documents_head)
    cursor = _gate_cursor(org, cns)
    held = (await cursor.read()).get("blocked_since", "")
    g = anchor_check.gate(
        head=head,
        checked=checked,
        documents_on=options is not None and options.enabled,
        documents_head=documents_head,
        documents_reach_head=reach,
        blocked_since=parsed_at(held) if held else None,
        now=naive_utc_now(),
    )
    if g.blocked_since is None and held:
        await cursor.clear()
    elif g.blocked_since is not None and not held:
        await cursor.write({"blocked_since": iso(g.blocked_since)})
    return g


async def _baselines_and_catch_up(p: _Pass, target: str, until: float) -> bool:
    """Owed baselines, then the catch-up, in the repository's slice; True when the slice
    left either unfinished."""
    slice_end = min(until, time.monotonic() + REPO_SLICE_S)
    done = await anchor_baselines.settle(p.subject, p.org, p.cns, target or p.head, until=slice_end)
    if not done:
        return True
    if not target or time.monotonic() >= slice_end:
        return bool(target)
    await anchor_follow.catch_up(
        p.subject, p.org, p.cns, target, p.files, p.result, batch=CATCH_UP_BATCH
    )
    return p.subject.uncovered_left


def _detail(
    p: _Pass,
    *,
    backlog: bool,
    swept: str,
    body_marks: str,
    anchored: bool,
    now_ns: int,
    now: datetime,
) -> PassDetail:
    checked = p.head if p.gate.advance else p.checked
    behind = "" if checked == p.head else (p.before.behind_since or iso(now))
    r, c = p.result, p.subject.counts
    return PassDetail(
        at=iso(now),
        outcome="ok" if p.gate.advance or checked == p.head else "waiting",
        failures=0,
        head=p.head,
        checked=checked,
        behind_since=behind,
        gate=p.gate.word,
        rechecked=r.rechecked,
        raised=r.raised,
        returned=r.returned,
        baselined=r.baselined,
        baselined_at_head=r.baselined_at_head,
        resolved=r.resolved,
        expired=r.expired,
        busy=r.busy,
        doc_only=c.doc_only,
        member_only=c.member_only,
        anchored=anchored,
        scanned_until_ns=now_ns - DIRTY_GRACE_S * 1_000_000_000,
        backlog=backlog,
        fingerprint_version=fingerprint_version(),
        body_marks=body_marks,
        pending_swept_at=swept,
    )


async def _globs(p: _Pass, base: str, head: str) -> None:
    """Glob anchors after a followed range: a glob whose last file went reads `missing`
    and raises; one that matches again reads `fresh` and returns its part. Globs never
    enter the engine."""
    changed = await p.files.range(base, head) if base else None
    touched: set[str] | None = None
    if changed is None:
        rows = await document_anchors.glob_rows(p.org, p.cns, None)
    else:
        touched = set(changed.paths) | {q for q in changed.paths.values() if q}
        buckets = sorted({b for path in touched for b in anchor_globs.buckets(path)})
        rows = [
            g
            for g in await document_anchors.glob_rows(p.org, p.cns, buckets)
            if g["glob_class"] != "regex"
            or any(anchor_globs.matches_re2(g["glob_re2"], path) for path in touched)
        ]
    if not rows:
        return
    hits = await code.glob_hits(p.org, p.cns, [(g["path"], g["glob_re2"]) for g in rows])
    refs = await p.files.last_commits(base, head, sorted(touched)) if touched else {}
    at = naive_utc_now_ms()
    edits = [
        e for i, g in enumerate(rows) if (e := _glob_edit(p, g, i in hits, refs, at)) is not None
    ]
    await p.subject.write_edits(edits, rank={r.sha: r.rank for r in refs.values()})


def _glob_edit(
    p: _Pass, g: AnchorRow, hit: bool, refs: Mapping[str, CommitRef], at: datetime
) -> Edit | None:
    if g["state"] == "missing" and hit:
        state = "fresh"
    elif g["state"] != "missing" and not hit:
        state = "missing"
    else:
        return None
    matched = [r for path, r in refs.items() if anchor_globs.matches_re2(g["glob_re2"], path)]
    ref = min(matched, key=lambda r: r.rank) if matched else None
    new = anchor_row(
        g,
        version=version_after(g["version"], at),
        state=state,
        changed_since="" if state == "fresh" else (ref.sha if ref else p.head),
        checked_commit=p.head,
        checked_at=at,
    )
    return Edit(g, [new], p.subject.part_change(g, new, ref))


async def _pending(p: _Pass, target: str, now: datetime) -> None:
    """Never-resolved names: an automatic one pending longer than the pending days is
    dropped; one the index now resolves is anchored at the pass's head, which raises
    nothing (the worker has checked the commit that brought the definition)."""
    rows = await document_anchors.unresolved_names(p.org, p.cns)
    if not rows:
        return
    cutoff = now - timedelta(days=int(settings.memory_code_links_pending_days))
    expired = [
        r
        for r in rows
        if r["channel"] == "automatic"
        and r["pending_since"] is not None
        and r["pending_since"] < cutoff
    ]
    gone = {id(r) for r in expired}
    left = [r for r in rows if id(r) not in gone]
    at = naive_utc_now_ms()
    edits = [Edit(r, tombstones([r], at, actor=WORKER_ACTOR)) for r in expired]
    edits += await _resolved(p, left, target, at)
    await p.subject.write_edits(edits, rank={})
    p.result.expired += len(expired)


def _mention(r: AnchorRow) -> tuple[str, str]:
    """(name, file) a never-resolved row declares: an explicit entry names its file."""
    if r["channel"] == "automatic":
        return r["declared"], ""
    entry = anchor_grammar.parse_entry(r["declared"])
    if isinstance(entry, anchor_grammar.Declared) and entry.name:
        return entry.name, entry.path
    return r["declared"], ""


async def _resolved(p: _Pass, rows: Sequence[AnchorRow], target: str, at: datetime) -> list[Edit]:
    """The never-resolved `rows` whose name now names one definition at `target`, each
    anchored there with its baselines, and as a container (following the names its
    section cites) when it is one. A container whose document changed since its parse
    is left pending: that document's re-parse resolves it."""
    mentions = [_mention(r) for r in rows]
    names = sorted({bare_name(n) for n, _ in mentions if n})
    if not names:
        return []
    candidates = await code.candidates(p.org, p.cns, names=names)
    files_of = await _section_files(p, rows)
    found: list[tuple[AnchorRow, Definition]] = []
    for r, (name, file) in zip(rows, mentions, strict=True):
        prefer = [file] if file else files_of.get(_section_of(r), [])
        d = resolve(name, candidates, prefer)
        here = (await p.files.defs(target, d.path, d.qualified_name))[:1] if d else []
        found += [(r, h) for h in here]
    cited = await _cited_names(p, [r for r, h in found if h.kind in CONTAINER_KINDS])
    out: list[Edit] = []
    for r, h in found:
        container = h.kind in CONTAINER_KINDS
        followed = cited.get(_section_of(r)) if container else []
        if followed is None:
            continue
        new = anchor_row(
            r,
            version=version_after(r["version"], at),
            path=h.path,
            qualified_name=h.qualified_name,
            state="fresh",
            reason="",
            anchored_commit=target,
            anchored_path=h.path,
            anchored_name=h.qualified_name,
            anchored_hash=h.body_hash,
            checked_commit=target,
            checked_at=at,
            body_hash=h.body_hash,
            checked_hash=h.body_hash,
            sig_hash=h.sig_hash,
            checked_sig_hash=h.sig_hash,
            doc_blind_hash=h.doc_blind_hash,
            checked_doc_blind_hash=h.doc_blind_hash,
            own_hash=h.own_hash,
            checked_own_hash=h.own_hash,
            start_line=h.start_line,
            end_line=h.end_line,
            fingerprint_version=fingerprint_version(),
            covered=1,
            pending_since=None,
            def_kind="container" if container else "leaf",
            cited_names=followed,
        )
        out.append(Edit(r, [*tombstones([r], at, actor=WORKER_ACTOR), new]))
        p.result.resolved += 1
    return out


SectionOf = tuple[str, str, str]  # (namespace, source_uri, section key)


def _section_of(r: AnchorRow) -> SectionOf:
    return r["namespace"], r["source_uri"], r["section_key"]


async def _section_files(p: _Pass, rows: Sequence[AnchorRow]) -> dict[SectionOf, list[str]]:
    """The files each row's document anchors in its section and at the document level:
    where a bare name is looked for first."""
    docs = sorted({(r["namespace"], r["source_uri"]) for r in rows})
    found = await document_anchors.for_documents_many(p.org, docs, code_namespaces=[p.cns])
    out: dict[SectionOf, list[str]] = defaultdict(list)
    for r in rows:
        key = (r["namespace"], r["source_uri"])
        out[_section_of(r)] = sorted(
            {
                a["path"]
                for a in found.get(key, [])
                if a["kind"] == "file" and a["section_key"] in ("", r["section_key"])
            }
        )
    return out


async def _cited_names(p: _Pass, rows: Sequence[AnchorRow]) -> dict[SectionOf, list[str]]:
    """The names each row's section cites as code, read from its document's text with
    the passages its original hid blanked, as the parse reads them, CLAIM_WAVE documents
    a read; none for a document whose parse record is not current for its text (its
    section offsets are another text's)."""
    # not served: only names are read, and hidden text names none (`hidden_text.row_shape`)
    sections: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r in rows:
        sections[(r["namespace"], r["source_uri"])].add(r["section_key"])
    out: dict[SectionOf, list[str]] = {}
    for ns, docs in groupby(sorted(sections), key=itemgetter(0)):
        for wave in batched([uri for _, uri in docs], mark_writes.CLAIM_WAVE):
            records = await document_parses.records(p.org, ns, wave)
            for doc in await documents.get_many_by_uris(p.org, ns, list(wave)):
                rec = records.get(doc.source_uri)
                if rec is None or not document_parses.is_current(
                    rec, content_sha256=doc.content_sha256, version=doc.version
                ):
                    continue
                cited = anchor_grammar.cited_by_section(
                    hidden_text.row_shape(doc), from_record(rec["sections"])
                )
                for key in sections[(ns, doc.source_uri)]:
                    out[(ns, doc.source_uri, key)] = anchor_grammar.cited_in(cited, key)
    return out


async def repository_rows(
    readable: Callable[[Iterable[str]], Awaitable[Iterable[str]]] | None = None,
) -> list[dict[str, Any]]:
    """One row per trunk with a pass detail for `workers.status`: failing first, then by
    lag, at most REPOSITORY_ROWS_MAX, with the marks raised and cleared in a day. With
    `readable`, only the trunks of the orgs it answers for the orgs of the pass details:
    the others are dropped before the cut, so it and the mark counts cover listed rows."""
    rows, _ = await code.state_rows_for_keys([PASS_KEY])
    now = naive_utc_now()
    listed: list[dict[str, Any]] = []
    for (org, cns), d in pass_details(rows[PASS_KEY]).items():
        cfg = repo_for_namespace(org, cns)
        lag = int((now - parsed_at(d.behind_since)).total_seconds()) if d.behind_since else 0
        listed.append(
            {
                "org": org,
                "code_namespace": cns,
                "repo_id": repo_documents.repo_id(cfg.git_remote, cfg.repo) if cfg else "",
                "state": d.outcome,
                "checked": d.checked,
                "head": d.head,
                "lag_s": lag,
                "rechecked": d.rechecked,
                "raised": d.raised,
                "baselined_at_head": d.baselined_at_head,
                "error": d.error,
                "skipped_reason": d.skipped_reason,
                "gate": d.gate,
                "at": d.at,
            }
        )
    listed.sort(key=lambda r: (r["state"] != "failed", -r["lag_s"]))
    if readable is not None:
        kept = set(await readable({r["org"] for r in listed}))
        listed = [r for r in listed if r["org"] in kept]
    listed = listed[:REPOSITORY_ROWS_MAX]
    counts = await document_marks.repository_counts(
        [(r["org"], r["repo_id"]) for r in listed if r["repo_id"]], since_s=86_400
    )
    for r in listed:
        raised, cleared = counts.get((r["org"], r.pop("repo_id")), (0, 0))
        r |= {"raised_24h": raised, "cleared_24h": cleared}
    return listed
