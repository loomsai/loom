"""The per-source legs of the knowledge_source_governance worker: apply a source's due
pending changes, remove its documents past retention, settle the candidate records of
applied and cancelled changes, and keep its counts (docs/architecture/source-governance.md).

Sources are taken least recently governed first, by their governance rows' `pass_at`,
and only those the deployment-wide reads give work (`_why`), so an idle namespace costs
no statement. Each source is governed under its turn lease, as a sync turn, so the two
never overlap; every write of controls, changes, governance rows and the sync state's
`blocked` key is made under the namespace's sources lease after a re-read.

Every removal is decided on the document's head (`_still_due`) and runs through
`document_removals.privacy_remove`, which records first, defers a held document, and
tombstones the rest; the purge worker and the decision cascade finish.

Also the release leg's `("*", "retention")` evaluator (registered at import) and the
legal hold answer's `conflicts` count.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from server.code.app.index.pass_budget import PassBudget
from server.core import leases
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.knowledge.api.models_legal_holds import HoldConflicts
from server.knowledge.app import (
    document_removals,
    document_state,
    hold_release,
    legal_holds,
    source_controls,
    source_sync,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain import sources as domain
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, source_names_of
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_controls import (
    ACTING_STATES,
    CHANGES_WINDOW,
    HOLDS_UNREADABLE,
    RETENTION_UNREADABLE,
    Change,
    Controls,
    ControlsUnreadable,
    Item,
    StateDelta,
    StoredControls,
    after_value,
    applied,
    counts_of,
    decode_acting,
    decode_change,
    decode_controls,
    defaults,
    epoch_after,
    new_pass_id,
    retention_after_of,
    unsettled_of,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, turn_lease_name
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import sources as store
from server.llm import customer
from server.memory.domain import lineage
from server.memory.domain.provenance import pipeline_actor
from server.observability import metrics
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_source_governance"
REMOVALS_PER_SOURCE = 1000  # not a setting: one source's share of a pass
REMOVAL_BATCH = 500  # not a setting: knowledge.bulk_delete's own bound
# not a setting: applied changes older than this are settled, with their row
# (source_controls.CHANGES_WINDOW is one day longer)
SETTLE_AFTER = timedelta(days=8)
COUNTS_FRESH = timedelta(hours=6)  # not a setting: how old an idle source's counts may get
# not a setting: below the 900 s interval, so every regular pass reaches a source that can
# delete and a behind pass does not
RECHECK_AFTER = timedelta(minutes=14)
ORPHANS_PER_PASS = 100  # not a setting: governance rows of removed sources settled per pass
CHECKED = (RETENTION_UNREADABLE, HOLDS_UNREADABLE)

WORK, RECHECK, RECOUNT = "work", "recheck", "recount"
_URGENCY = {WORK: 0, RECHECK: 1, RECOUNT: 2}
SourceKey = tuple[str, str, str, str]  # (org, namespace, name, source id)


# ======================================================================================
# The pass
# ======================================================================================


@dataclass(slots=True)
class GovernResult:
    removed: int = 0
    deferred: int = 0
    candidates_cancelled: int = 0  # what the settle step's cancel_candidates calls answered
    applied: list[str] = field(default_factory=list)
    blocked: str = ""
    # A leg stopped with a full page left (run.left 0, the budget out, or the controls moved).
    more: bool = False


@dataclass(slots=True)
class Tally:
    removed: int = 0
    deferred: int = 0
    candidates_cancelled: int = 0
    sources: int = 0  # sources governed (a skipped idle source is not counted)
    blocked: int = 0
    behind: bool = False

    def add(self, r: GovernResult) -> None:
        self.removed += r.removed
        self.deferred += r.deferred
        self.candidates_cancelled += r.candidates_cancelled
        self.sources += 1
        self.blocked += 1 if r.blocked else 0
        self.behind = self.behind or r.more

    def counts(self) -> dict[str, int]:
        return {
            "removed": self.removed,
            "deferred": self.deferred,
            "candidates_cancelled": self.candidates_cancelled,
            "sources": self.sources,
            "blocked": self.blocked,
        }

    def any(self) -> bool:
        return any(self.counts().values())


async def run_once(*, stop_at: float) -> Tally:
    """One pass of the per-source legs: four deployment-wide statements, then the
    namespaces of the sources they give work, most urgent first."""
    budget = PassBudget(time.monotonic(), stop_at)
    tally = Tally()
    now = utc_now()
    found = [s for s in await store.all_active_sources() if domain.served(s)]
    last = await gov_store.pass_order()
    deleting = await store_controls.controls_in_force()
    due = await store_controls.due_changes(now=now)
    live = {(s.org, s.namespace, s.name) for s in found}
    orphans = sorted(k for k, row in last.items() if row.unsettled and k not in live)
    pairs = sorted({(s.org, s.namespace) for s in found} | {(o, n) for o, n, _ in orphans})
    inactive = await store.inactive_namespaces(pairs)
    picked = [
        (s, why)
        for s in found
        if (s.org, s.namespace) not in inactive and (why := _why(s, last, deleting, due, now))
    ]
    for (org, ns), sources in _work_first(picked, last):
        pass_context.check_stop()
        try:
            if await _govern_namespace(org, ns, sources, budget, tally) is not None:
                tally.behind = True  # the budget ran out mid-namespace
                break
        except Exception as e:  # noqa: BLE001 — one namespace's reads must not stop the others
            pass_context.note_failure(e, "source governance")
    for org, ns, name in [k for k in orphans if k[:2] not in inactive][:ORPHANS_PER_PASS]:
        if budget.exhausted():
            tally.behind = True
            break
        try:
            await _settle_orphan(org, ns, name, tally)
        except Exception as e:  # noqa: BLE001 — one orphan row must not stop the others
            pass_context.note_failure(e, "source governance orphan")
    return tally


def _why(
    src: KnowledgeSource,
    last: Mapping[tuple[str, str, str], gov_store.OrderRow],
    deleting: set[SourceKey],
    due: set[SourceKey],
    now: datetime,
) -> str:
    """Why the source is governed this pass, from the deployment-wide reads only; ''
    skips it (no statement, no lease, no `pass_at` write)."""
    key = (src.org, src.namespace, src.name, src.source_id)
    row = last.get(key[:3])
    if (
        row is None
        or row.source_id != src.source_id
        or row.pass_at is None
        or row.more
        or row.blocked
        or row.unsettled
        or key in due
    ):
        return WORK
    age = now - row.pass_at
    if key in deleting and age >= RECHECK_AFTER:
        return RECHECK
    if age >= COUNTS_FRESH:
        return RECOUNT
    return ""


def _order(
    item: tuple[KnowledgeSource, str], last: Mapping[tuple[str, str, str], gov_store.OrderRow]
) -> tuple[int, int, datetime | None, tuple[str, str, str]]:
    src, why = item
    row = last.get((src.org, src.namespace, src.name))
    at = row.pass_at if row is not None and row.source_id == src.source_id else None
    return (_URGENCY[why], 0 if at is None else 1, at, (src.org, src.namespace, src.name))


def _work_first(
    picked: Sequence[tuple[KnowledgeSource, str]],
    last: Mapping[tuple[str, str, str], gov_store.OrderRow],
) -> list[tuple[tuple[str, str], list[tuple[KnowledgeSource, str]]]]:
    """Grouped by namespace; namespaces by their most urgent source (WORK, RECHECK,
    RECOUNT), then its `pass_at` (none first), then key; sources within in that order."""
    ordered = sorted(picked, key=lambda i: _order(i, last))
    groups: dict[tuple[str, str], list[tuple[KnowledgeSource, str]]] = {}
    for item in ordered:
        groups.setdefault((item[0].org, item[0].namespace), []).append(item)
    return list(groups.items())


@dataclass(slots=True)
class _Read:
    """A namespace's rows for its picked sources, read once."""

    controls: Mapping[str, Mapping[str, object]]  # name -> controls row
    # ACTING_STATES within CHANGES_WINDOW: no `cancelled` row (step 6 settles those by id)
    changes: Sequence[Mapping[str, object]]
    states: Mapping[str, gov_store.StoredState]  # decisions only: writes re-read
    held: HeldSet | None  # None: the held set could not be read


