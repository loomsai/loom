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
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from server.code.app.index.pass_budget import PassBudget
from server.core import leases, pg
from server.core.ch import sequential_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput
from server.knowledge.app import document_removals, legal_holds, private_sync, source_sync, writes
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_prefix,
    decode_assigned_source,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.removals import RETIREMENT_QUEUE
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    home,
    is_assigned,
    json_object,
    mirror_uri_suffix,
    turn_lease_name,
)
from server.knowledge.store import documents
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as store
from server.knowledge.store.document_removals import WHERE_MAX
from server.llm import customer
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit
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
    nobody has verified them for more than a day. Each is one page of the scan, so on a
    deployment with more assigned sources than a page it is not a total."""

    silent: int = 0
    waiting: int = 0
    silent_over_day: int = 0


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
        # they count assigned sources, whose copies live in their own namespace, never a
        # mirror's. Declared on every pass, a failed one's and zeros included, so a
        # count of 0 says a pass ran and saw none.
        pass_context.public_counts(
            expired_silent=found.silent,
            expired_waiting=found.waiting,
            silent_over_day=found.silent_over_day,
        )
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
                turn_lease_name(item.org, item.namespace, item.name), ttl_s=120.0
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
    lease before its namespace's sources lease is taken. A page, state, copy or lease
    read that fails ends the scan where it stands and queues nothing more: a state that
    cannot be read is never taken for one that is missing."""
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
            at = (rows[-1].org_cursor, namespace, rows[-1].name)
            if budget.exhausted():
                return at
    except Exception:  # noqa: BLE001 — a failed read expires nothing; the queue still runs
        _failure()
        return at
    return at if len(page) >= store.ASSIGNED_PAGE_SIZE else _SCAN_START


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
        if not await store.assigned_copies(row.org, row.namespace, row.source_id, "", 1):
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
    if item.assigned:
        # Pages of the bulk delete's size inside the pass's time, not the per-pass
        # document count: the copies stay readable until they are tombstoned.
        if not await retire_copies(item, run.budget.exhausted):
            return
    else:
        src = item.source()
        for doc in await store.source_documents(item.org, *home(src)):
            if run.spent():
                return
            pass_context.check_stop()
            run.left -= 1
            await source_sync.retire(src, str(doc["source_uri"]))
    await _finish(item)


# The restorable cause and change id of the deferral a legal hold makes of a copy the
# reason retires. The queue's own (change id RETIREMENT_QUEUE) are cancelled by the release leg,
# since the queue deletes the copy once nothing holds it; a reported copy has no queue
# entry, so the leg retires it. EXCLUDED writes none: every claim retires an excluded copy
# again.
_DEFERRAL: Mapping[str, tuple[str, str]] = {
    queue.REMOVED: ("source_retired", RETIREMENT_QUEUE),
    queue.EXPIRED: ("copy_expired", RETIREMENT_QUEUE),
    queue.REVOKED: ("copy_expired", RETIREMENT_QUEUE),
    queue.REPORTED: ("store_retired", ""),
}


@dataclass(slots=True)
class Deferrals:
    """The deferrals of one item's held copies across the pages of one pass or commit:
    one record an address, never one a pass. The item's deferred records are read on
    its first held copy, every page, once."""

    item: queue.Retirement
    cause: str
    change_id: str
    pass_id: str = field(default_factory=lambda: "p_" + uuid.uuid4().hex[:12])
    known: set[str] | None = None

    @classmethod
    def of(cls, item: queue.Retirement) -> Deferrals | None:
        """The memo of an item whose reason defers; None for one that writes none."""
        found = _DEFERRAL.get(item.reason)
        return None if found is None else cls(item, *found)

    async def defer(self, held: Mapping[str, tuple[int, ...]]) -> int:
        """A deferral for each held copy (address -> its holds) without one yet."""
        item = self.item
        if self.known is None:
            self.known = set()
            after = ("", "")
            while page := await document_removals.removals_where(
                item.org,
                item.namespace,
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
            item.namespace,
            todo,
            cause=self.cause,
            source_name=item.name,
            pass_id=self.pass_id,
            actor=SYNC_WORKER_ACTOR,
            change_id=self.change_id,
        )
        self.known |= set(todo)
        return written


async def retire_copies(item: queue.Retirement, spent: Callable[[], bool]) -> bool:
    """Retire the live copies of an assigned source, a page of its key range at a time:
    one commit and one audit row a page, never a row a document. True once a page ends
    the range, False when `spent()` stopped it first. Under the Postgres authority the
    range also covers the copies whose newest commit has not reached ClickHouse yet. The
    caller holds the source's turn lease."""

    async def published(after: str) -> list[str]:
        with sequential_reads():  # a replica behind an upload would end the range early
            return await store.assigned_copies(
                item.org, item.namespace, item.source_id, after, ASSIGNED_PAGE
            )

    async def owed(after: str) -> list[str]:
        return await _owed(item, after, ASSIGNED_PAGE)

    # ClickHouse first: a copy it lists whose newest commit is also owed is tombstoned
    # over that commit, so the read of what is owed no longer names it.
    records = Deferrals.of(item)
    if not await _retire_pages(item, published, spent, records):
        return False
    if not pg.enabled():
        return True  # ClickHouse holds every copy
    if spent():  # the ClickHouse pass can end on a short page past the bound
        return False
    return await _retire_pages(item, owed, spent, records)


