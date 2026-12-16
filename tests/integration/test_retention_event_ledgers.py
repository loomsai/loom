"""The event ledgers' retention, as a cell sets it (`retention_agent_events_days: 90` in
`deploy/helm/loom/values-cell.yaml`), against a live ClickHouse: one reconcile pass puts
the TTL on `agent_events` and `agent_events_private`, a merge removes the rows past it and
no other, and both tables take at most one TTL merge a day (178_ttl_merge_interval.sql).

The TTL goes on tables every tenant shares, and the test runs `OPTIMIZE` on them: it needs
a ClickHouse no deployment serves from. It removes the TTL it set.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.storage import retention_overrides
from tests.integration.test_retention_versions import _settled, _windows

if not os.environ.get("LOOM_CH_HOST"):
    pytest.skip("needs LOOM_CH_HOST", allow_module_level=True)

LEDGERS = ("agent_events", "agent_events_private")
DAYS = 90


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    """The server package's own client, which `apply` sends its statements through."""
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
async def reconcile(ch: Any) -> AsyncIterator[Callable[..., Awaitable[None]]]:
    """One retention pass with the windows a test names; the TTL is removed after."""

    async def run(**days: int) -> None:
        await _settled(ch)
        await retention_overrides.apply(
            _windows(**days), ch=ch, namespace_overrides=[], leader=True
        )

    try:
        yield run
    finally:
        await run()


def _write(ch_client: Any, table: str, org: str, age: timedelta) -> None:
    ts = datetime.now(UTC).replace(tzinfo=None) - age
    ch_client.command(
        f"INSERT INTO loom.{table} (org, namespace, agent, operation, ts)"
        " VALUES ({org:String}, 'ns', 'a', {op:String}, {ts:DateTime64(3)})",
        parameters={"org": org, "op": f"aged.{age.days}", "ts": ts},
    )


def _ops(ch_client: Any, table: str, org: str) -> list[str]:
    rows = ch_client.query(
        f"SELECT operation FROM loom.{table} WHERE org = {{org:String}} ORDER BY operation",
        parameters={"org": org},
    ).result_rows
    return [str(r[0]) for r in rows]


@pytest.mark.destructive
async def test_the_cell_keeps_both_ledgers_90_days(
    ch: Any, ch_client: Any, reconcile: Callable[..., Awaitable[None]]
) -> None:
    org = f"ledger-retention-{os.urandom(4).hex()}"
    for table in LEDGERS:
        for days in (DAYS - 1, DAYS + 1):
            _write(ch_client, table, org, timedelta(days=days))
    await reconcile(retention_agent_events_days=DAYS)
    for table in LEDGERS:
        assert await retention_overrides.current_ttl(ch, f"loom.{table}") == (
            f"ts + toIntervalDay({DAYS})"
        )
        # The clause went on as metadata: both rows stay until a merge reads it.
        assert _ops(ch_client, table, org) == [f"aged.{DAYS - 1}", f"aged.{DAYS + 1}"]
        ch_client.command(f"OPTIMIZE TABLE loom.{table} FINAL SETTINGS optimize_throw_if_noop = 1")
        assert _ops(ch_client, table, org) == [f"aged.{DAYS - 1}"], table


def test_the_ledgers_take_at_most_one_ttl_merge_a_day(ch_client: Any) -> None:
    for table in (*LEDGERS, "memory_usage_events"):
        engine = ch_client.query(
            "SELECT engine_full FROM system.tables WHERE database = 'loom' AND name = {t:String}",
            parameters={"t": table},
        ).result_rows[0][0]
        assert "merge_with_ttl_timeout = 86400" in engine, table
