"""Retention recalculation worker: the partitions holding a lowered namespace's rows
recalculate the expiry their parts record.

It acts once the reconcile pass has put the lowering in the table's TTL. A metadata-only
MODIFY TTL leaves each part's recorded expiry as it was, so automatic TTL merges would not
pick the rows until the part merged for another reason (docs/architecture/clickhouse.md,
"Retention stamps"). Nothing in a pass waits on ClickHouse: it submits what is missing
and looks again at the next pass.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any

from server.core.ch import get_client
from server.erasure.domain.retention_restamp import Entry
from server.erasure.store import retention_recalc as store
from server.settings import settings
from server.storage import retention_overrides, retention_state
from server.workers.status import record_pass

log = logging.getLogger(__name__)


async def recalculate_table(
    ch: Any, table: str, rows: list[Entry], *, reads_stamps: bool = False
) -> dict[str, int]:
    """One table's step over its due `rows`: start a recalculation of the lowerings its
    TTL now carries, or check the one in flight. Its counts for the pass outcome. On a
    table whose TTL reads the stamps (`reads_stamps`), a lowering is on the rows once
    the restamp worker has written it there, whatever the clause."""
    if not rows:
        return {}
    started = [e for e in rows if e.in_flight]
    if not started:
        if reads_stamps:
            rows = [e for e in rows if e.done_changed_at >= e.lowered_at]
            if not rows:
                return {"recalc_waiting": 1}  # not restamped yet
            if not await retention_overrides.current_ttl(ch, table):
                return await _covered(ch, table, rows)
        else:
            # Read after the lowerings, and as consistently, so the planned clause holds
            # every one of them.
            planned = (await retention_overrides.planned_alters(settings, ch)).get(table)
            if planned is None:
                return await _covered(ch, table, rows)  # no TTL to recalculate under
            if not await retention_overrides.current_ttl_matches(ch, table, planned):
                return {"recalc_waiting": len(rows)}  # the reconcile pass has not altered it
        at = await store.server_now(ch=ch)
        started = [
            replace(e, recalc_issued_lowered_at=e.lowered_at, recalc_issued_at=at) for e in rows
        ]
        await store.record(table, started, ch=ch)
    elif not await retention_overrides.current_ttl(ch, table):
        # The TTL was removed since the round started: a recalculation would fail.
        return await _covered(ch, table, started)
    # Only a recalculation created after the lowering was on the table covers it.
    # A round's start and a mutation's create_time can come from two replicas' clocks.
    margin = timedelta(seconds=retention_state.CLOCK_MARGIN_S)
    since = min(e.recalc_issued_at for e in started) - margin
    running = 0
    for partition in await store.partitions(table, started, ch=ch):
        if not await store.check_or_submit_recalculation(table, partition, since=since, ch=ch):
            running += 1
    if running:
        return {"recalc_running": running}
    return await _covered(ch, table, started)


async def _covered(ch: Any, table: str, rows: list[Entry]) -> dict[str, int]:
    """Record the lowerings of `rows` as recalculated on `table`. A namespace lowered
    again since its round started stays due for the next round."""
    done = [
        replace(e, recalc_lowered_at=e.recalc_issued_lowered_at if e.in_flight else e.lowered_at)
        for e in rows
    ]
    await store.record(table, done, ch=ch)
    return {"recalculated": len(done)}


async def recalculate_default(ch: Any, state: retention_state.TableState) -> dict[str, int]:
    """After a table's default was lowered: recalculate every partition once the
    reconcile pass has put the new default on the table, since every row that follows
    the default may carry a later recorded expiry."""
    table = state.table
    if not state.default_in_flight:
        planned = (await retention_overrides.planned_alters(settings, ch)).get(table)
        if planned is not None and not await retention_overrides.current_ttl_matches(
            ch, table, planned
        ):
            return {"default_waiting": 1}
        at = await store.server_now(ch=ch)
        state = replace(
            state, recalc_issued_lowered_at=state.default_lowered_at, recalc_issued_at=at
        )
        await retention_state.write_table_state(ch, state)
        if planned is None:
            return await _default_covered(ch, state)
    elif not await retention_overrides.current_ttl(ch, table):
        return await _default_covered(ch, state)
    since = state.recalc_issued_at - timedelta(seconds=retention_state.CLOCK_MARGIN_S)
    running = 0
    for partition in await store.all_partitions(table, ch=ch):
        if not await store.check_or_submit_recalculation(table, partition, since=since, ch=ch):
            running += 1
    if running:
        return {"default_recalc_running": running}
    return await _default_covered(ch, state)


async def _default_covered(ch: Any, state: retention_state.TableState) -> dict[str, int]:
    await retention_state.write_table_state(
        ch, replace(state, recalc_lowered_at=state.recalc_issued_lowered_at)
    )
    return {"default_recalculated": 1}


# Held by each retention worker for its whole pass: they share the restamp ledger, whose
# rows each one reads and writes whole.
ledger_turn = asyncio.Lock()


async def run_pass() -> dict[str, Any]:
    """One pass over every table under namespace retention. The supervisor runs it only
    in the lease holder. A table that fails is recorded and the others still run; the
    pass then raises its first error."""
    async with ledger_turn:
        return await _run_pass()


async def _run_pass() -> dict[str, Any]:
    with record_pass("retention_recalc") as rec:
        ch = get_client()
        tables = [t.table for t in retention_overrides.TARGETS]
        states = await retention_state.table_states(ch)
        stamped = await retention_overrides.reading_stamps(settings, ch)
        due = await store.due(
            [t for t in tables if retention_overrides.namespace_retention_applies(t)], ch=ch
        )
        outcome: dict[str, Any] = {}
        failed: Exception | None = None
        for table in tables:
            state = states.get(table, retention_state.TableState(table))
            try:
                if state.default_due:
                    # Every partition is recalculated: it covers the namespaces' lowerings.
                    outcome[table] = await recalculate_default(ch, state)
                    continue
                outcome[table] = await recalculate_table(
                    ch,
                    table,
                    due.get(table, []),
                    reads_stamps=retention_state.RETENTION in stamped.get(table, frozenset()),
                )
            except Exception as e:  # one table must not stop the others
                log.exception("retention_recalc: %s", table)
                outcome[table] = {"failed": 1}
                failed = failed or e
        retention_state.publish(
            "retention_recalc",
            "recalc_pending_pairs",
            {(("table", t),): float(len(due.get(t, []))) for t in tables},
        )
        rec.outcome = outcome
        if failed is not None:
            raise failed
    return outcome
