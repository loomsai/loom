"""Retention restamp worker: writes each namespace's (and org default's) retention change
onto the rows written before it, on every backfilled table.

A backfilled table's TTL reads the stamps, or keeps the clause naming each namespace
until its hold list fits.

Per table, a daily run starts at most once per `retention_restamp_interval_s` and takes
every change past the eligibility delay, at most `retention_restamp_pairs_per_org` of one
org. A hold run takes the lengthened changes the table's clause holds, at most once per
`retention_hold_restamp_interval_s`, early once the hold list is half full or an org
reaches its share, so the list empties at each one. A table restamped by rewriting its
parts has one run per `retention_restamp_rewrite_interval_s` that does both. No run starts
while the table's previous one, a TTL recalculation or a patch fold is unfinished.

A lightweight UPDATE writes a patch part; the run keeps the table's patch bytes under
half of `max_uncompressed_bytes_in_patches`, counting each statement's rows before it
sends it, and folds the patched partitions (a recalculating MATERIALIZE TTL) when the
next statement would pass the guard. Nothing in a pass waits on a mutation: it submits
and looks again at the next pass (docs/architecture/clickhouse.md, "Retention stamps").
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from server.core.ch import get_client, statement_timeout
from server.core.ch_errors import error_code
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendTimeoutError
from server.core.retention_stamps import EPOCH
from server.erasure.domain import retention_restamp as plan
from server.erasure.domain.retention_restamp import Entry, Statement
from server.erasure.store import retention_recalc as recalc_store
from server.erasure.store import retention_restamp as store
from server.erasure.store.mutations import kill_mutation, latest_mutation, submit_mutation
from server.erasure.workers.retention_recalc import ledger_turn
from server.settings import settings
from server.storage import retention_overrides, retention_state
from server.storage.retention_state import (
    EARLY_HOLD_S,
    HOLD_ORGS_CAP,
    HOLD_PAIRS_CAP,
    RETENTION,
    WARM,
    TableState,
)
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# ClickHouse refuses a lightweight UPDATE once the table's patch parts pass
# max_uncompressed_bytes_in_patches (TOO_LARGE_LIGHTWEIGHT_UPDATES).
_TOO_LARGE_PATCHES = 755
# ClickHouse's answer to a statement past its max_execution_time.
_TIMEOUT_EXCEEDED = 159  # not a setting: a ClickHouse error code
# A statement matching more rows than this is sent one partition at a time.
_SPLIT_ROWS = 50_000_000  # not a setting: about 1.6 GB of patch at 32 bytes a row
# Patch bytes per row before the table has a patch part to measure.
_BYTES_PER_ROW = 32  # not a setting: measured on ClickHouse for the three stamp columns
# Seconds a pass spends sending lightweight UPDATEs; the rest go on at the next pass.
_SEND_BUDGET_S = 300  # not a setting: a third of the supervisor's pass deadline cap

# Lightweight UPDATEs refused for patch size, per table, since this process started.
_refusals: dict[str, int] = defaultdict(int)


@dataclass
class _Patches:
    """A lightweight run's view of the table's patch parts."""

    used: int
    per_row: float
    guard: int

    def fits(self, rows: int) -> bool:
        return self.used + rows * self.per_row <= self.guard


async def run_pass() -> dict[str, Any]:
    """One pass over every backfilled table. The supervisor runs it
    only in the lease holder, and on a ClickHouse-only deployment it does nothing
    (`retention_state.stamped_clauses`). Nothing starts while a process of an older
    build is live: its writers stamp without the send deadline the eligibility delay
    counts on."""
    async with ledger_turn:
        return await _run_pass()


async def _run_pass() -> dict[str, Any]:
    with record_pass("retention_restamp") as rec:
        if not retention_state.stamped_clauses():
            rec.outcome = {"skipped": "the TTL clauses name each namespace"}
            return rec.outcome
        ch = get_client()
        if await retention_state.older_build_live(ch):
            rec.outcome = {"waiting": "a live process runs an older build"}
            return rec.outcome
        stamps = await retention_overrides.backfilled_stamps(settings, ch, fresh=True)
        lightweight = await retention_state.lightweight_tables(ch)
        states = await retention_state.table_states(ch)
        outcome: dict[str, Any] = {}
        gauges: dict[str, dict[tuple[tuple[str, str], ...], float]] = defaultdict(dict)
        failed: Exception | None = None
        for table, columns in stamps.items():
            state = states.get(table, TableState(table))
            try:
                outcome[table] = await restamp_table(
                    ch, table, columns, state, lightweight=lightweight, gauges=gauges
                )
            except Exception as e:  # one table must not stop the others
                log.exception("retention_restamp: %s", table)
                outcome[table] = {"failed": 1}
                failed = failed or e
        for name, values in gauges.items():
            retention_state.publish("retention_restamp", name, values)
        retention_state.publish(
            "retention_restamp",
            "patch_refusals",
            {(("table", t),): float(n) for t, n in _refusals.items()},
        )
        rec.outcome = outcome
        if failed is not None:
            raise failed
    return outcome


async def restamp_table(
    ch: Any,
    table: str,
    columns: frozenset[str],
    state: TableState,
    *,
    lightweight: frozenset[str],
    gauges: dict[str, dict[tuple[tuple[str, str], ...], float]],
) -> dict[str, int]:
    """One table's step: check what is in flight, then start a run when one is due."""
    entries = await store.pending(table, ch=ch)
    _measure(table, entries, gauges)
    now = naive_utc_now()
    if state.fold_at > EPOCH:
        if not await _folded(ch, table, state.fold_at):
            return {"folding": 1}
        state = replace(state, fold_at=EPOCH)
        await retention_state.write_table_state(ch, state)
    if any(e.issued_tag for e in entries):
        if await _check_mutations(ch, table, entries, now):
            return {"restamp_running": 1}
        entries = await store.pending(table, ch=ch)
    if state.default_in_flight or await store.recalc_in_flight(table, ch=ch):
        return {"recalc_running": 1}
    rewrite = retention_state.rewrite_path(table, lightweight)
    if not rewrite:
        gauges["patch_bytes"][(("table", table),)] = (await store.patch_bytes(table, ch=ch))[0]
    chosen, state = _choose(entries, state, now, rewrite=rewrite)
    if not chosen:
        if not rewrite and await store.patched_partitions(
            table, older_than_s=settings.retention_patch_fold_age_s, ch=ch
        ):
            await _start_fold(ch, table, state, now)
            return {"fold_started": 1}
        return {}
    await retention_state.write_table_state(ch, state)
    statements = store.statements(chosen, warm=WARM in columns)
    statements = statements[: settings.retention_restamp_statements_per_run]
    # The run's entries are issued before any is sent, so one the pass does not reach
    # goes on at the next pass instead of waiting for the next run.
    await recalc_store.record(
        table, [e for st in statements for e in _issued(st.entries, now)], ch=ch
    )
    if rewrite:
        for statement in statements:
            await _submit(ch, table, statement, columns, now)
        return {"restamp_submitted": len(statements)}
    return await _run_lightweight(ch, table, statements, columns, state, now)


