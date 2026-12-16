"""Purge of documents removed for privacy (docs/architecture/decision-lineage.md, "Purge"):
every version and copy of each document whose privacy record reads `removed`, within 24
hours of its removal.

A pass walks the records in state `removed` org-wide, in key order from the pass cursor,
one page of `PAGE` records, and purges them in batches of at most `BATCH_DOCUMENTS`
addresses of one namespace (`document_purge.purge_documents`, a whole purge naming the
`doc_id` each record removed and when). A batch's vector copies join the namespace's
purge window, closed no later than its oldest removal plus `PURGE_DUE_BY`. A live head
still carrying a removed `doc_id` (a removal that stopped before its tombstone, a restore
that raced it) is tombstoned again and purged in the same batch. Only the addresses whose
residue reads clean are written `purged`, with their `knowledge.document.purged` audit
rows; the rest stay `removed` for the next walk.

A batch that raises (a bucket that refuses a delete, a legal hold that refuses the
tombstone, a store error) is noted on the pass and counted `left`: its records stay
`removed`, the cursor moves past it and the batches after it run, so one namespace never
holds back every org after it in the walk. A walk that ends with a failed batch waits
the interval before it reads that batch's records again.

**Bounds.** At most `MAX_BATCHES` batches a pass, and none started past `BUDGET_SHARE`
of the pass deadline. Before each batch the pass reads `system.mutations` and ends while a
purged table's mutation is unfinished, as `knowledge_retired_purge` does: from the first
batch on, its own unwaited postings delete is left out. A pass cut by its batch bound,
its page or its deadline leaves its cursor at the last batch handled and marks itself
behind, a failed batch or not, so the next pass runs
`knowledge_document_purge_behind_interval_seconds` later; one stopped by another
writer's mutation keeps its cursor and waits its interval.

**Finished records.** After its batches, a pass deletes the finished records (purged,
cancelled, a released restorable deferral) 120 days after they changed, every version by
literal key (`_clear_finished`); the selection reads every org's records, so it runs at
most every `SWEEP_EVERY_S`, and its deletes about daily. A failed selection or delete of
finished records runs again at the next pass, which waits the interval even when behind.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import Any, Final

from server.core.ch import set_query_tag
from server.core.logging_config import log_value
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.app import document_removals, document_state, legal_holds, removal_audit
from server.knowledge.app.removal_audit import RemovedRow
from server.knowledge.domain.legal_holds import HoldsUnreadable, source_names_of
from server.knowledge.domain.removals import PURGE_ACTOR, Removal
from server.knowledge.store import document_purge
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store.document_purge import PurgeResult
from server.observability import metrics, metrics_gauges
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "knowledge_document_purge"
BATCH_DOCUMENTS: Final = document_purge.MAX_ADDRESSES  # not a setting: purge_documents' bound
MAX_BATCHES: Final = 16  # not a setting: bounds the statements one pass sends
PAGE: Final = MAX_BATCHES * BATCH_DOCUMENTS + 1  # the extra record tells a full page
# The share of the pass deadline spent starting batches: the rest is for the one in hand.
BUDGET_SHARE: Final = 0.8  # not a setting: derived from the pass deadline
# The finished-records selection runs at most this often unless the last one filled its page.
# not a setting: that selection reads every org's records whole
SWEEP_EVERY_S: Final = 6 * 3600
START: Final = ("", "", "", "")

Walk = tuple[str, str, str, str]  # (org, namespace, address_sha256, removal_id)


@dataclass(frozen=True, slots=True)
class Swept:
    """The finished-records part of the pass cursor."""

    at: int = 0  # epoch seconds of the last selection; 0 never
    full: bool = False  # the last selection filled its page


def _cursor(text: str) -> tuple[Walk, Swept]:
    """The walk key and the sweep a cursor holds; the start and no sweep for an empty or
    unreadable one."""
    try:
        held = json.loads(text)
        org, namespace, address, removal_id = held["after"]
        after = (str(org), str(namespace), str(address), str(removal_id))
        return after, Swept(at=int(held.get("swept_at") or 0), full=bool(held.get("full")))
    except (TypeError, ValueError, KeyError, AttributeError):
        return START, Swept()


def _encode(after: Walk, swept: Swept) -> str:
    """The cursor: compact JSON, about 410 characters for names of 128, under
    `pass_context.MAX_CURSOR`."""
    return json.dumps(
        {"after": list(after), "swept_at": swept.at, "full": int(swept.full)},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _batches(
    records: Sequence[tuple[str, str, Removal]],
) -> list[tuple[tuple[str, str], list[Removal]]]:
    """The walk's records in batches: one closes at a namespace change or before its
    `BATCH_DOCUMENTS + 1`st address; an address's records stay in one batch."""
    out: list[tuple[tuple[str, str], list[Removal]]] = []
    for scope, rows in groupby(records, key=lambda r: (r[0], r[1])):
        batch: list[Removal] = []
        uris: set[str] = set()
        for _, _, record in rows:
            if record.source_uri not in uris and len(uris) == BATCH_DOCUMENTS:
                out.append((scope, batch))
                batch, uris = [], set()
            batch.append(record)
            uris.add(record.source_uri)
        if batch:
            out.append((scope, batch))
    return out


