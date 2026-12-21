"""The usage meter: what each org is billed, per UTC day (docs/operations/billing.md).

Two hooks feed it. The ledger (`ledger._dispatch_event`) counts each admitted request
answered `ok` under its SLO class's `requests.<class>` meter, once, in the caller's own
org (`count_request`). Every reported model call (`cost_accumulator._observed`) adds its
spend in nano-USD to `provider.cost_nano_usd`, and an estimate to
`provider.cost_estimated_nano_usd` too, under the org the call was made for
(`count_spend`). What either hook does not bill is counted in a metric by reason, never
dropped silently.

Each process keeps a running total per (org, day, meter) since it started and writes the
current total of every key that changed since its last landed flush to `loom.usage_meter`,
under a version that only grows within the process. A failed flush needs no retry of its
own: the next one carries a total at least as large under a higher version, and a read
takes argMax(value, version) per (org, day, meter, process). A process flushes every
`usage_meter_flush_interval_s` from a loop it starts when it first adds, and once more at
exit (the server's shutdown drain, the CLI's dispatch, an atexit hook); a crash loses at
most one interval.

A day's totals stay in memory until a flush holding them has landed and the day has
ended. A key of a day this process has already dropped is never made again: started from
0, its smaller total under a higher version would replace the landed one.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import math
import os
import random
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from server.llm import customer
from server.llm.identity import NAMES_NONE
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

TABLE = "loom.usage_meter"
TAG = "usage_meter.flush"

# One request meter per SLO class (`sli.slo_class`); a request with no class is not metered.
REQUEST_METERS = (
    "requests.code",
    "requests.search",
    "requests.admin",
    "requests.write",
    "requests.read",
)
COST = "provider.cost_nano_usd"
COST_ESTIMATED = "provider.cost_estimated_nano_usd"
METERS = (*REQUEST_METERS, COST, COST_ESTIMATED)
# Revisions the publication lanes published per org and UTC hour, `pub.rows.<HH>`, under
# the Postgres authority: what usage_cost_rollup splits the lanes' ClickHouse work in that
# hour by. Not billed by itself.
PUB_ROWS = "pub.rows"

# The server decides how a flush is batched: correctness rests on the version alone, and
# waiting for the insert keeps the answer synchronous, so the process learns whether it
# landed.
_INSERT_SETTINGS = {"async_insert": 1, "wait_for_async_insert": 1}

# Why the meter left something out: the `reason` of its three metrics, each of which starts
# every reason of its own at zero (`metrics._init_usage_meter_instruments`).
FINAL_FLUSH = "final_flush"
DROPPED_DAY = "dropped_day"
LOST_REASONS = (FINAL_FLUSH, DROPPED_DAY)
SYSTEM = "system"
NO_ORG = "no_org"
OTHER_ORG = "other_org"
UNATTRIBUTED_REASONS = (SYSTEM, NO_ORG, OTHER_ORG)
NO_ADMISSION = "no_admission"
ORG_MISMATCH = "org_mismatch"
ANSWER_TOKEN = "answer_token"
REPLAY = "replay"
UNMETERED_REASONS = (NO_ADMISSION, ORG_MISMATCH, OTHER_ORG, ANSWER_TOKEN, REPLAY)


@dataclass
class _Total:
    value: int = 0  # the running total since the process started
    adds: int = 0  # increments since the last landed flush
    since: float = 0.0  # monotonic time of the first of them


_lock = threading.Lock()
_totals: dict[tuple[str, date, str], _Total] = {}
_seq = 0
# The latest day whose keys this process dropped from memory.
_dropped: date | None = None
_unattributed: Counter[str] = Counter()
_task: asyncio.Task[None] | None = None


def reset() -> None:
    """Empty the meter: a forked child starts with none of its parent's totals (its
    process UUID is new), and its lock is not one another thread held at the fork. Tests
    call it too."""
    global _lock, _totals, _seq, _dropped, _unattributed, _task
    _lock = threading.Lock()
    _totals = {}
    _seq = 0
    _dropped = None
    _unattributed = Counter()
    _task = None


def _today() -> date:
    """The meter's day: the UTC date of this process's clock when a count is made, never
    an event's own time."""
    return datetime.now(UTC).date()


def published_meter(hour: int) -> str:
    """The meter of the revisions published in UTC hour `hour` of a day."""
    return f"{PUB_ROWS}.{hour:02d}"


def count_published(org: str, n: int) -> None:
    """Add `n` revisions a publication lane published for `org` to this hour's meter."""
    now = datetime.now(UTC)
    add(org, published_meter(now.hour), n, day=now.date())