async def _retire_pages(
    item: queue.Retirement,
    read: Callable[[str], Awaitable[list[str]]],
    spent: Callable[[], bool],
    records: Deferrals | None,
) -> bool:
    after = ""
    while True:
        uris = await read(after)
        if not uris:
            return True
        pass_context.check_stop()
        await retire_listed(item, uris, records=records)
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
        item.namespace,
        assigned_prefix(item.source_id),
        SYNC_WORKER_ACTOR,
        after,
        limit,
        tombstones=tombstones,
    )


async def retire_listed(
    item: queue.Retirement, uris: list[str], *, records: Deferrals | None = None
) -> None:
    """Retire the copies at `uris`, each a live copy of the source `item` names,
    ASSIGNED_PAGE at most: one commit and one audit row, which names the source, the
    count, `item.reason` and the sha256 of each address retired, never an address. The
    caller holds the source's turn lease, or retires what the source's exclusion list
    names, where the next claim retires a copy an upload in flight writes back. A copy
    under legal hold is kept, with a deferral through `records` when given, and unread
    holds keep every copy: the queue retries until nothing holds a copy, and the release
    leg runs a reported copy's deferral."""
    try:
        held = await legal_holds.held_documents(item.org, item.namespace, uris)
    except HoldsUnreadable as e:
        log.warning("source %s: legal holds unread, no copy retired: %s", item.source_id, e)
        return
    if records is not None and held:
        await records.defer(held)
    uris = [uri for uri in uris if uri not in held]
    if not uris:
        return
    try:
        await writes.handle_knowledge_bulk_delete(
            KnowledgeBulkDeleteInput(org=item.org, namespace=item.namespace, source_uris=uris),
            review_route="internal:source-retire",
        )
    except PublicationPending:  # the tombstones are committed; the worker publishes them
        pass
    except (LegalHoldError, HoldsUnreadableError) as e:  # a hold placed since the read
        log.info("source %s: copies kept: %s", item.source_id, e.code)
        return
    await audit.emit(
        "knowledge.delete",
        org=item.org,
        namespace=item.namespace,
        # The caller in a request of its own (a removal, a worker's commit), the sync
        # worker in a pass.
        actor=writer_actor(SYNC_WORKER_ACTOR),
        subject={
            "source_id": item.source_id,
            "source_name": item.name,
            "documents": len(uris),
            "reason": item.reason,
            "address_sha256s": [address_sha256(uri) for uri in uris],
        },
    )


async def retire_removed(src: KnowledgeSource) -> int:
    """What a removal does for an assigned source once its row is inactive and its entry
    queued: retire its copies for at most REQUEST_SECONDS under its turn lease, as the
    worker does, and answer how many are still live (`copies_left`). A held lease (a
    sync turn, or the worker already retiring) is no error, and neither is a lease or a
    page that fails: the worker finishes from the entry."""
    item = queue.Retirement(
        src.org, src.namespace, src.name, src.source_id, src.kind, src.namespace
    )
    deadline = time.monotonic() + REQUEST_SECONDS
    try:
        async with leases.cluster_lease(
            turn_lease_name(src.org, src.namespace, src.name), ttl_s=120.0
        ):
            await retire_copies(item, lambda: time.monotonic() >= deadline)
    except leases.LeaseBusy:
        pass
    except Exception as e:  # noqa: BLE001 — the removal is committed; the worker retires the rest
        log.warning("knowledge.source.remove: retiring %s stopped: %s", src.source_id, e)
    return await copies_left(item)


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
                await store.assigned_held(item.org, item.namespace, item.source_id, sorted(owed))
            )
        live = await store.count_assigned_copies(item.org, item.namespace, item.source_id)
    return live + len(owed)


async def copies_at(item: queue.Retirement, uris: list[str]) -> list[str]:
    """Which of `uris`, each an address of the assigned source `item` names, are its live
    copies, in address order: those ClickHouse holds and, under the Postgres authority,
    those whose newest commit has not reached ClickHouse yet."""
    # Postgres first: a copy it no longer names as owed is in ClickHouse by then.
    owed = await documents.copies_owed_at(item.org, item.namespace, uris, SYNC_WORKER_ACTOR)
    with sequential_reads():  # a replica behind an upload would say not held
        held = await store.assigned_held(item.org, item.namespace, item.source_id, uris)
    return sorted({*owed, *held})


def _aged(item: queue.Retirement) -> bool:
    """Whether a write sent before the entry was queued has landed by now: the entry is
    older than a sync turn's bound plus one statement's."""
    age = utc_now() - datetime.fromisoformat(item.queued_at)
    bound = settings.knowledge_source_sync_max_pass_seconds + CLEAR_MARGIN_SECONDS
    return age.total_seconds() > bound


async def _settled(item: queue.Retirement) -> bool:
    """Whether nothing of the source is left to retire. The caller holds the sources
    lease and reads sequentially."""
    if item.assigned:
        # An empty range alone does not clear the entry: an upload in flight at the
        # removal lands after it, so the entry also outlives a sync turn. Under the
        # Postgres authority nothing of the range may still wait on its publication,
        # a tombstone included: the live commit under it would land with nothing over
        # it. Postgres first, as a publication lands in ClickHouse before it settles.
        if not _aged(item) or await _owed(item, "", 1, tombstones=True):
            return False
        return not await store.assigned_copies(item.org, item.namespace, item.source_id, "", 1)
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
            if not await _settled(item):
                return
        if current is not None and current.source_id == item.source_id and current.pending_delete:
            await store.insert_source(dataclasses.replace(current, pending_delete=False))
        await queue.write(item, pending=False)