async def _read(org: str, ns: str, names: Sequence[str]) -> _Read:
    return _Read(
        controls=await store_controls.read_controls(org, ns, names),
        changes=await store_controls.read_changes(
            org, ns, names, states=ACTING_STATES, since=utc_now() - CHANGES_WINDOW
        ),
        states=await gov_store.read_states(org, ns, names),
        held=await _held_or_none(org, ns),
    )


async def _held_or_none(org: str, ns: str) -> HeldSet | None:
    try:
        return await legal_holds.held_set(org, ns)
    except HoldsUnreadable as e:
        log.warning("%s: legal holds unread, nothing deleted: %s", WORKER, e)
        return None


async def _govern_namespace(
    org: str,
    ns: str,
    sources: Sequence[tuple[KnowledgeSource, str]],
    budget: PassBudget,
    tally: Tally,
) -> KnowledgeSource | None:
    """The first source not started when the budget ran out, or None."""
    read = await _read(org, ns, [s.name for s, _ in sources])
    now = utc_now()
    for src, _picked in sources:
        if budget.exhausted():
            return src
        try:
            async with leases.cluster_lease(turn_lease_name(org, ns, src.name), ttl_s=120.0):
                with customer.for_org(org, namespace=ns), pipeline_actor(SYNC_WORKER_ACTOR):
                    set_worker_identity(WORKER, org=org, namespace=ns)
                    pass_context.set_namespace(ns)
                    result = await govern_source(
                        src, source_sync.Pass(budget, REMOVALS_PER_SOURCE), read
                    )
            tally.add(result)
        except leases.LeaseBusy:
            if _has_due_work(src, read, now):
                tally.behind = True  # a sync turn holds the source: back after the behind wait
            continue
        except Exception as e:  # noqa: BLE001 — one source's failure must not stop the others
            pass_context.note_failure(e, "source governance")
    return None