def add(org: str, meter: str, value: int, *, day: date | None = None) -> None:
    """Add `value` to `org`'s `meter` for `day`, by default today (UTC, by this process's
    clock)."""
    if value <= 0 or org in NAMES_NONE:
        return
    day = day or _today()
    key = (org, day, meter)
    with _lock:
        total = _totals.get(key)
        refused = total is None and _dropped is not None and day <= _dropped
        if not refused:
            if total is None:
                total = _totals[key] = _Total()
            if not total.adds:
                total.since = time.monotonic()
            total.value += value
            total.adds += 1
    if refused:
        # A clock stepped back across midnight: a new key would start from 0 and its smaller
        # total, under a higher version, would replace the landed one.
        metrics.record_meter_lost(DROPPED_DAY, 1)
        return
    _start_loop()


def count_request(event: Any) -> None:
    """Meter one request ledger row, at the point where the ledger delivers it.

    Billed: a row answered `ok` with an SLO class, admitted (`request_work.admitted`)
    for the org it names, in the caller's own org, by a token that is not an assistant
    answer's, and not an idempotent replay. Any other `ok` row with an SLO class counts
    in `loom.meter.unmetered_requests` by reason; refused and failed rows bill nothing."""
    if event.kind != "request" or event.status_class != "ok" or not event.slo_class:
        return
    from server.auth.answer_tokens import is_answer_token
    from server.auth.context import caller_org, current_auth
    from server.core import request_work

    admitted = request_work.admitted_scope()
    auth = current_auth()
    if request_work.replayed():
        reason = REPLAY
    elif admitted is None:
        reason = NO_ADMISSION
    elif event.org != admitted[0]:
        reason = ORG_MISMATCH
    elif caller_org(auth) != admitted[0]:
        reason = OTHER_ORG
    elif auth is not None and is_answer_token(auth):
        reason = ANSWER_TOKEN
    else:
        add(event.org, f"requests.{event.slo_class}", 1)
        return
    metrics.record_meter_unmetered(reason)


def count_spend(dollars: float, *, estimated: bool) -> None:
    """Meter one reported model call's spend under the org it was made for: the org a job
    or the CLI names (`customer.for_org`), else the request's admitted org. A call for no
    org, or made by a token acting outside its own org, counts in
    `loom.meter.unattributed_cost_nano_usd` instead."""
    if not math.isfinite(dollars) or dollars <= 0:
        return
    nano = round(dollars * 1e9)
    if nano <= 0:
        return
    from server.auth.context import caller_org, current_auth
    from server.core import request_work

    org = customer.named_org()
    if not org:
        admitted = request_work.admitted_scope()
        org = admitted[0] if admitted is not None else ""
    if org in NAMES_NONE:
        reason = SYSTEM if customer.is_system() else NO_ORG
    else:
        auth = current_auth()
        if auth is None or caller_org(auth) == org:
            add(org, COST, nano)
            if estimated:
                add(org, COST_ESTIMATED, nano)
            return
        reason = OTHER_ORG
    with _lock:
        _unattributed[reason] += nano
    metrics.record_meter_unattributed(reason, nano)


def unlanded_s() -> float:
    """Age, seconds, of the oldest increment no landed flush holds; 0 when none."""
    with _lock:
        oldest = min((t.since for t in _totals.values() if t.adds), default=None)
    return 0.0 if oldest is None else time.monotonic() - oldest


def _process() -> str:
    from server.core.instances import instance_id

    return str(uuid.UUID(instance_id()))


async def flush(ch: Any = None) -> bool:
    """Write the current total of every key changed since the last landed flush, in one
    insert; True when it landed or there was nothing to write."""
    global _seq
    with _lock:
        batch = [(key, t.value, t.adds) for key, t in _totals.items() if t.adds]
        if not batch:
            return True
        _seq += 1
        version = _seq
    process = _process()
    rows = [
        {
            "org": org,
            "day": day,
            "meter": meter,
            "process": process,
            "version": version,
            "value": value,
        }
        for (org, day, meter), value, _ in batch
    ]
    if ch is None:
        from server.core.ch import get_client

        ch = get_client()
    try:
        await ch.insert(TABLE, rows, settings=_INSERT_SETTINGS)
    except Exception as e:  # noqa: BLE001 — a failed flush is superseded by the next one
        log.warning("usage_meter: flush of %d keys failed: %s", len(rows), e)
        return False
    _landed(batch)
    return True


