"""Bounded deletion of owned copies, independent of content sync: those of stopped
sources, from the retirement queue, and those of an assigned source nobody has verified
within the copy age bound, which the pass finds and queues itself.

An imported copy is a cache of an upstream the namespace reads through one connection.
`knowledge_source_worker_copy_max_age_seconds` after that connection was last verified
(`unverified_seconds`) the pass queues the source's copies for retirement with the
reason `expired` and clears the state's last full listing, so the worker's next turn
imports them again. The row stays active. This is the one place Loom retires documents
no writer asked it to: the entry retires what a removal's would, the live rows of the
source's own key range that the sync wrote (`store.assigned_copies`), so a document a
person or an agent wrote is never one of them. Under the Postgres authority the range
also holds the copies whose newest commit has not reached ClickHouse yet, read from
Postgres (`documents.copies_owed`).
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from server.code.app.index.pass_budget import PassBudget
from server.core import governance_journal, leases, pg
from server.core.ch import sequential_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput
from server.knowledge.app import (
    document_removals,
    legal_holds,
    mirrors,
    private_sync,
    source_sync,
    writes,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.restore import RESTORE_WINDOW
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_prefix,
    decode_assigned_source,
    stated_bound_s,
)
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import (
    RETIREMENT_QUEUE,
    SOURCE_REMOVED,
    Decided,
    Mechanism,
    privacy_removal,
    record_doc_id,
)
from server.knowledge.domain.source_controls import Change, decode_change, new_pass_id
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    SYNC_WORKER_ACTOR,
    TURN_LEASE_TTL_S,
    KnowledgeSource,
    home,
    is_assigned,
    json_object,
    mirror_uri_suffix,
    turn_lease_name,
)
from server.knowledge.store import documents
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as store
from server.knowledge.store.document_removals import WHERE_MAX
from server.llm import customer
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit, metrics
from server.settings import settings
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_source_retire"
MAX_PASS_SECONDS = 60.0  # not a setting: cleanup has its own bounded turn
ASSIGNED_PAGE = 500  # not a setting: knowledge.bulk_delete's own bound, one commit a page
REQUEST_SECONDS = 20.0  # not a setting: what a remove spends retiring before it answers
CLEAR_MARGIN_SECONDS = 60.0  # not a setting: one statement's bound past a sync turn's
SCAN_SECONDS = 15.0  # not a setting: the copy age scan's share of the pass, a quarter
_SCAN_START = ("", "", "")


@dataclasses.dataclass
class Expired:
    """What one pass of the copy age scan counted: sources whose copies it queued for
    retirement, `silent` when their last turn ended ok, importing or failed (the worker
    stopped asking) and `waiting` when they wait for a person (needs_reconnect, blocked,
    revoked) or are paused; and `silent_over_day`, the sources `schedule.silent` holds
    for: inside the bound and not paused, their last turn ended ok or importing, and
    nobody has verified them for more than a day; and `stale_lists`, the mirrored sources,
    not paused, holding a copy whose access list is past the source's bound, which no
    reader is shown. Each is one page of the scan, so on a deployment with more assigned
    sources than a page it is not a total."""

    silent: int = 0
    waiting: int = 0
    silent_over_day: int = 0
    stale_lists: int = 0


def _after() -> tuple[tuple[str, str], tuple[str, str, str]]:
    """The queue's position and the copy age scan's, as `_cursor` wrote them. A cursor
    that names no scan position, or one that does not parse, starts the scan over."""
    raw = pass_context.resume_cursor()
    if not raw:
        return ("", ""), _SCAN_START
    value = json.loads(raw)
    if not isinstance(value, list) or len(value) != 2 or not all(isinstance(v, str) for v in value):
        raise ValueError("SYNC_FAILED")
    org_cursor, mark, rest = value[1].partition("[")
    scan_at = _SCAN_START
    try:
        named = json.loads(mark + rest) if mark else None
    except ValueError:
        named = None
    if isinstance(named, list) and len(named) == 3 and all(isinstance(v, str) for v in named):
        scan_at = (named[0], named[1], named[2])
    return (value[0], org_cursor), scan_at


def _cursor(queue_at: tuple[str, str], scan_at: tuple[str, str, str]) -> str:
    """The resume cursor: [state key, org hash], the queue's position, with the scan's
    position appended to the hash as a JSON list. A build without the scan reads the two
    strings as the queue's position: it compares the second with org hashes, among which
    a longer string sorts where its hash does, so its page is the same; it writes the
    cursor back without the scan's position."""
    scan = "" if scan_at == _SCAN_START else json.dumps(list(scan_at), separators=(",", ":"))
    whole = json.dumps([queue_at[0], queue_at[1] + scan])
    if len(whole) > pass_context.MAX_CURSOR:
        # Names are bounded where they are created. A cursor cut at the store's bound
        # would not parse, so the scan starts over and the queue keeps its place.
        return json.dumps(list(queue_at))
    return whole


def _failure() -> None:
    pass_context.note_failure(RuntimeError("SYNC_FAILED"), "source retirement")


