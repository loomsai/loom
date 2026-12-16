"""Retention backfill worker: sets every row's retention stamps from the directory before
a table's TTL reads them, then lets the reconcile pass switch that table to the clause
that reads them.

It starts once no live process runs a build older than this release, and walks each
(table, stamp) the table's clause would read that has no finished marker, one range at
a time: it records the range and a tag on the marker, submits the range's ALTER UPDATE,
finds it by that tag at a later pass, then records each namespace and org default of the
range whose change the statement covered in the restamp ledger and moves the marker's
resume point to the range's end. A change the statement may not have seen stays
pending, for the restamp worker. A leader change, a crash or a rerun resumes at the
marker, and a range sent twice writes the same values. A process of an older build that
joins later sends every table back to the start: it trusts no stamp that build wrote.
Until the walk finishes again, the table keeps the clause that names each namespace,
which carries the org defaults (`retention_overrides.compute_alters`).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import timedelta
from typing import Any

from server.core.ch import get_client, statement_timeout
from server.core.datetimes import naive_utc_now
from server.core.retention_stamps import EPOCH, read_time
from server.erasure.domain.retention_restamp import Entry
from server.erasure.store import retention_backfill as store
from server.erasure.store import retention_recalc as ledger
from server.erasure.store.mutations import (
    MutationFailed,
    kill_mutation,
    latest_mutation,
    submit_mutation,
)
from server.erasure.workers.retention_recalc import ledger_turn
from server.settings import settings
from server.storage import retention_overrides, retention_state
from server.workers.status import record_pass

log = logging.getLogger(__name__)


async def run_pass() -> dict[str, Any]:
    """One pass over every (table, stamp) whose backfill has not finished. The
    supervisor runs it only in the lease holder; on a ClickHouse-only deployment it
    does nothing (`retention_state.stamped_clauses`)."""
    async with ledger_turn:
        return await _run_pass()


async def _run_pass() -> dict[str, Any]:
    with record_pass("retention_backfill") as rec:
        if not retention_state.stamped_clauses():
            rec.outcome = {"skipped": "the TTL clauses name each namespace"}
            return rec.outcome
        ch = get_client()
        markers = await store.markers(ch=ch)
        # An older build's writers stamp without the send deadline, and its
        # namespace.register writes no retention_lengthened_at: a walk that started
        # before its last beat starts again once it is gone, whoever held the lease.
        since = await retention_state.walks_trusted_after(ch)
        for key, marker in list(markers.items()):
            if marker.started_at > EPOCH and (since is None or marker.started_at <= since):
                markers[key] = store.Marker(*key)
                await store.write_marker(markers[key], ch=ch)
        if since is None:
            rec.outcome = {"waiting": "a process of an older build is live or just stopped"}
            return rec.outcome
        warm = await retention_overrides.warm_volume_tables(ch, settings)
        wanted = {
            (t.table, stamp)
            for t in retention_overrides.TARGETS
            for stamp in retention_overrides.stamp_targets(t.table, warm)
        }
        outcome: dict[str, Any] = {}
        failed: Exception | None = None
        for key, marker in markers.items():
            if key not in wanted and marker.started_at > EPOCH:
                # Restamps stop keeping this stamp current: a later re-entry backfills it
                # again.
                await store.write_marker(store.Marker(*key), ch=ch)
        for table, stamp in sorted(wanted):
            marker = markers.get((table, stamp)) or store.Marker(table, stamp)
            if marker.finished:
                continue
            try:
                outcome[f"{table}:{stamp}"] = await backfill_step(ch, marker)
            except Exception as e:  # one table must not stop the others
                log.exception("retention_backfill: %s %s", table, stamp)
                outcome[f"{table}:{stamp}"] = "failed"
                failed = failed or e
        pending = len([k for k in wanted if not markers.get(k, store.Marker(*k)).finished])
        retention_state.publish(
            "retention_backfill", "backfill_pending_tables", {(): float(pending)}
        )
        rec.outcome = outcome
        if failed is not None:
            raise failed
    return outcome


async def backfill_step(ch: Any, marker: store.Marker) -> str:
    """Advance one (table, stamp): look at the range statement in flight, and once it
    finished record what it covered and move past it, then submit the next one."""
    if marker.started_at == EPOCH:
        marker = replace(marker, started_at=naive_utc_now())
        await store.write_marker(marker, ch=ch)
    while marker.issued_tag:
        since = marker.issued_at - timedelta(seconds=retention_state.CLOCK_MARGIN_S)
        row = await latest_mutation(marker.table, marker.issued_tag, since=since, ch=ch)
        if row is None:
            if (naive_utc_now() - marker.issued_at).total_seconds() < retention_state.FIRST_SEEN_S:
                return "running"
            break  # never seen, or evicted before a pass saw it: send the range again
        if not int(row.get("is_done") or 0):
            reason = str(row.get("latest_fail_reason") or "")
            if not reason:
                return "running"
            await kill_mutation(marker.table, str(row.get("mutation_id") or ""), ch=ch)
            await store.write_marker(replace(marker, issued_tag=""), ch=ch)
            raise MutationFailed(f"{marker.issued_tag} on {marker.table} failed: {reason}")
        await _cover(ch, marker, row["create_time"])
        hi = marker.issued_hi
        if hi is None:
            await store.write_marker(
                replace(
                    marker,
                    finished_at=naive_utc_now(),
                    next_org="",
                    next_namespace="",
                    issued_tag="",
                ),
                ch=ch,
            )
            log.info("retention_backfill: %s %s finished", marker.table, marker.stamp)
            return "finished"
        marker = replace(marker, next_org=hi[0], next_namespace=hi[1], issued_tag="")
        await store.write_marker(marker, ch=ch)
    r = await store.next_range(marker.stamp, marker.lo, ch=ch)
    marker = replace(
        marker,
        issued_tag=f"retention-backfill:{uuid.uuid4().hex}",
        issued_at=naive_utc_now(),
        issued_hi_org=r.hi[0] if r.hi else "",
        issued_hi_namespace=r.hi[1] if r.hi else "",
    )
    # Recorded before it is sent, so a pass that dies in between finds the tag missing
    # and sends the range again.
    await store.write_marker(marker, ch=ch)
    set_clause, where, params = store.range_sql(marker.stamp, r)
    with statement_timeout(settings.ch_timeout_ddl_s):
        await submit_mutation(
            marker.table,
            mutation=f"UPDATE {set_clause}",
            where=where,
            params=params,
            tag=marker.issued_tag,
            ch=ch,
        )
    return "submitted"


async def _cover(ch: Any, marker: store.Marker, created: Any) -> None:
    """Record in the ledger each change of the finished range the statement wrote: every
    one made an eligibility delay before it was submitted, so no row stamped from an
    older value can land after it, and it was in the range as the statement read it. A
    later one stays pending.

    An org default counts only in the range that starts the org: a range that starts
    inside it writes the default too, but the org's earlier ranges may carry an older
    one, so a change after those stays pending for the org-wide restamp."""
    r = await store.range_at(marker.stamp, marker.lo, marker.issued_hi, ch=ch)
    cutoff = read_time(created) - timedelta(seconds=retention_state.eligibility_delay_s())
    orgs = [i for i in r.orgs if (i.org, "") >= marker.lo]
    changed = [i for i in (*r.pairs, *orgs) if EPOCH < i.changed_at <= cutoff]
    if not changed:
        return
    found = await store.ledger_rows(marker.table, [(i.org, i.namespace) for i in changed], ch=ch)
    entries = []
    for i in changed:
        entry = found.get((i.org, i.namespace)) or Entry(
            org=i.org, namespace=i.namespace, changed_at=i.changed_at, days=i.days
        )
        entries.append(store.covered(entry, i.changed_at))
    await ledger.record(marker.table, entries, ch=ch)