def _landed(batch: list[tuple[tuple[str, date, str], int, int]]) -> None:
    global _dropped
    today = _today()
    with _lock:
        for key, _, adds in batch:
            total = _totals[key]
            total.adds = max(0, total.adds - adds)
            if total.adds:
                # Added to while the flush was out: those increments wait from now.
                total.since = time.monotonic()
        for key in [k for k, t in _totals.items() if k[1] < today and not t.adds]:
            del _totals[key]
            _dropped = key[1] if _dropped is None else max(_dropped, key[1])


def _interval() -> float:
    return float(settings.usage_meter_flush_interval_s)


async def _run() -> None:
    from server.core.ch import set_query_tag

    set_query_tag(TAG)
    # A random share of one interval first, so a fleet's flushes do not align.
    await asyncio.sleep(random.uniform(0, _interval()))
    while True:
        await flush()
        await asyncio.sleep(_interval())


def _start_loop() -> None:
    """Start the flush loop on this thread's running loop, if it has none there yet."""
    global _task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = _task
    if task is not None and not task.done() and task.get_loop() is loop:
        return
    from server.core.background import detached_task

    _task = detached_task(_run(), name="usage-meter-flush")


async def drain(ch: Any = None) -> None:
    """The final flush of a serving process's shutdown: the loop stops, then one last
    flush, bounded as the event drain is. A flush that fails, times out or is cancelled
    with the lifespan's drains, the loop's stop included, counts what it held as lost."""
    from server.core.ch import query_tag
    from server.observability.events import SHUTDOWN_DRAIN_S

    task = _task
    try:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with query_tag(TAG):
            landed = await asyncio.wait_for(flush(ch), SHUTDOWN_DRAIN_S)
    except TimeoutError:
        log.warning("usage_meter: final flush timed out after %.0f s", SHUTDOWN_DRAIN_S)
        landed = False
    except asyncio.CancelledError:
        _give_up()
        raise
    if not landed:
        _give_up()


def flush_final() -> None:
    """The final flush of a process that exits without a shutdown drain (a `loom`
    command, a script), on a ClickHouse client of its own, bounded as `drain` is. Never
    raises: a failed meter flush does not fail a command that finished."""
    with _lock:
        pending = any(t.adds for t in _totals.values())
        # Named once: dispatch's final flush and the atexit hook both come here.
        unattributed = dict(_unattributed) if _unattributed[NO_ORG] else {}
        if unattributed:
            _unattributed.clear()
    if unattributed:
        from server.observability import otel

        if not otel.metrics_on():
            log.warning(
                "usage_meter: model spend this process made for no org (nano-USD): %s",
                unattributed,
            )
    if not pending:
        return

    from server.observability.events import SHUTDOWN_DRAIN_S

    async def _final() -> bool:
        from server.core.ch import CHClient, query_tag

        ch = CHClient()
        try:
            await ch.connect()
            with query_tag(TAG):
                return await flush(ch)
        finally:
            await ch.disconnect()

    try:
        landed = asyncio.run(asyncio.wait_for(_final(), SHUTDOWN_DRAIN_S))
    except TimeoutError:
        log.warning("usage_meter: final flush timed out after %.0f s", SHUTDOWN_DRAIN_S)
        landed = False
    except Exception as e:  # noqa: BLE001 — a failed meter flush never fails the command
        log.warning("usage_meter: final flush could not run: %s", e)
        landed = False
    if not landed:
        _give_up()


def _give_up() -> None:
    """Count every increment no flush landed as lost, and log one ERROR line per org with
    the running total of each of its keys that holds one, as JSON after the prefix: from a
    process with no metric exporter, the lines are the only record. A flush cut or failed
    after it sent its rows may land anyway, so billing adds only what a logged total
    exceeds the process's rows by (docs/operations/billing.md)."""
    pending: dict[str, dict[str, int]] = {}
    increments = 0
    with _lock:
        for (org, day, meter), total in _totals.items():
            if total.adds:
                increments += total.adds
                pending.setdefault(org, {})[f"{day} {meter}"] = total.value
                total.adds = 0
    if not increments:
        return
    metrics.record_meter_lost(FINAL_FLUSH, increments)
    process = _process()
    for org, totals in pending.items():
        record = {"process": process, "org": org, "totals": totals}
        log.error("usage_meter: final flush failed: %s", json.dumps(record, sort_keys=True))


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=reset)
# A no-op when nothing is pending, and in a forked child it flushes only what the child added.
atexit.register(flush_final)