def _doc_ids_by_uri(group: Sequence[Removal]) -> dict[str, set[str]]:
    """The doc_ids each address's records removed; '' for a record of a row with none."""
    out: dict[str, set[str]] = {}
    for r in group:
        out.setdefault(r.source_uri, set()).add(r.doc_id)
    return out


def _removed_at(group: Sequence[Removal]) -> dict[str, datetime]:
    """Each address's newest removal time: an ingestion or a draft written since is a new
    write, which the purge leaves."""
    out: dict[str, datetime] = {}
    for r in group:
        at = r.changed_at
        if at is not None and (r.source_uri not in out or at > out[r.source_uri]):
            out[r.source_uri] = at
    return out


def _merged(first: PurgeResult, second: PurgeResult) -> PurgeResult:
    """A batch's purge with its second call for the addresses tombstoned again."""
    return PurgeResult(
        done=first.done + second.done,
        left=[u for u in first.left if u not in first.unremoved] + second.left,
        statements=first.statements + second.statements,
        unremoved=second.unremoved,
    )


def _rows(org: str, namespace: str, group: Sequence[Removal], uris: set[str]) -> list[RemovedRow]:
    seen: set[str] = set()
    rows = []
    for r in group:
        if r.source_uri in uris and r.source_uri not in seen:
            seen.add(r.source_uri)
            rows.append(
                RemovedRow(
                    org=org,
                    namespace=namespace,
                    source_uri=r.source_uri,
                    item_type=r.item_type,
                    item_time=r.item_time,
                    cause=r.cause,
                    source_name=r.source_name,
                )
            )
    return rows


async def _defer_held(
    org: str, namespace: str, group: list[Removal], pass_id: str
) -> tuple[list[Removal], int]:
    """The records of `group` no active hold covers, and the addresses deferred: a record
    a hold covers (by every source tag of its head, the record's source, or its address)
    is written `deferred` with the holds' numbers and its `knowledge.document.deferred`
    audit row. HoldsUnreadable when the holds cannot be read."""
    held = await legal_holds.held_set(org, namespace)
    if held.empty() or not group:
        return group, 0
    facts = await document_state.head_facts(org, namespace, sorted({r.source_uri for r in group}))
    by_holds: dict[tuple[int, ...], list[Removal]] = {}
    for r in group:
        head = facts.get(r.source_uri)
        names = set(source_names_of(head.tags if head is not None else ()))
        if nos := held.covers(names | ({r.source_name} if r.source_name else set()), r.source_uri):
            by_holds.setdefault(nos, []).append(r)
    if not by_holds:
        return group, 0
    deferred: list[Removal] = []
    for nos, records in by_holds.items():
        deferred += await document_removals.set_state(
            org, namespace, records, "deferred", hold_ids=nos, pass_id=pass_id
        )
    covered = {r.source_uri for records in by_holds.values() for r in records}
    await removal_audit.audit_removed(
        _rows(org, namespace, deferred, {r.source_uri for r in deferred}),
        event_type=removal_audit.DEFERRED,
        pass_id=pass_id,
        actor=PURGE_ACTOR,
    )
    return [r for r in group if r.source_uri not in covered], len(covered)