async def run_once() -> None:
    found = Expired()
    try:
        with private_sync.scope():
            await _run_once(found)
    finally:
        # Outside the private scope, whose pass row holds a code and these counts only:
        # they count assigned sources, whose registrations every reader of their namespace
        # lists, never their copies. Declared on every pass, a failed one's and zeros
        # included, so a count of 0 says a pass ran and saw none.
        pass_context.public_counts(
            expired_silent=found.silent,
            expired_waiting=found.waiting,
            silent_over_day=found.silent_over_day,
        )
        metrics.record_access_stale_sources(found.stale_lists)
        if found.silent or found.waiting or found.silent_over_day:
            log.info(
                "%s: expired_silent=%d expired_waiting=%d silent_over_day=%d",
                WORKER,
                found.silent,
                found.waiting,
                found.silent_over_day,
            )


async def _run_once(found: Expired) -> None:
    started = time.monotonic()
    run = source_sync.Pass(
        PassBudget(started, started + MAX_PASS_SECONDS * 0.75),
        int(settings.knowledge_source_retire_documents_per_pass),
    )
    queue_at, scan_at = _after()
    scan_at = await _expire_unverified(scan_at, PassBudget(started, started + SCAN_SECONDS), found)
    # Left before the queue is read, so a queue that cannot be read keeps the scan's place.
    pass_context.set_cursor(_cursor(queue_at, scan_at))
    page = await queue.page(queue_at)
    if not page:
        pass_context.set_cursor(_cursor(("", ""), scan_at))
        # A scan with sources left, or one that queued an entry, is not put off.
        if scan_at == _SCAN_START and not (found.silent or found.waiting):
            pass_context.mark_idle()
        return
    for row in page:
        if run.spent():
            break
        # Registration metadata only: no mirror name goes into worker status.
        pass_context.set_cursor(_cursor((row["state_key"], row["org_cursor"]), scan_at))
        try:
            item = queue.from_row(row)
            async with leases.cluster_lease(
                turn_lease_name(item.org, item.namespace, item.name), ttl_s=TURN_LEASE_TTL_S
            ):
                with (
                    customer.for_org(item.org, namespace=item.home),
                    pipeline_actor(SYNC_WORKER_ACTOR),
                ):
                    set_worker_identity(WORKER, org=item.org, namespace=item.home)
                    await _retire(item, run)
        except leases.LeaseBusy:
            continue
        except Exception:  # noqa: BLE001 — one queued source must not stop the others
            _failure()
    else:
        if len(page) < queue.PAGE_SIZE:
            pass_context.set_cursor(_cursor(("", ""), scan_at))


async def _expire_unverified(
    after: tuple[str, str, str], budget: PassBudget, found: Expired
) -> tuple[str, str, str]:
    """One page of the copy age scan: the active assigned sources of every org past
    `after`, a namespace at a time, until `budget` is spent. Counts into `found`.
    Answers where the next pass goes on: the start once a page ends the registry.

    One statement lists the page; each namespace in it costs one read of its sources'
    states, and each source past the bound one read of its copies and one of its turn
    lease before its namespace's sources lease is taken. A namespace with a mirrored
    source costs one read of its mirror and one count of the stale lists there
    (`_stale_lists`). A page, state, copy or lease read that fails ends the scan where it
    stands and queues nothing more: a state that cannot be read is never taken for one
    that is missing."""
    at = after
    try:
        page = await store.assigned_sources_page(after)
        for (org, namespace), group in itertools.groupby(page, key=lambda r: (r.org, r.namespace)):
            pass_context.check_stop()
            rows = list(group)
            states = await store.read_states(
                org, namespace, {row.name: row.source_id for row in rows}
            )
            for row in rows:
                await _judge(row, states.get(row.name) or {}, found)
            found.stale_lists += await _stale_lists(org, namespace, rows)
            at = (rows[-1].org_cursor, namespace, rows[-1].name)
            if budget.exhausted():
                return at
    except Exception:  # noqa: BLE001 — a failed read expires nothing; the queue still runs
        _failure()
        return at
    return at if len(page) >= store.ASSIGNED_PAGE_SIZE else _SCAN_START


async def _stale_lists(org: str, namespace: str, rows: list[store.AssignedRow]) -> int:
    """How many of the mirrored sources of `rows`, the namespace's in the scan's page, hold
    a copy whose access list is past the source's bound now, so no reader is shown it. A
    paused source is left out: its worker stopped on purpose. A count that fails counts
    none and stops nothing."""
    now = utc_now()
    cutoffs = {
        row.source_id: now - timedelta(seconds=stated_bound_s(row.stated_bound_s))
        for row in rows
        if row.access == MIRRORED_ACCESS and not row.paused
    }
    if not cutoffs:
        return 0
    try:
        mirror = await mirrors.live_mirror(org, namespace)
        stale = await store.count_stale_lists(org, mirror, cutoffs) if mirror else {}
    except Exception:  # noqa: BLE001 — the count must not stop the copy age scan
        _failure()
        return 0
    return sum(1 for n in stale.values() if n)