def _has_due_work(src: KnowledgeSource, read: _Read, now: datetime) -> bool:
    """From the namespace rows, no statement: work a turn holding the source delays."""
    state = read.states.get(src.name)
    detail = state.detail if state is not None and state.source_id == src.source_id else {}
    if detail.get("more") is True:
        return True
    for r in read.changes:
        if r.get("source_name") != src.name or str(r.get("source_id")) != src.source_id:
            continue
        try:
            change = decode_change(r)
        except ControlsUnreadable:
            continue
        if change.state == "pending" and change.deletes_at <= now:
            return True
    row = read.controls.get(src.name)
    try:
        controls = (
            decode_controls(row, kind=src.kind, source_id=src.source_id).controls
            if row is not None
            else defaults(src.kind, src.source_id)
        )
    except ControlsUnreadable:
        return False
    counts = counts_of(detail)
    if (
        controls.retention_days > 0
        and counts["retention_pending"] > counts["retention_pending_held"]
    ):
        return True
    return controls.follow_store


# ======================================================================================
# One source
# ======================================================================================


async def govern_source(
    src: KnowledgeSource, run: source_sync.Pass, read: _Read | None = None
) -> GovernResult:
    """Under the source's turn lease (held by the caller); `read` None reads the rows for
    this one source."""
    if read is None:
        read = await _read(src.org, src.namespace, [src.name])
    result = GovernResult()
    now = utc_now()
    own = [r for r in read.changes if r.get("source_name") == src.name]
    # 1. Read and block.
    found: list[str] = []
    changes: list[Change] = []
    stored: StoredControls | None = None
    try:
        changes = decode_acting(own, src.source_id)
    except ControlsUnreadable:
        found.append(RETENTION_UNREADABLE)
    try:
        stored = await _controls_now(src, read, changes, now)
    except ControlsUnreadable:
        if RETENTION_UNREADABLE not in found:
            found.append(RETENTION_UNREADABLE)
    if read.held is None:
        found.append(HOLDS_UNREADABLE)
    async with source_ops.sources_lease(src.org, src.namespace):
        await source_controls.merge_sync_blocked(src, checked=CHECKED, found=found)
        if found:
            await gov_store.update_state(
                src.org,
                src.namespace,
                src.name,
                source_id=src.source_id,
                delta=StateDelta(pass_at=now, blocked=tuple(found), more=False),
            )
    if found:
        result.blocked = found[0]
        return result
    assert stored is not None and read.held is not None  # else a reason was found
    held = read.held
    # 2. Apply due changes.
    due = [c for c in changes if c.state == "pending" and c.deletes_at <= now]
    for change in sorted(due, key=lambda c: (c.deletes_at, c.change_id)):
        if await _apply(src, change, now):
            result.applied.append(change.change_id)
    if result.applied:
        stored = await source_controls.stored_controls(src)
    controls = stored.controls
    # 3. Retention.
    retention_after: dict[str, object] = {}
    leg_done = True
    if controls.retention_days > 0:
        state = read.states.get(src.name)
        detail = state.detail if state is not None and state.source_id == src.source_id else {}
        start = retention_after_of(detail, stored.version) or epoch_after()
        after, leg_done, moved = await _retention_leg(src, stored, held, run, start, result)
        if not leg_done and not moved:
            retention_after = after_value(after, stored.version)
    # 6. Counts and settle.
    counts = await source_controls.recount(src, controls, held)
    settled = await _settle(src, read, own, leg_done, now, result)
    async with source_ops.sources_lease(src.org, src.namespace):
        await gov_store.update_state(
            src.org,
            src.namespace,
            src.name,
            source_id=src.source_id,
            delta=StateDelta(
                drop_unsettled=tuple(settled),
                counts=counts,
                pass_at=now,
                more=result.more,
                blocked=(),
                retention_after=retention_after,
            ),
        )
    return result