async def _purge_batch(
    org: str, namespace: str, group: list[Removal], pass_id: str
) -> tuple[int, int, int]:
    """One batch: defer what a legal hold covers, purge, repair what is still live,
    check the residue, record. Answers (purged, left, deferred); a namespace whose holds
    cannot be read purges nothing and counts its addresses deferred."""
    try:
        group, deferred = await _defer_held(org, namespace, group, pass_id)
    except HoldsUnreadable as e:
        log.warning(
            "knowledge_document_purge: legal holds of %s/%s unread, nothing purged there: %s",
            log_value(org),
            log_value(namespace),
            e,
        )
        return 0, 0, len({r.source_uri for r in group})
    if not group:
        return 0, 0, deferred
    uris = sorted({r.source_uri for r in group})
    removed_ids, removed_at = _doc_ids_by_uri(group), _removed_at(group)
    stamps = [r.changed_at for r in group if r.changed_at is not None]
    due_by = min(stamps) + PURGE_DUE_BY if stamps else None
    result = await document_purge.purge_documents(
        org,
        namespace,
        uris,
        removed_doc_ids=removed_ids,
        removed_at=removed_at,
        vectors="window",
        due_by=due_by,
    )
    more = 0  # addresses a hold placed since the batch began defers before the repair
    if result.unremoved:
        unremoved = set(result.unremoved)
        again = [r for r in group if r.source_uri in unremoved]
        try:
            again, more = await _defer_held(org, namespace, again, pass_id)
        except HoldsUnreadable:
            again = []  # left `removed` for the next walk
        if again and await document_removals.tombstone_again(
            org, namespace, again, actor=PURGE_ACTOR, pass_id=pass_id
        ):
            second = await document_purge.purge_documents(
                org,
                namespace,
                sorted({r.source_uri for r in again}),
                removed_doc_ids=removed_ids,
                removed_at=removed_at,
                vectors="window",
                due_by=due_by,
            )
            result = _merged(result, second)
    left = await document_purge.residue_by_uri(
        org, namespace, result.done, removed_doc_ids=removed_ids, removed_at=removed_at
    )
    clean = {u for u in result.done if not any(left.get(u, {}).values())}
    # a record another writer moved since the walk read it (a hold's deferral) is left
    written = await document_removals.set_state(
        org, namespace, [r for r in group if r.source_uri in clean], "purged", pass_id=pass_id
    )
    purged = {r.source_uri for r in written}
    await removal_audit.audit_removed(
        _rows(org, namespace, group, purged),
        event_type=removal_audit.PURGED,
        pass_id=pass_id,
        actor=PURGE_ACTOR,
    )
    unpurged = len(uris) - len(purged) - more
    metrics.record_document_purge(purged=len(purged), left=unpurged)
    return len(purged), unpurged, deferred + more


async def _batch_or_left(
    org: str, namespace: str, group: list[Removal], pass_id: str
) -> tuple[int, int, int]:
    """`_purge_batch`; for a batch that raised, none purged and its addresses left: noted
    on the pass, its records still `removed` for the next walk."""
    try:
        return await _purge_batch(org, namespace, group, pass_id)
    # PassStopped is a BaseException and passes through.
    except Exception as e:  # noqa: BLE001 — one batch must not hold back every later org's purge
        pass_context.note_failure(e, "document purge batch")
        log.warning(
            "knowledge_document_purge: a batch of %s/%s failed: %s",
            log_value(org),
            log_value(namespace),
            type(e).__name__,
        )
        left = len({r.source_uri for r in group})
        metrics.record_document_purge(purged=0, left=left)
        return 0, left, 0


def _by_namespace(
    page: Sequence[removals_store.FinishedKey],
) -> Iterator[tuple[tuple[str, str], list[removals_store.FinishedKey]]]:
    """The page's keys by (org, namespace), in sort order."""
    ordered = sorted(page, key=lambda k: (k.org, k.namespace, k.address_sha256, k.removal_id))
    for scope, keys in groupby(ordered, key=lambda k: (k.org, k.namespace)):
        yield scope, list(keys)


