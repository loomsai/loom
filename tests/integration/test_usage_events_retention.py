"""The usage events' retention (`retention_memory_usage_events_days`) against a live
ClickHouse: one reconcile pass puts `ts + N days` on `loom.memory_usage_events`, the first
window starts a recalculation of every partition, a merge drops a part past the TTL, and
the readers answer the same before the drop and after it, since each counts only credits
of the last N - 1 days whose label it still holds. At 0 the TTL comes off.

The TTL goes on a table every tenant shares, and the test runs `OPTIMIZE` on it: it needs
a ClickHouse no deployment serves from. It removes the TTL it set.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.erasure.workers import retention_recalc
from server.memory.app.search import payload
from server.memory.store import usage_credit
from server.memory.store.usage import usage_window_params
from server.settings import settings
from server.storage import retention_overrides, retention_state
from tests.integration.test_retention_versions import _settled, _windows

if not os.environ.get("LOOM_CH_HOST"):
    pytest.skip("needs LOOM_CH_HOST", allow_module_level=True)

TABLE = "loom.memory_usage_events"
DAYS = 365
NS = "ns"


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    """The server package's own client, which `apply` sends its statements through."""
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
async def reconcile(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[[int], Awaitable[None]]]:
    """One retention pass with the usage window set to `days`, which the readers then
    read too; the TTL is removed after."""

    async def run(days: int) -> None:
        monkeypatch.setattr(settings, "retention_memory_usage_events_days", days)
        await _settled(ch)
        await retention_overrides.apply(
            _windows(retention_memory_usage_events_days=days),
            ch=ch,
            namespace_overrides=[],
            leader=True,
        )

    try:
        yield run
    finally:
        await run(0)


def _write(ch_client: Any, org: str, rows: list[dict[str, Any]]) -> None:
    ch_client.insert(
        TABLE,
        [
            [r["mid"], org, NS, r["kind"], r["count"], r["ts"], r["run_id"], r["credited_at"]]
            for r in rows
        ],
        column_names=[
            "memory_id",
            "org",
            "namespace",
            "event_type",
            "event_count",
            "ts",
            "run_id",
            "credited_at",
        ],
    )


async def _reads(ch: Any, org: str, mid: uuid.UUID) -> dict[str, Any]:
    """What include_usage, a window's retraction and a run's retraction read."""
    counts = await ch.query_all(
        payload._USAGE_COUNTS_SQL,
        {"org": org, "nss": [NS], "ids": [str(mid)], **usage_window_params()},
    )
    net = await usage_credit.net_credit(
        org,
        NS,
        ts_from=datetime(1970, 1, 1),
        since=datetime(1970, 1, 1),
        until=datetime(2100, 1, 1),
        limit=100,
        ch=ch,
    )
    return {
        "counts": {name: int(c[name]) for c in counts for name in payload._USAGE_COUNTERS},
        "net": sorted((str(g["event_type"]), str(g["credited_at"]), int(g["net"])) for g in net),
        "old_run": await usage_credit.run_has_labels(org, NS, "run-old", ch=ch),
        "new_run": await usage_credit.run_has_labels(org, NS, "run-new", ch=ch),
    }


def _row_ages(ch_client: Any, org: str) -> list[tuple[int, int]]:
    """(age of `ts` in days, event_count) of the org's rows, oldest first."""
    rows = ch_client.query(
        f"SELECT dateDiff('day', ts, now()) AS age, event_count FROM {TABLE}"
        " WHERE org = {org:String} ORDER BY ts",
        parameters={"org": org},
    ).result_rows
    return [(int(r[0]), int(r[1])) for r in rows]


async def _recalculated(ch: Any) -> None:
    """Run the table's default recalculation, as `retention_recalc`'s pass does, until it
    reports the lowering covered."""
    outcome: dict[str, int] = {}
    for _ in range(120):
        state = (await retention_state.table_states(ch))[TABLE]
        outcome = await retention_recalc.recalculate_default(ch, state)
        if outcome == {"default_recalculated": 1}:
            return
        await asyncio.sleep(0.5)
    raise AssertionError(f"the recalculation did not finish: {outcome}")