async def _judge(row: store.AssignedRow, stored: dict[str, str], found: Expired) -> None:
    """Count one source of the scan's page, and queue the retirement of its copies when
    nobody verified it within the bound, it holds a copy and no turn of it is running. A
    source inside the bound, one with no copy and one whose turn runs are left."""
    state = schedule.turn_state(json_object(stored.get("detail", "")))
    now, bound = utc_now(), _max_age()
    if schedule.unverified_seconds(state, created_at=row.created_at, now=now) <= bound:
        if schedule.silent(
            state, created_at=row.created_at, paused=row.paused, now=now, max_age=bound
        ):
            found.silent_over_day += 1
        return
    with sequential_reads():  # a replica behind the retirement would say a copy is held
        home = row.namespace
        if row.access == MIRRORED_ACCESS:
            home = await mirrors.live_mirror(row.org, row.namespace)
        if not home or not await store.assigned_copies(row.org, home, row.source_id, "", 1):
            return
    if await leases.has_live_holder(turn_lease_name(row.org, row.namespace, row.name)):
        return  # its turn may end verified: the next pass reads the state it leaves
    try:
        waiting = await _expire(row)
    except Exception:  # noqa: BLE001 — one source must not stop the others
        _failure()
        return
    if waiting:
        found.waiting += 1
    elif waiting is not None:
        found.silent += 1


def _max_age() -> int:
    return int(settings.knowledge_source_worker_copy_max_age_seconds)