def _measure(
    table: str, entries: list[Entry], gauges: dict[str, dict[tuple[tuple[str, str], ...], float]]
) -> None:
    """The restamp gauges of `table`, from the first read of the pass."""
    key = (("table", table),)
    gauges["restamp_pending_pairs"][key] = len(entries)
    gauges["restamp_orgs_waiting"][key] = len({e.org for e in entries})
    oldest = min((e.changed_at for e in entries), default=None)
    gauges["restamp_oldest_change_time_seconds"][key] = (
        (oldest - EPOCH).total_seconds() if oldest is not None else 0.0
    )


def _choose(
    entries: list[Entry], state: TableState, now: datetime, *, rewrite: bool
) -> tuple[list[Entry], TableState]:
    """The entries the next run takes, in sending order, and the table's state with the
    run's start recorded; nothing when no run is due. Entries sent and not finished go
    on whatever the interval."""
    ready = plan.eligible(entries, now, retention_state.eligibility_delay_s())
    resumed = [e for e in ready if e.issued]
    per_org = settings.retention_restamp_pairs_per_org
    held = [e for e in ready if e.held]
    chosen: list[Entry] = []
    if rewrite:
        if now >= state.daily_at + timedelta(seconds=settings.retention_restamp_rewrite_interval_s):
            # One run does the daily and the hold work: every held entry, and the rest by
            # each org's share.
            chosen = held + plan.take([e for e in ready if not e.held], per_org)
            state = replace(state, daily_at=now, hold_at=now)
    else:
        if now >= state.daily_at + timedelta(seconds=settings.retention_restamp_interval_s):
            chosen = plan.take(ready, per_org)
            state = replace(state, daily_at=now)
        if held and _hold_due(entries, state, now):
            chosen += held
            state = replace(state, hold_at=now)
    if not chosen and not resumed:
        return [], state
    out: dict[tuple[str, str], Entry] = {}
    for e in resumed + chosen:
        out.setdefault((e.org, e.namespace), e)
    return list(out.values()), state


