"""Under the Postgres authority, meters each org's share of the cell's ClickHouse work and
of each store's bytes. It reads the stores' own records and writes the usage meter
(docs/operations/billing.md, "Cost per org").

Hour H is rolled up from H + 1 h 10 min (`usage_cost.DUE_AFTER`): one read of
`system.query_log` and one of `system.part_log` on every replica, allocated per org
(`usage_cost.allocate`), whose meters (`ch.cpu_us`, `ch.read_kib`, `ch.reads`,
`ch.inserts`, `ch.worker_cpu_us`) are written under the process key
`usage_cost.hour_key(H)`. The publication lanes' statements carry no org, so their share
goes by each org's revisions the lanes published in H (`usage_meter.published_meter`),
which every process has flushed by then. A pass rolls up the oldest due hours not yet
marked, within `LOOKBACK`; an hour whose reads fail is logged and waits `RETRY_AFTER`
before this process tries it again, so the passes in between go on to the later hours.
A rerun of an hour replaces its rows with the same values, so two leaders for a moment
write them twice and no lease is needed.

The first pass of each UTC day writes its byte gauges instead (`held.ch_bytes`,
`held.bucket_bytes`, then `held.pg_bytes`), once a process a day: a Postgres scan that
fails or times out is logged and left for the next day, and the other gauges stay.

What is metered for an org that is deleting or deleted (`org_registry.retired`) is
written under no org: its deletion has erased, or is erasing, its rows here, and no row
written after it may name it.

ClickHouse-only runs none of it: `usage.month` there reads the request and spend meters.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta

from server.core import org_registry
from server.core.ch import get_client
from server.core.repo_base import _CHClient
from server.insights.domain import usage_cost
from server.insights.store import usage
from server.memory.app import pg_lanes
from server.observability import usage_meter
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "usage_cost_rollup"
# not a setting: how far back a missed hour is still rolled up, inside the 30 days the
# shipped ClickHouse configuration keeps query_log and part_log
LOOKBACK = timedelta(days=7)
# not a setting: bounds one pass's reads while it catches up
HOURS_PER_PASS = 24
# not a setting: how long an hour whose reads failed waits, so a run of failing hours
# does not take every pass's slots from the hours after it
RETRY_AFTER = timedelta(hours=1)
# not a setting: the pass deadline; HELD_SCAN_S and the writes after it fit inside
MAX_PASS_S = 900.0
HELD_SCAN_S = 600.0  # not a setting: inside MAX_PASS_S

# The last day this process tried the byte gauges for.
_held_tried: date | None = None
# The hours whose reads failed in this process, each with when it may be tried again.
_retry_at: dict[datetime, datetime] = {}


def _now() -> datetime:
    return datetime.now(UTC)


async def run_pass() -> int:
    """The number of hours rolled up; 0 for a pass that wrote the day's gauges."""
    global _held_tried, _retry_at
    with record_pass(WORKER) as rec:
        ch = get_client()
        now = _now()
        hours = usage_cost.due_hours(now - LOOKBACK, now)
        marked = await usage.marks(ch, (now - LOOKBACK).date())
        today = now.date()
        if (usage_cost.HELD_CH, usage_cost.held_key(today)) not in marked and _held_tried != today:
            _held_tried = today
            await _held(ch, today)
            rec.outcome = {"held": today.isoformat()}
            return 0
        todo = [h for h in hours if (usage_cost.CPU, usage_cost.hour_key(h)) not in marked]
        if not todo:
            pass_context.mark_idle()
        # an hour rolled up since, or past LOOKBACK, is forgotten
        _retry_at = {h: _retry_at[h] for h in todo if h in _retry_at}
        ready = [h for h in todo if _retry_at.get(h, now) <= now]
        done = failed = 0
        sources = await usage.view_sources(ch) if ready else {}
        for hour in ready[:HOURS_PER_PASS]:
            try:
                await _roll_up(ch, hour, sources)
                done += 1
            except Exception as e:  # noqa: BLE001 — a failed hour must not hold back later ones
                failed += 1
                _retry_at[hour] = now + RETRY_AFTER
                label = f"{hour:%Y-%m-%dT%H}:00Z"
                log.warning("usage_cost_rollup: hour %s not rolled up: %s", label, e)
                pass_context.note_failure(e, label)
        if len(ready) > HOURS_PER_PASS:
            pass_context.mark_behind()
        rec.outcome = {"hours": done, "failed": failed, "left": len(todo) - done - failed}
    return done


async def _roll_up(ch: _CHClient, hour: datetime, sources: dict[str, list[str]]) -> None:
    end = hour + timedelta(hours=1)
    rows = await usage.read_log(ch, hour, end, lane=pg_lanes.TAG)
    merges = await usage.read_merges(ch, hour, end)
    published = await usage.day_meter(ch, hour.date(), usage_meter.published_meter(hour.hour))
    meters = usage_cost.allocate(rows, merges, published, sources)
    await _write(ch, hour.date(), usage_cost.hour_key(hour), meters)


async def _held(ch: _CHClient, day: date) -> None:
    """The day's gauges, each store's written on its own, the slow Postgres scan last. The
    first write carries the day's mark, even when nothing of no org is held."""
    ch_bytes = await usage.held_ch_bytes(ch)
    ch_bytes.setdefault(usage_cost.UNATTRIBUTED, 0)
    await _write_gauge(ch, day, usage_cost.HELD_CH, ch_bytes)
    await _write_gauge(ch, day, usage_cost.HELD_BUCKET, await usage.held_bucket_bytes(ch))
    try:
        pg_bytes = await usage.held_pg_bytes(HELD_SCAN_S)
    except Exception as e:  # noqa: BLE001 — the other gauges are written already
        log.warning("usage_cost_rollup: no held.pg_bytes for %s: %s", day, e)
        pass_context.note_failure(e, "held.pg_bytes")
        return
    await _write_gauge(ch, day, usage_cost.HELD_PG, pg_bytes)


async def _write_gauge(ch: _CHClient, day: date, meter: str, held: dict[str, int]) -> None:
    meters = {org: {meter: n} for org, n in held.items() if n > 0 or org == usage_cost.UNATTRIBUTED}
    await _write(ch, day, usage_cost.held_key(day), meters)


async def _write(
    ch: _CHClient, day: date, process: uuid.UUID, meters: dict[str, dict[str, int]]
) -> None:
    """`usage.write`, with a deleting or deleted org's meters under UNATTRIBUTED."""
    usage_cost.unattribute(meters, [org for org in meters if org_registry.retired(org)])
    await usage.write(ch, day, process, meters)