async def _controls_now(
    src: KnowledgeSource, read: _Read, changes: Sequence[Change], now: datetime
) -> StoredControls:
    """The namespace read's controls, re-read now when they can delete or a change is
    due: a lengthening or a clear is written at once under the sources lease, which the
    turn lease does not stop."""
    row = read.controls.get(src.name)
    first = (
        decode_controls(row, kind=src.kind, source_id=src.source_id)
        if row is not None
        else StoredControls(defaults(src.kind, src.source_id), "")
    )
    due = any(c.state == "pending" and c.deletes_at <= now for c in changes)
    if first.controls.retention_days > 0 or first.controls.follow_store or due:
        return await source_controls.stored_controls(src)
    return first


async def _apply(src: KnowledgeSource, change: Change, now: datetime) -> bool:
    """Under the sources lease: re-read the change; still pending → the controls take its
    `next`, then the row goes `applied` and its id into `unsettled`. Controls first: a
    failed second write applies again next pass, idempotently."""
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            rows = await store_controls.read_changes(
                src.org, src.namespace, [src.name], states=("pending",)
            )
        row = next(
            (
                r
                for r in rows
                if r.get("change_id") == change.change_id
                and str(r.get("source_id")) == src.source_id
            ),
            None,
        )
        if row is None:
            return False  # a cancel won
        fresh = decode_change(row)
        if fresh.cause in ("retention", "store_check"):
            stored = await source_controls.stored_controls(src)
            scope = fresh.next.get("retention_scope")
            await source_controls.write_controls(
                src,
                applied(stored, fresh),
                actor=fresh.confirmed_by,
                raw_scope=scope if isinstance(scope, str) else None,
            )
        version = await store_controls.change_next_version(
            src.org, src.namespace, src.name, fresh.change_id
        )
        done = replace(fresh, state="applied", changed_at=now)
        await store_controls.insert_changes([store_controls.change_row(src, done, version=version)])
        await gov_store.update_state(
            src.org,
            src.namespace,
            src.name,
            source_id=src.source_id,
            delta=StateDelta(add_unsettled=(fresh.change_id,)),
        )
    return True


async def _retention_leg(
    src: KnowledgeSource,
    stored: StoredControls,
    held: HeldSet,
    run: source_sync.Pass,
    after: tuple[datetime, str],
    result: GovernResult,
) -> tuple[tuple[datetime, str], bool, bool]:
    """Pages past the cut-off, oldest first after `after`, until a short page, `run.left`
    0 or the budget out. Answers (where it stopped, whether a short page ended it,
    whether the controls moved)."""
    controls = stored.controls
    cutoff = controls.cutoff(utc_now())
    assert cutoff is not None  # retention_days > 0
    types = source_controls.scope_types(src, controls)
    tag = domain.source_tag(src.name)
    pass_id = new_pass_id()
    while True:
        if run.left <= 0 or run.budget.exhausted():
            result.more = True
            return after, False, False
        limit = min(REMOVAL_BATCH, run.left)
        page = await gov_store.retention_page(
            src.org,
            src.namespace,
            tag,
            src.name,
            types=types,
            cutoff=cutoff,
            after=after,
            limit=limit,
        )
        if page:
            after = (page[-1].item_time or after[0], page[-1].uri)
        run.left -= len(page)
        due = await _still_due(src, controls, cutoff, page)
        if due:
            with sequential_reads():
                version = await store_controls.controls_version(src.org, src.namespace, src.name)
            if version != stored.version:
                result.more = True  # the controls moved: the next pass uses them
                return after, False, True
            out = await document_removals.privacy_remove(
                src.org,
                src.namespace,
                due,
                cause="retention",
                source=src,
                pass_id=pass_id,
                actor=SYNC_WORKER_ACTOR,
                held=held,
            )
            result.removed += len(out.removed)
            result.deferred += len(out.deferred)
            metrics.record_governance_removals(
                kind=src.kind,
                cause="retention",
                removed=len(out.removed),
                deferred=len(out.deferred),
            )
        if len(page) < limit:
            return after, True, False