def _hold_due(entries: list[Entry], state: TableState, now: datetime) -> bool:
    """Whether a hold run starts: its interval passed, or the hold list is half full or
    an org reached its share and the last one is an hour old."""
    since = (now - state.hold_at).total_seconds()
    if since >= settings.retention_hold_restamp_interval_s:
        return True
    held = [e for e in entries if e.held]
    per_org: dict[str, int] = defaultdict(int)
    for e in held:
        if not e.is_org:
            per_org[e.org] += 1
    filling = (
        sum(per_org.values()) >= HOLD_PAIRS_CAP // 2
        or sum(e.is_org for e in held) >= HOLD_ORGS_CAP // 2
        or max(per_org.values(), default=0) >= settings.retention_hold_pairs_per_org
    )
    return filling and since >= EARLY_HOLD_S


def _issued(entries: tuple[Entry, ...], now: datetime, tag: str = "") -> list[Entry]:
    return [
        replace(e, issued_changed_at=e.changed_at, issued_tag=tag, issued_at=now) for e in entries
    ]


def _done(entries: list[Entry] | tuple[Entry, ...], *, rewrote: bool = False) -> list[Entry]:
    """`entries` restamped. A mutation rewrote the parts it touched and recorded their
    expiry, so it also covers a lowering it applied."""
    out = []
    for e in entries:
        applied = e.issued_changed_at if e.issued_changed_at > EPOCH else e.changed_at
        recalc = e.recalc_lowered_at
        if rewrote and recalc < e.lowered_at <= applied:
            recalc = e.lowered_at
        out.append(replace(e, done_changed_at=applied, issued_tag="", recalc_lowered_at=recalc))
    return out


async def _submit(
    ch: Any, table: str, statement: Statement, columns: frozenset[str], now: datetime
) -> None:
    """Submit a restamp as an ALTER UPDATE carrying a tag the ledger records."""
    set_clause, where, params = store.restamp_sql(
        statement, retention=RETENTION in columns, warm=WARM in columns
    )
    if not set_clause:
        await recalc_store.record(table, _done(_issued(statement.entries, now)), ch=ch)
        return
    tag = f"retention-restamp:{uuid.uuid4().hex}"
    await recalc_store.record(table, _issued(statement.entries, now, tag), ch=ch)
    with statement_timeout(settings.ch_timeout_ddl_s):
        await submit_mutation(
            table, mutation=f"UPDATE {set_clause}", where=where, params=params, tag=tag, ch=ch
        )


async def _check_mutations(ch: Any, table: str, entries: list[Entry], now: datetime) -> bool:
    """Look at each submitted restamp: record a finished one as done, drop a failing or
    lost one so the next run sends it again. True while one still runs."""
    running = False
    by_tag: dict[str, list[Entry]] = defaultdict(list)
    for e in entries:
        if e.issued_tag:
            by_tag[e.issued_tag].append(e)
    for tag, group in by_tag.items():
        issued_at = min(e.issued_at for e in group)
        since = issued_at - timedelta(seconds=retention_state.CLOCK_MARGIN_S)
        row = await latest_mutation(table, tag, since=since, ch=ch)
        if row is None:
            if (now - issued_at).total_seconds() < retention_state.FIRST_SEEN_S:
                running = True
                continue
            # Never seen, or evicted before a pass saw it: send it again, which writes
            # the current values.
            await recalc_store.record(table, [replace(e, issued_tag="") for e in group], ch=ch)
        elif int(row.get("is_done") or 0):
            await recalc_store.record(table, _done(group, rewrote=True), ch=ch)
        elif row.get("latest_fail_reason"):
            await kill_mutation(table, str(row.get("mutation_id") or ""), ch=ch)
            log.warning("retention_restamp: %s on %s failed; sent again", tag, table)
            await recalc_store.record(table, [replace(e, issued_tag="") for e in group], ch=ch)
        else:
            running = True
    return running