async def _clear_finished(swept: Swept) -> tuple[int, Swept, bool]:
    """Finished removal records leave 120 days after `changed_at`, every version by
    literal key (no TTL). One selection at most every `SWEEP_EVERY_S`, or at the next
    pass when the last one filled its page; its page is deleted only when it holds
    `FINISHED_MIN_KEYS` keys or a key `FINISHED_OVERDUE` past the cutoff, so the deletes
    run about daily, not every pass. Answers the records cleared, the sweep, and False
    when the selection or a delete failed, noted on the pass."""
    now = int(time.time())
    if not swept.full and now - swept.at < SWEEP_EVERY_S:
        return 0, swept, True
    try:
        pass_context.check_stop()
        cut, page = await removals_store.expired_finished_keys()
        done = Swept(at=now, full=len(page) >= removals_store.FINISHED_PAGE)
        overdue = bool(page) and page[0].changed_at < cut - removals_store.FINISHED_OVERDUE
        if len(page) < removals_store.FINISHED_MIN_KEYS and not overdue:
            return 0, done, True
        cleared = 0
        for (org, namespace), keys in _by_namespace(page):
            cleared += await removals_store.delete_finished(
                org, namespace, [(k.address_sha256, k.removal_id) for k in keys], cut=cut
            )
        return cleared, done, True
    # PassStopped is a BaseException and passes through.
    except Exception as e:  # noqa: BLE001 — the pass's purge counts and cursor must still be recorded
        pass_context.note_failure(e, "finished removal records")
        return 0, swept, False


async def run_pass() -> dict[str, Any]:
    from server.workers.registry import pass_deadline_seconds

    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        # First, so a pass that returns early still publishes it.
        metrics_gauges.set_purge_lag(await removals_store.oldest_removed_age_s())
        until = time.monotonic() + pass_deadline_seconds(WORKER) * BUDGET_SHARE
        after, swept = _cursor(pass_context.resume_cursor())
        due = await removals_store.due_for_purge(after, PAGE)
        batches = _batches(due[: PAGE - 1])
        counts: Counter[str] = Counter()
        stopped, handled = "", 0
        postings_sent = False
        pass_id = "p_" + uuid.uuid4().hex[:12]
        for (org, namespace), group in batches[:MAX_BATCHES]:
            pass_context.check_stop()
            if time.monotonic() >= until:
                stopped = "deadline"
                break
            if await document_purge.unfinished_mutations(postings=not postings_sent):
                stopped = "mutations"
                break
            postings_sent = True
            purged, left, deferred = await _batch_or_left(org, namespace, group, pass_id)
            counts["purged"] += purged
            counts["left"] += left
            counts["deferred"] += deferred
            handled += 1
            last = group[-1]
            after = (org, namespace, last.address_sha256, last.removal_id)
            pass_context.set_cursor(_encode(after, swept))
        cleared, swept, swept_ok = await _clear_finished(swept)
        counts["records_cleared"] += cleared
        pass_context.set_cursor(_encode(after, swept))
        if stopped == "mutations" and not handled:
            pass_context.mark_idle()
            pass_context.public_counts(records_cleared=counts["records_cleared"])
            rec.outcome = {"idle": "mutations", "records_cleared": counts["records_cleared"]}
            return rec.outcome
        if handled == len(batches) and len(due) < PAGE:
            # The start is a key too, never an empty cursor (`knowledge_retired_purge`).
            pass_context.set_cursor(_encode(START, swept))
        elif stopped != "mutations":
            # The cursor moved past every batch handled, a failed one included. A failed
            # selection or delete of finished records, run again at the next pass, keeps
            # the interval: the selection reads every org's records.
            pass_context.mark_behind(despite_failures=swept_ok)
        if not batches and not cleared:
            pass_context.mark_idle()
        public = {k: counts[k] for k in ("purged", "deferred", "left", "records_cleared")}
        pass_context.public_counts(**public)
        rec.outcome = {**public, **({"stopped": stopped} if stopped else {})}
        if handled:
            log.info(
                "knowledge_document_purge: %d documents purged, %d left, stopped=%r",
                counts["purged"],
                counts["left"],
                stopped,
            )
        return rec.outcome