@pytest.mark.destructive
async def test_the_ttl_drops_no_credit_a_reader_counts(
    ch: Any, ch_client: Any, reconcile: Callable[[int], Awaitable[None]]
) -> None:
    org = f"usage-window-{os.urandom(4).hex()}"
    mid = uuid.uuid4()
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    old, recent, kept = (
        now - timedelta(days=400),
        now - timedelta(days=5),
        now - timedelta(days=200),
    )
    _write(
        ch_client,
        org,
        [
            # A label past the TTL, and its compensation inside it.
            {"mid": mid, "kind": "used", "count": 1, "ts": old, "run_id": "run-old",
             "credited_at": old},
            {"mid": mid, "kind": "used", "count": -1, "ts": now - timedelta(days=10),
             "run_id": "run-old", "credited_at": old},
            {"mid": mid, "kind": "used", "count": 1, "ts": recent, "run_id": "run-new",
             "credited_at": recent},
            {"mid": mid, "kind": "evidence", "count": 1, "ts": kept, "run_id": "run-new",
             "credited_at": kept},
        ],
    )  # fmt: skip
    await reconcile(DAYS)
    assert await retention_overrides.current_ttl(ch, TABLE) == f"ts + toIntervalDay({DAYS})"
    before = await _reads(ch, org, mid)
    assert before == {
        "counts": {
            "used_count": 1,
            "used_cited_count": 0,
            "harm_count": 0,
            "evidence_count": 1,
            "acted_count": 0,
        },
        "net": [("evidence", str(kept), 1), ("used", str(recent), 1)],
        "old_run": False,
        "new_run": True,
    }
    # The clause went on as metadata: the old label stays until a merge reads it.
    assert _row_ages(ch_client, org)[0] == (400, 1)
    ch_client.command(
        f"OPTIMIZE TABLE {TABLE} PARTITION ID '{old:%Y%m}' FINAL"
        " SETTINGS optimize_throw_if_noop = 1"
    )
    assert _row_ages(ch_client, org) == [(200, 1), (10, -1), (5, 1)]
    assert await _reads(ch, org, mid) == before


@pytest.mark.destructive
async def test_the_first_window_recalculates_every_partition(
    ch: Any, ch_client: Any, reconcile: Callable[[int], Awaitable[None]]
) -> None:
    org = f"usage-window-{os.urandom(4).hex()}"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    at = now - timedelta(days=40)
    _write(
        ch_client,
        org,
        [{"mid": uuid.uuid4(), "kind": "used", "count": 1, "ts": at, "run_id": "",
          "credited_at": at}],
    )  # fmt: skip
    await reconcile(0)
    await _recalculated(ch)  # what an earlier window left due
    state = (await retention_state.table_states(ch))[TABLE]
    assert (state.default_days, state.default_due) == (retention_state.FOREVER_DAYS, False)
    await reconcile(DAYS)
    state = (await retention_state.table_states(ch))[TABLE]
    assert (state.default_days, state.default_due) == (DAYS, True)
    await _recalculated(ch)
    assert not (await retention_state.table_states(ch))[TABLE].default_due
    done = ch_client.query(
        "SELECT count() FROM system.mutations WHERE database = 'loom'"
        " AND table = 'memory_usage_events' AND is_done"
        " AND command LIKE {cmd:String} AND create_time >= {since:DateTime}",
        parameters={
            "cmd": f"%MATERIALIZE TTL IN PARTITION ID '{at:%Y%m}'%",
            "since": state.default_lowered_at - timedelta(seconds=retention_state.CLOCK_MARGIN_S),
        },
    ).result_rows[0][0]
    assert done == 1


@pytest.mark.destructive
async def test_a_window_of_zero_takes_the_ttl_off(
    ch: Any, reconcile: Callable[[int], Awaitable[None]]
) -> None:
    await reconcile(DAYS)
    assert await retention_overrides.current_ttl(ch, TABLE) == f"ts + toIntervalDay({DAYS})"
    await reconcile(0)
    assert not await retention_overrides.current_ttl(ch, TABLE)