async def _run_lightweight(
    ch: Any,
    table: str,
    statements: list[Statement],
    columns: frozenset[str],
    state: TableState,
    now: datetime,
) -> dict[str, int]:
    """Send each statement as lightweight UPDATEs under the patch guard. The run stops at
    a statement the guard cannot take, folds the patched partitions, and the entries it
    did not finish go on after the fold."""
    used, rows = await store.patch_bytes(table, ch=ch)
    patches = _Patches(
        used=used,
        per_row=used / rows if rows else _BYTES_PER_ROW,
        guard=await store.patch_limit(table, ch=ch) // 2,
    )
    if not patches.fits(0):
        await _start_fold(ch, table, state, now)
        return {"fold_started": 1}
    sent = 0
    started = time.monotonic()
    for statement in statements:
        if time.monotonic() - started > _SEND_BUDGET_S:
            return {"restamped": sent, "left_for_next_pass": len(statements) - sent}
        outcome = await _send(ch, table, statement, columns, patches, now)
        if outcome == "fold":
            await _start_fold(ch, table, state, now)
            return {"restamped": sent, "fold_started": 1}
        if outcome == "submitted":
            return {"restamped": sent, "restamp_submitted": 1}
        sent += 1
    return {"restamped": sent}


async def _send(
    ch: Any,
    table: str,
    statement: Statement,
    columns: frozenset[str],
    patches: _Patches,
    now: datetime,
) -> str:
    """Send one statement: 'sent', 'fold' when the guard or ClickHouse refused it for
    patch size, or 'submitted' when it went out as a mutation. A statement that times
    out is sent again as two halves; one entry alone that still times out, or one
    partition too large for the guard even with no patches, takes the mutation path."""
    set_clause, where, params = store.restamp_sql(
        statement, retention=RETENTION in columns, warm=WARM in columns
    )
    if not set_clause:
        await recalc_store.record(table, _done(_issued(statement.entries, now)), ch=ch)
        return "sent"
    try:
        with statement_timeout(settings.ch_timeout_ddl_s):
            outcome = await _guarded(ch, table, set_clause, where, params, patches)
    except Exception as e:
        if error_code(e) == _TOO_LARGE_PATCHES:
            _refusals[table] += 1
            log.warning("retention_restamp: %s refused a restamp for patch size", table)
            return "fold"
        if not isinstance(e, BackendTimeoutError) and error_code(e) != _TIMEOUT_EXCEEDED:
            raise
        if len(statement.entries) == 1:
            await _submit(ch, table, statement, columns, now)
            return "submitted"
        for half in plan.halves(statement):
            outcome = await _send(ch, table, half, columns, patches, now)
            if outcome != "sent":
                return outcome
        return "sent"
    if outcome == "mutation":
        await _submit(ch, table, statement, columns, now)
        return "submitted"
    if outcome == "sent":
        await recalc_store.record(table, _done(_issued(statement.entries, now)), ch=ch)
    return outcome


async def _guarded(
    ch: Any, table: str, set_clause: str, where: str, params: dict[str, Any], patches: _Patches
) -> str:
    """The lightweight UPDATE of one statement, whole or one partition at a time, as the
    patch guard allows."""
    counts = await store.matched_rows(table, where, params, ch=ch)
    total = sum(counts.values())
    if not total:
        return "sent"
    if total <= _SPLIT_ROWS and patches.fits(total):
        await store.lightweight_update(table, set_clause, where, params, ch=ch)
        patches.used = (await store.patch_bytes(table, ch=ch))[0]
        return "sent"
    for partition, rows in counts.items():
        if not patches.fits(rows):
            return "fold" if patches.used else "mutation"
        await store.lightweight_update(table, set_clause, where, params, partition=partition, ch=ch)
        patches.used = (await store.patch_bytes(table, ch=ch))[0]
    return "sent"


async def _start_fold(ch: Any, table: str, state: TableState, now: datetime) -> None:
    """Recalculate every partition with a patch part, which folds the patches into the
    parts; the table's next run waits for it."""
    await retention_state.write_table_state(ch, replace(state, fold_at=now))
    await _folded(ch, table, now)


async def _folded(ch: Any, table: str, fold_at: datetime) -> bool:
    """Whether every patched partition has a recalculation since the fold started;
    submits the missing ones."""
    since = fold_at - timedelta(seconds=retention_state.CLOCK_MARGIN_S)
    done = True
    for partition in await store.patched_partitions(table, ch=ch):
        if not await recalc_store.check_or_submit_recalculation(
            table, partition, since=since, ch=ch
        ):
            done = False
    return done