async def _still_due(
    src: KnowledgeSource, controls: Controls, cutoff: datetime, page: Sequence[Item]
) -> list[str]:
    """The page's addresses whose heads still say so: present, not deleted, tagged with
    the source, in scope and with an item time before the cut-off. One head read."""
    if not page:
        return []
    heads = await document_state.head_facts(src.org, src.namespace, [i.uri for i in page])
    tag = domain.source_tag(src.name)
    out: list[str] = []
    for item in page:
        head = heads.get(item.uri)
        if head is None or head.deleted or tag not in head.tags:
            continue
        at = lineage.item_time_of(head.metadata)
        if at is None or at >= cutoff:
            continue
        if controls.in_scope(src.kind, lineage.item_type_of(head.metadata)):
            out.append(item.uri)
    return out


async def _settle(
    src: KnowledgeSource,
    read: _Read,
    own: Sequence[Mapping[str, object]],
    leg_done: bool,
    now: datetime,
    result: GovernResult,
) -> list[str]:
    """Cancel the candidate records of each `unsettled` id whose change is done; answer the
    ids settled. A row of another source id has its ids cancelled each by itself."""
    state = read.states.get(src.name)
    ids = unsettled_of(state.detail) if state is not None else []
    by_id: dict[str, Change] = {}
    for r in own:
        if str(r.get("source_id")) != src.source_id:
            continue
        try:
            change = decode_change(r)
        except ControlsUnreadable:
            continue
        by_id[change.change_id] = change
    settled: list[str] = []
    for cid in ids:
        known = by_id.get(cid) if state is not None and state.source_id == src.source_id else None
        if known is not None and known.state == "pending":
            continue  # a cancel the namespace read has not seen yet
        if known is not None and known.state == "applied":
            if not (leg_done or known.changed_at < now - SETTLE_AFTER):
                continue
            target = cid
            if known.cause == "store_check":
                check = known.next.get("check_id")
                target = check if isinstance(check, str) and check else cid
        else:
            target = cid  # cancelled, settled long ago, or a removed source's id
        result.candidates_cancelled += await document_removals.cancel_candidates(
            src.org, src.namespace, target
        )
        settled.append(cid)
    return settled


async def _settle_orphan(org: str, ns: str, name: str, tally: Tally) -> None:
    """A governance row with no active served source and `unsettled` ids: cancel each id's
    candidates by the id itself, outside any lease, then drop the ids from the row."""
    with customer.for_org(org, namespace=ns), pipeline_actor(SYNC_WORKER_ACTOR):
        set_worker_identity(WORKER, org=org, namespace=ns)
        with sequential_reads():
            row = (await gov_store.read_states(org, ns, [name])).get(name)
        if row is None:
            return
        ids = unsettled_of(row.detail)
        for cid in ids:
            tally.candidates_cancelled += await document_removals.cancel_candidates(org, ns, cid)
        async with source_ops.sources_lease(org, ns):
            await gov_store.update_state(
                org, ns, name, source_id=row.source_id, delta=StateDelta(drop_unsettled=tuple(ids))
            )


# ======================================================================================
# The release leg's evaluator, and a hold's conflicts
# ======================================================================================


async def retention_verdicts(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, hold_release.Verdict]:
    """A released deferral of cause `retention`: remove while the source's retention still
    says so on the head now, cancel once it does not, keep while the controls cannot be
    read."""
    if src is None or not src.active or not domain.served(src):
        return {r.removal_id: "cancel" for r in removals}
    try:
        controls = await source_controls.controls_of(src)
    except ControlsUnreadable:
        return {r.removal_id: "keep" for r in removals}
    cutoff = controls.cutoff(utc_now())
    if cutoff is None:
        return {r.removal_id: "cancel" for r in removals}
    try:
        heads = await document_state.head_facts(
            src.org, src.namespace, [r.source_uri for r in removals]
        )
    except Exception as e:  # noqa: BLE001 — an unread head is no verdict: the records wait for the next pass
        log.warning(
            "%s: %s: heads not read, %d deferred records kept: %s",
            WORKER,
            src.name,
            len(removals),
            e,
        )
        return {r.removal_id: "keep" for r in removals}
    tag = domain.source_tag(src.name)
    out: dict[str, hold_release.Verdict] = {}
    for r in removals:
        head = heads.get(r.source_uri)
        if head is None or head.deleted:
            out[r.removal_id] = "remove"  # gone already: the leg marks the record removed
        elif tag not in head.tags:
            out[r.removal_id] = "cancel"  # no longer this source's copy
        else:
            at = lineage.item_time_of(head.metadata)
            due = (
                at is not None
                and at < cutoff
                and controls.in_scope(src.kind, lineage.item_type_of(head.metadata))
            )
            out[r.removal_id] = "remove" if due else "cancel"
    return out