async def _expire(row: store.AssignedRow) -> bool | None:
    """Queue the retirement of the copies of the source `row` names and record it in the
    source's sync state, under its namespace's sources lease, when the registration and
    the state read there still say nobody verified it within the bound. Whether the
    source waits for a person or is paused; None when nothing was queued: the source
    was removed, replaced or verified since the scan read it, or an entry is pending."""
    async with source_ops.sources_lease(row.org, row.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(row.org, row.namespace)
            src = await store.get_source(row.org, row.namespace, row.name)
            if src is None or src.source_id != row.source_id or not is_assigned(src):
                return None
            if await source_ops._retirement_pending(src):
                return None  # queued again, an entry would never reach the age that clears it
            stored = await source_ops._read_state(src)
        state = schedule.turn_state(json_object(stored.get("detail", "")))
        now = utc_now()
        created = as_aware_utc(src.created_at) or row.created_at
        if schedule.unverified_seconds(state, created_at=created, now=now) <= _max_age():
            return None
        # The state first: an entry that then fails to queue is queued by the next pass,
        # where a queued entry with no state would leave the next turn a partial one.
        await source_ops._update_state(
            src,
            stored,
            {"copies_expired_at": now.replace(microsecond=0).isoformat(), "last_full_at": ""},
        )
        await source_ops._queue_retirement(src, reason=queue.EXPIRED)
    try:
        paused = decode_assigned_source(src)[0].paused
    except AssignedSourceRefused:
        paused = False
    return paused or state.status in schedule.NEEDS_PERSON


def _blocks_retirement(item: queue.Retirement, current: KnowledgeSource | None) -> bool:
    # A queue entry can precede inactivation or outlive its registration. One queued for
    # revoked access, or because the copies' age passed its bound, retires the copies of
    # a row that stays active.
    return (
        item.reason == queue.REMOVED
        and current is not None
        and current.source_id == item.source_id
        and current.active
    )


async def _retire(item: queue.Retirement, run: source_sync.Pass) -> None:
    async with source_ops.sources_lease(item.org, item.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(item.org, item.namespace)
            if not await queue.pending(item):
                return
            current = await store.latest_source(item.org, item.namespace, item.name)
        if _blocks_retirement(item, current):
            return
    src = item.source()
    change = await _queued_change(item, current)
    # The registration the entry names, for its profile digest: the stored row of the
    # source's id, a removed one included.
    registered = current if current is not None and current.source_id == item.source_id else None
    async with _retirement(item):
        if change is not None:
            # Decided by the removal, whichever entry takes its change.
            decided = document_removals.decided_for(registered, RECORDED[queue.REMOVED][1])
            removed = await remove_for_good(
                src,
                change,
                decided=decided,
                assigned=item.assigned,
                uploaded=_uploaded(item, current),
                run=run,
            )
            if not removed.done:
                return
        elif item.assigned:
            # Pages of the bulk delete's size inside the pass's time, not the per-pass
            # document count: the copies stay readable until they are tombstoned.
            if not await retire_copies(item, run.budget.exhausted, decided_of(item, registered)):
                return
        else:
            docs = await store.source_documents(item.org, *home(src))
            _, bound = await source_sync.retire_within(
                src,
                [str(doc["source_uri"]) for doc in docs],
                cause=RECORDED[item.reason][0],
                decided=decided_of(item, registered),
                run=run,
            )
            if bound:
                return
        await _finish(item)


def _retirement(item: queue.Retirement) -> AbstractAsyncContextManager[list[str]]:
    """The governance removal of a queued source's copies: one record each time a pass or
    a request starts retiring them, naming the source and why it goes."""
    return governance_journal.removal(
        "knowledge.source_retire",
        org=item.org,
        namespace=item.namespace,
        body={"source_id": item.source_id, "reason": item.reason},
        actor=writer_actor(SYNC_WORKER_ACTOR),
    )


async def _queued_change(item: queue.Retirement, current: KnowledgeSource | None) -> Change | None:
    """The change of the removal for good whose copies `item` retires; None for an entry
    that keeps its copies restorable. A removal stamps its entry and its change with one
    time, so a change at any other time is another request's, an earlier one that failed
    before it retired the source, and an entry with no time was queued by a build before
    the change. The entry a switch of the source's access queued at its previous home
    takes the change of a removal for good written since, once `current`, the latest
    registration of the name, no longer holds the source active: the copies the switch
    left there go for good with the rest. Unread, it raises: the entry waits, never
    retired restorably in place of a removal for good."""
    if not item.queued_at or item.reason not in (queue.REMOVED, queue.ACCESS_CHANGED):
        return None
    switched = item.reason == queue.ACCESS_CHANGED
    if switched and current is not None and current.source_id == item.source_id and current.active:
        return None
    change = await removal_change_of(item.source())
    if change is None:
        return None
    queued = as_aware_utc(datetime.fromisoformat(item.queued_at))
    if change.changed_at == queued or (switched and change.changed_at > queued):
        return change
    return None


async def removal_change_of(src: KnowledgeSource) -> Change | None:
    """The change a removal of `src` with its documents wrote (`source_removed`), None for
    a removal that keeps them restorable (one a build before the cause recorded, and a
    namespace's retirement, included). ControlsUnreadable for a row that does not decode."""
    row = await controls_store.removal_change_of(src.org, src.namespace, src.name, src.source_id)
    return None if row is None else decode_change(row)


@dataclass(slots=True)
class ForGood:
    """What `remove_for_good` did: whether it read the copies to their end, how many it
    removed, and how many live ones a legal hold keeps, each with its deferred record."""

    done: bool = False
    removed: int = 0
    held: int = 0


async def remove_for_good(
    src: KnowledgeSource,
    change: Change,
    *,
    decided: Decided,
    assigned: bool = False,
    uploaded: bool = False,
    run: source_sync.Pass | None = None,
) -> ForGood:
    """Remove for privacy the copies of the removed source `src` under the change its
    removal wrote, document_removals.MAX_ADDRESSES a call to `privacy_remove`: those at
    `home(src)`, or for a source assigned to a worker subject (`uploaded`; `assigned` for
    one whose copies live in the namespace) those of its key range at each of its homes
    (`mirrors.assigned_homes`), so the copies a switch of its access left at the previous
    one go too. At each home, first the live copies; then those deleted restorably inside
    the restore window since the source was registered (by a removal that kept them
    restorable, an exclusion, the sync, a switch; `_restorable_since`), each recorded so a
    restore answers `purged` and the purge deletes every version, one a privacy record
    already covers left alone. A held copy gets its deferred record, which the release leg
    runs once nothing holds it, and a copy deferred under the change already is left to
    that leg. Each record names `decided`. The caller holds the source's turn lease.
    Inside a worker pass (`run`) it stops at the pass's time budget, and at its document
    bound too, which each copy removed lowers, but for a source whose copies live in the
    namespace (`assigned`), readable until they go, as its restorable retirement does; in
    a request, REQUEST_SECONDS from now. HoldsUnreadable when the holds cannot be read:
    nothing more is removed."""
    deadline = time.monotonic() + REQUEST_SECONDS
    counted = run if run is not None and not assigned else None  # the pass whose bound counts

    def spent() -> bool:
        if counted is not None:
            return counted.spent()
        return run.budget.exhausted() if run is not None else time.monotonic() >= deadline

    def size() -> int:
        # A page within what the pass may still remove, so it never passes its bound.
        n = document_removals.MAX_ADDRESSES
        return min(n, counted.left) if counted is not None else n

    if assigned or uploaded:
        homes = [(namespace, "") for namespace in await mirrors.assigned_homes(src)]
    else:
        homes = [home(src)]
    pass_id = new_pass_id()
    out = ForGood()

    async def remove_at(namespace: str, tag: str) -> bool:
        """The copies at `namespace` that `tag` marks (the source's key range for '')
        removed; whether both pages read them to their end."""
        held = await legal_holds.held_set(src.org, namespace)
        waiting = await _deferred_under(src.org, namespace, change.change_id)

        async def remove(uris: list[str]) -> list[str]:
            """The copies at `uris` removed, counted; answers those a legal hold defers."""
            result = await _removed_for_good(
                src, change, namespace, uris, held=held, pass_id=pass_id, decided=decided
            )
            out.removed += len(result.removed)
            if counted is not None:
                counted.left -= len(result.removed)
            return result.deferred

        after = ""
        while True:
            if spent():
                return False
            n = size()
            live = await _live_page(src, namespace, tag, after=after, n=n)
            pass_context.check_stop()
            todo = [uri for uri in live if uri not in waiting]
            out.held += len(live) - len(todo)  # live copies only: what the removal waits on
            if todo:
                out.held += len(await remove(todo))
            if len(live) < n:
                break
            after = live[-1]
        since, after = _restorable_since(src), ""
        while True:
            if spent():
                return False
            n = size()
            page, uncovered = await _deleted_page(
                src, namespace, tag, since=since, after=after, n=n
            )
            pass_context.check_stop()
            if todo := [uri for uri in uncovered if uri not in waiting]:
                await remove(todo)
            if len(page) < n:
                return True
            after = page[-1]

    for namespace, tag in homes:
        if not await remove_at(namespace, tag):
            return out
    out.done = True
    return out


def _restorable_since(src: KnowledgeSource) -> datetime:
    """The earliest deletion `remove_for_good` records: inside the restore window, and not
    before `src` was registered. A namespace source's copies carry its name, which an
    earlier source of that name removed inside the window wrote too; a new source is
    registered only once none of those is live, so that one's deletions all come first."""
    since = utc_now() - RESTORE_WINDOW
    return since if src.created_at is None else max(since, as_aware_utc(src.created_at))


async def _live_page(
    src: KnowledgeSource, namespace: str, tag: str, *, after: str, n: int
) -> list[str]:
    """One keyset page of the live copies `remove_for_good` removes: those `tag` marks,
    or for '' those of the source's key range."""
    with sequential_reads():  # a replica behind the last page would end the copies early
        if not tag:
            return await store.assigned_copies(src.org, namespace, src.source_id, after, n)
        return await gov_store.stored_addresses(src.org, namespace, tag, after=after, page=n)


async def _deleted_page(
    src: KnowledgeSource,
    namespace: str,
    tag: str,
    *,
    since: datetime,
    after: str,
    n: int,
) -> tuple[list[str], list[str]]:
    """One keyset page of the copies deleted since `since`, a restore can still bring back,
    and those of them no privacy record covers yet: what `remove_for_good` records next.
    Those `tag` marks, or for '' those of the source's key range."""
    prefix = "" if tag else assigned_prefix(src.source_id)
    with sequential_reads():  # and the records just written of the live copies
        page = await store.deleted_copies(
            src.org, namespace, tag=tag, prefix=prefix, since=since, after=after, limit=n
        )
        records = await document_removals.removed_records_of(
            src.org, namespace, [uri for uri, _ in page]
        )
    uncovered = [
        uri
        for uri, doc_id in page
        if privacy_removal(records.get(uri, []), record_doc_id(doc_id)) is None
    ]
    return [uri for uri, _ in page], uncovered


async def _removed_for_good(
    src: KnowledgeSource,
    change: Change,
    namespace: str,
    uris: list[str],
    *,
    held: HeldSet,
    pass_id: str,
    decided: Decided,
) -> document_removals.RemoveResult:
    """The copies at `uris` removed for privacy under the change, counted in the
    governance metrics with its reason."""
    result = await document_removals.privacy_remove(
        src.org,
        namespace,
        uris,
        cause=SOURCE_REMOVED,
        source=src,
        pass_id=pass_id,
        actor=SYNC_WORKER_ACTOR,
        held=held,
        change_id=change.change_id,
        decided=decided,
    )
    metrics.record_governance_removals(
        kind=src.kind,
        cause=SOURCE_REMOVED,
        removed=len(result.removed),
        deferred=len(result.deferred),
        reason=change.reason,
    )
    return result


async def _deferred_under(org: str, namespace: str, change_id: str) -> set[str]:
    """The addresses a legal hold deferred under the removal's change."""
    found: set[str] = set()
    after = ("", "")
    while page := await document_removals.removals_where(
        org,
        namespace,
        state="deferred",
        cause=SOURCE_REMOVED,
        change_id=change_id,
        after=after,
        limit=WHERE_MAX,
    ):
        found |= {r.source_uri for r in page}
        if len(page) < WHERE_MAX:
            break
        after = (page[-1].address_sha256, page[-1].removal_id)
    return found


# The restorable cause of the records a retirement for the reason writes, and how it was
# decided: the source's removal, its connection's revoked or expired access, a switch of
# who reads its copies (they leave their home), the worker's report, the source's
# exclusion list, or a person erasure's keep-out. An excluded or kept-out copy reads
# `store_retired`, as one the store reported gone does: only the exclusion list as read
# now says `excluded`.
RECORDED: Mapping[str, tuple[str, Mechanism]] = {
    queue.REMOVED: ("source_retired", "source_removed"),
    queue.ACCESS_CHANGED: ("source_retired", "scope_change"),
    queue.EXPIRED: ("copy_expired", "revocation"),
    queue.REVOKED: ("copy_expired", "revocation"),
    queue.REPORTED: ("store_retired", "feed"),
    queue.EXCLUDED: ("store_retired", "privacy_exclusion"),
    queue.KEPT_OUT: ("store_retired", "erasure"),
}


def decided_of(item: queue.Retirement, src: KnowledgeSource | None) -> Decided:
    """How a retirement for `item`'s reason was decided, with the profile digest of the
    registration `src` (None when none is at hand)."""
    return document_removals.decided_for(src, RECORDED[item.reason][1])


# The change id of the deferral a legal hold makes of a copy the reason retires. The
# queue's own (RETIREMENT_QUEUE) are cancelled by the release leg, since the queue deletes
# the copy once nothing holds it; a reported or kept-out copy has no queue entry, so the
# leg retires it. EXCLUDED writes none: every claim retires an excluded copy again.
_DEFERRAL: Mapping[str, str] = {
    queue.REMOVED: RETIREMENT_QUEUE,
    queue.ACCESS_CHANGED: RETIREMENT_QUEUE,
    queue.EXPIRED: RETIREMENT_QUEUE,
    queue.REVOKED: RETIREMENT_QUEUE,
    queue.REPORTED: "",
    queue.KEPT_OUT: "",
}


@dataclass(slots=True)
class Deferrals:
    """The deferrals of one item's held copies across the pages of one pass or commit:
    one record an address, never one a pass. The item's deferred records are read on
    its first held copy, every page, once."""

    item: queue.Retirement
    change_id: str
    decided: Decided
    pass_id: str = field(default_factory=new_pass_id)
    known: set[str] | None = None

    @property
    def cause(self) -> str:
        return RECORDED[self.item.reason][0]

    @classmethod
    def of(cls, item: queue.Retirement, decided: Decided) -> Deferrals | None:
        """The memo of an item whose reason defers, its records naming `decided`; None
        for one that writes none."""
        change_id = _DEFERRAL.get(item.reason)
        return None if change_id is None else cls(item, change_id, decided)

    async def defer(self, held: Mapping[str, tuple[int, ...]]) -> int:
        """A deferral for each held copy (address -> its holds) without one yet."""
        item = self.item
        if self.known is None:
            self.known = set()
            after = ("", "")
            while page := await document_removals.removals_where(
                item.org,
                item.home,
                state="deferred",
                cause=self.cause,
                change_id=self.change_id,
                source_name=item.name,
                after=after,
                limit=WHERE_MAX,
            ):
                self.known |= {r.source_uri for r in page}
                if len(page) < WHERE_MAX:
                    break
                after = (page[-1].address_sha256, page[-1].removal_id)
        todo = {u: nos for u, nos in held.items() if u not in self.known}
        if not todo:
            return 0
        written = await document_removals.defer_restorable(
            item.org,
            item.home,
            todo,
            cause=self.cause,
            source_name=item.name,
            pass_id=self.pass_id,
            actor=SYNC_WORKER_ACTOR,
            decided=self.decided,
            change_id=self.change_id,
        )
        self.known |= set(todo)
        return written


async def retire_copies(
    item: queue.Retirement, spent: Callable[[], bool], decided: Decided
) -> bool:
    """Retire the live copies of an assigned source where they live (`item.home`), a page
    of its key range at a time: one commit, one record insert before and one after, and
    one audit row a page, never a row a document, each record naming `decided`
    (`decided_of`). True once a page ends
    the range, False when `spent()` stopped it first. Under the Postgres authority the
    range also covers the copies whose newest commit has not reached ClickHouse yet. The
    caller holds the source's turn lease."""

    async def published(after: str) -> list[str]:
        with sequential_reads():  # a replica behind an upload would end the range early
            return await store.assigned_copies(
                item.org, item.home, item.source_id, after, ASSIGNED_PAGE
            )

    async def owed(after: str) -> list[str]:
        return await _owed(item, after, ASSIGNED_PAGE)

    # ClickHouse first: a copy it lists whose newest commit is also owed is tombstoned
    # over that commit, so the read of what is owed no longer names it.
    records = Deferrals.of(item, decided)
    if not await _retire_pages(item, published, spent, decided, records):
        return False
    if not pg.enabled():
        return True  # ClickHouse holds every copy
    if spent():  # the ClickHouse pass can end on a short page past the bound
        return False
    return await _retire_pages(item, owed, spent, decided, records)


async def _retire_pages(
    item: queue.Retirement,
    read: Callable[[str], Awaitable[list[str]]],
    spent: Callable[[], bool],
    decided: Decided,
    records: Deferrals | None,
) -> bool:
    after = ""
    while True:
        uris = await read(after)
        if not uris:
            return True
        pass_context.check_stop()
        await retire_listed(item, uris, decided=decided, records=records)
        if len(uris) < ASSIGNED_PAGE:
            return True
        if spent():
            return False
        after = uris[-1]


async def _owed(
    item: queue.Retirement, after: str, limit: int, *, tombstones: bool = False
) -> list[str]:
    return await documents.copies_owed(
        item.org,
        item.home,
        assigned_prefix(item.source_id),
        SYNC_WORKER_ACTOR,
        after,
        limit,
        tombstones=tombstones,
    )


async def retire_listed(
    item: queue.Retirement,
    uris: list[str],
    *,
    decided: Decided,
    records: Deferrals | None = None,
) -> None:
    """Retire the copies at `uris`, each a live copy of the source `item` names where its
    copies live (`item.home`), ASSIGNED_PAGE at most: one commit and one audit row, which
    names the source, the count, `item.reason`, how it was decided, the pass and the
    sha256 of each address retired, never an address, none for a mirror, whose counts are
    withheld; and a restorable record each, of the reason's cause (`RECORDED`) and naming
    `decided`, in one insert before the delete and one after it, `removed`, or `cancelled`
    for the page when the delete does not commit (a hold placed since refuses it, or it
    fails). The caller holds the source's turn lease, or retires what the source's
    exclusion list names, where the next claim, or a turn's check before it writes,
    refuses a copy an upload in flight writes back. A copy under legal hold is kept, with
    a deferral through `records` when given, and unread holds keep every copy: the queue
    retries until nothing holds a copy, and the release leg runs a reported copy's
    deferral."""
    try:
        held = await legal_holds.held_documents(item.org, item.home, uris)
    except HoldsUnreadable as e:
        log.warning("source %s: legal holds unread, no copy retired: %s", item.source_id, e)
        return
    if records is not None and held:
        await records.defer(held)
    uris = [uri for uri in uris if uri not in held]
    if not uris:
        return
    pass_id = records.pass_id if records is not None else new_pass_id()
    rows = await document_removals.record_retiring(
        item.org,
        item.home,
        uris,
        cause=RECORDED[item.reason][0],
        source_name=item.name,
        pass_id=pass_id,
        actor=writer_actor(SYNC_WORKER_ACTOR),
        decided=decided,
    )
    retired: list[str] = []  # until the delete commits: every record settles `cancelled`
    try:
        try:
            await writes.handle_knowledge_bulk_delete(
                KnowledgeBulkDeleteInput(org=item.org, namespace=item.home, source_uris=uris),
                review_route="internal:source-retire",
            )
        except PublicationPending:  # the tombstones are committed; the worker publishes them
            pass
        retired = uris
        # A mirrored copy writes no audit row, as `source_sync.retire`'s does not: the log
        # outlives an erasure, and the copy is only for the readers its access admits.
        if item.home == item.namespace:
            await audit.emit(
                "knowledge.delete",
                org=item.org,
                namespace=item.namespace,
                # The caller in a request of its own (a removal, a worker's commit), the
                # sync worker in a pass.
                actor=writer_actor(SYNC_WORKER_ACTOR),
                subject={
                    "source_id": item.source_id,
                    "source_name": item.name,
                    "documents": len(uris),
                    "reason": item.reason,
                    "pass_id": pass_id,
                    **decided.subject(),
                    "address_sha256s": [address_sha256(uri) for uri in uris],
                },
            )
    except (LegalHoldError, HoldsUnreadableError) as e:  # a hold placed since the read
        log.info("source %s: copies kept: %s", item.source_id, e.code)
    finally:
        # After the audit row, which a deleted document's reason matches to its
        # tombstone, and on any failure too: no candidate of the page stays open.
        await document_removals.settle_retiring(rows, retired)


def _assigned_entry(src: KnowledgeSource) -> queue.Retirement:
    """A queue entry naming the assigned source `src`, with its namespace as home;
    `copies_left_at` sets another home."""
    return queue.Retirement(
        src.org, src.namespace, src.name, src.source_id, src.kind, src.namespace
    )


async def _in_request[T](
    item: queue.Retirement, doing: str, work: Callable[[], Awaitable[T]]
) -> T | None:
    """What `work` answers, run by a removal's own request under the removed source's turn
    lease and its governance removal (`_retirement`), as the worker runs it; None when it
    did not finish. A held lease (a sync turn, or the worker already at it) is no error,
    and neither is a lease or a step that fails: the worker finishes from what the removal
    recorded."""
    try:
        async with leases.cluster_lease(
            turn_lease_name(item.org, item.namespace, item.name), ttl_s=TURN_LEASE_TTL_S
        ):
            async with _retirement(item):
                return await work()
    except leases.LeaseBusy:
        return None
    except Exception as e:  # noqa: BLE001 — the removal is committed; the worker finishes it
        log.warning("knowledge.source.remove: %s %s stopped: %s", doing, item.source_id, e)
        return None


async def retire_removed(src: KnowledgeSource) -> int:
    """What a removal does for an assigned source once its row is inactive and its entry
    queued: retire its copies for at most REQUEST_SECONDS (`_in_request`), and answer how
    many are still live (`copies_left`)."""
    item = _assigned_entry(src)
    deadline = time.monotonic() + REQUEST_SECONDS
    await _in_request(
        item,
        "retiring",
        lambda: retire_copies(item, lambda: time.monotonic() >= deadline, decided_of(item, src)),
    )
    return await copies_left(item)


async def remove_removed(src: KnowledgeSource, change: Change, *, assigned: bool) -> int:
    """What a removal with its documents does once its change is written and its row
    inactive: remove its copies for good (`remove_for_good`) for at most REQUEST_SECONDS
    (`_in_request`), and answer how many live ones are left that no legal hold keeps.
    `src` is the source whose `home` holds the copies, or one assigned to a worker
    subject, whose copies are in its key range at each of its homes."""
    uploaded = is_assigned(src)
    # The entry names the source for the turn lease and the governance journal alone: a
    # namespace source queues none, and `remove_for_good` reads where the copies live
    # from `src`, never from the entry.
    item = (
        _assigned_entry(src)
        if uploaded
        else queue.Retirement(
            src.org, src.namespace, src.name, src.source_id, src.kind, home(src)[0]
        )
    )
    decided = document_removals.decided_for(src, RECORDED[queue.REMOVED][1])
    out = await _in_request(
        item,
        "removing",
        lambda: remove_for_good(src, change, decided=decided, assigned=assigned, uploaded=uploaded),
    )
    if uploaded:
        homes = await mirrors.assigned_homes(src)
        left = sum([await copies_left_at(src, at) for at in homes])
    else:
        with sequential_reads():
            left = await store.count_documents(src.org, *home(src))
    return max(0, left - (out.held if out is not None else 0))


async def copies_left(item: queue.Retirement) -> int:
    """How many live copies the assigned source `item` names holds. Under the Postgres
    authority the count adds the copies whose newest commit has not reached ClickHouse
    yet. It can count a copy twice (one published between the two ClickHouse reads) or
    count one whose tombstone is not yet published; past ASSIGNED_PAGE owed copies it is
    a lower bound."""
    with sequential_reads():
        # Postgres first: once it names nothing owed, every copy that was owed is in
        # ClickHouse, so the count sees it.
        owed = set(await _owed(item, "", ASSIGNED_PAGE))
        if owed:
            owed -= set(
                await store.assigned_held(item.org, item.home, item.source_id, sorted(owed))
            )
        live = await store.count_assigned_copies(item.org, item.home, item.source_id)
    return live + len(owed)


async def copies_left_at(src: KnowledgeSource, home: str) -> int:
    """How many live copies the assigned source `src` holds at `home`, one of the places
    they can live (`mirrors.assigned_homes`), as `copies_left` counts them."""
    return await copies_left(dataclasses.replace(_assigned_entry(src), home=home))


async def holding_at(org: str, home: str, source_ids: Sequence[str]) -> set[str]:
    """Which of the assigned sources `source_ids` hold a live copy at `home`, as
    `copies_left` counts them, for all of them at once: one Postgres read of those with a
    copy owed, then one ClickHouse count of the others' copies
    (`store.count_copies_by_source`). A copy owed is held whether ClickHouse holds it yet
    or not, so a source with one needs no count."""
    ranges = {assigned_prefix(source_id): source_id for source_id in source_ids}
    with sequential_reads():
        # Postgres first, as `copies_left` reads it.
        owed = await documents.prefixes_owed(org, home, sorted(ranges), SYNC_WORKER_ACTOR)
        held = {ranges[prefix] for prefix in owed}
        counted = await store.count_copies_by_source(
            org, home, [source_id for source_id in ranges.values() if source_id not in held]
        )
    return held | counted.keys()


async def copies_at(item: queue.Retirement, uris: list[str]) -> list[str]:
    """Which of `uris`, each an address of the assigned source `item` names, are its live
    copies, in address order: those ClickHouse holds and, under the Postgres authority,
    those whose newest commit has not reached ClickHouse yet."""
    # Postgres first: a copy it no longer names as owed is in ClickHouse by then.
    owed = await documents.copies_owed_at(item.org, item.home, uris, SYNC_WORKER_ACTOR)
    with sequential_reads():  # a replica behind an upload would say not held
        held = await store.assigned_held(item.org, item.home, item.source_id, uris)
    return sorted({*owed, *held})


def _aged(item: queue.Retirement) -> bool:
    """Whether a write sent before the entry was queued has landed by now: the entry is
    older than a sync turn's bound plus one statement's."""
    age = utc_now() - datetime.fromisoformat(item.queued_at)
    bound = settings.knowledge_source_sync_max_pass_seconds + CLEAR_MARGIN_SECONDS
    return age.total_seconds() > bound


def _uploaded(item: queue.Retirement, current: KnowledgeSource | None) -> bool:
    """Whether the copies `item` retires are a worker's uploads: the registration of its
    source id, `current`, is an assignment, mirrored or not."""
    return current is not None and current.source_id == item.source_id and is_assigned(current)


async def _settled(item: queue.Retirement, current: KnowledgeSource | None) -> bool:
    """Whether nothing of the source is left to retire; `current` is the latest
    registration of its name. The caller holds the sources lease and reads
    sequentially."""
    if item.assigned:
        # An empty range alone does not clear the entry: an upload in flight at the
        # removal lands after it, so the entry also outlives a sync turn. Under the
        # Postgres authority nothing of the range may still wait on its publication,
        # a tombstone included: the live commit under it would land with nothing over
        # it. Postgres first, as a publication lands in ClickHouse before it settles.
        if not _aged(item) or await _owed(item, "", 1, tombstones=True):
            return False
        return not await store.assigned_copies(item.org, item.namespace, item.source_id, "", 1)
    # A mirrored assignment's copies are uploads too, each a request of its own, which
    # the turn's lease does not hold: the entry outlives a sync turn as above.
    if _uploaded(item, current) and item.queued_at and not _aged(item):
        return False
    if await store.count_documents(item.org, *home(item.source())):
        return False
    if await documents.publications_owed(item.org, item.home, mirror_uri_suffix(item.source_id)):
        _failure()
        return False
    return True


async def _finish(item: queue.Retirement) -> None:
    async with source_ops.sources_lease(item.org, item.namespace):
        with sequential_reads():
            await source_ops._require_no_erasure(item.org, item.namespace)
            if not await queue.pending(item):
                return
            current = await store.latest_source(item.org, item.namespace, item.name)
            if _blocks_retirement(item, current):
                return
            if not await _settled(item, current):
                return
        if current is not None and current.source_id == item.source_id and current.pending_delete:
            await store.insert_source(dataclasses.replace(current, pending_delete=False))
        await queue.write(item, pending=False)