async def hold_conflicts(
    org: str, targets: Mapping[tuple[str, str], Sequence[tuple[str, str]]]
) -> dict[tuple[str, str], HoldConflicts]:
    """Per (namespace, hold label) ('' for a place dry run's hold) from its (kind, value)
    targets: what it keeps that its sources' retention would delete now. A source target
    counts its governance row's `retention_pending`; a document target not under one of
    the same hold's source targets counts when its live head is past the retention of a
    source its tags name. One head read per namespace with a document target, then one
    read each of the sources, controls and governance rows of every namespace at once,
    however many holds a page answers. Raises on a failed read (the caller answers
    `conflicts` null)."""
    names: set[tuple[str, str]] = set()
    docs: dict[str, set[str]] = {}
    for (ns, _label), ts in targets.items():
        names |= {(ns, v) for k, v in ts if k == "source"}
        docs.setdefault(ns, set()).update(v for k, v in ts if k == "document")
    heads: dict[str, dict[str, HeadFacts]] = {}
    for ns, uris in sorted(docs.items()):
        if uris:
            heads[ns] = await document_state.head_facts(org, ns, sorted(uris))
            live_heads = [h for h in heads[ns].values() if not h.deleted]
            names |= {(ns, n) for h in live_heads for n in source_names_of(h.tags)}
    if not names:
        return {key: HoldConflicts() for key in targets}
    with sequential_reads():
        found = await store.active_sources_in(org, sorted({ns for ns, _ in names}))
    live = {(s.namespace, s.name): s for s in found if domain.served(s)}
    wanted = sorted(k for k in names if k in live)
    rows = await store_controls.read_controls_across(org, wanted) if wanted else {}
    states = await gov_store.read_states_across(org, wanted) if wanted else {}
    now = utc_now()
    controls: dict[tuple[str, str], Controls] = {}
    for key in wanted:
        src, row = live[key], rows.get(key)
        try:
            controls[key] = (
                decode_controls(row, kind=src.kind, source_id=src.source_id).controls
                if row is not None
                else defaults(src.kind, src.source_id)
            )
        except ControlsUnreadable:
            continue  # undecodable controls count 0
    out: dict[tuple[str, str], HoldConflicts] = {}
    for (ns, label), ts in targets.items():
        own_sources = {v for k, v in ts if k == "source"}
        n = 0
        for name in own_sources:
            key, state = (ns, name), states.get((ns, name))
            if key not in controls or not controls[key].retention_days:
                continue
            if state is not None and state.source_id == live[key].source_id:
                n += counts_of(state.detail)["retention_pending"]
        for uri in {v for k, v in ts if k == "document"}:
            fact = heads.get(ns, {}).get(uri)
            if fact is None or fact.deleted:
                continue
            tagged = source_names_of(fact.tags)
            if tagged & own_sources:
                continue  # counted with its source
            governed = [(live[(ns, t)].kind, c) for t in tagged if (c := controls.get((ns, t)))]
            if _past_retention(fact, governed, now):
                n += 1
        out[(ns, label)] = HoldConflicts(past_retention=n)
    return out


def _past_retention(
    head: HeadFacts, governed: Sequence[tuple[str, Controls]], now: datetime
) -> bool:
    """Whether the head is past the retention, and in the scope, of one of its sources'
    (kind, controls)."""
    at = lineage.item_time_of(head.metadata)
    if at is None:
        return False
    item_type = lineage.item_type_of(head.metadata)
    return any(
        (cut := c.cutoff(now)) is not None and at < cut and c.in_scope(kind, item_type)
        for kind, c in governed
    )


hold_release.register("*", "retention", retention_verdicts)
