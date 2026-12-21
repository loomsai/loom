"""The read receipts' retention (`retention_read_receipts_days`) against a live ClickHouse.

The window is a live setting of at least the longest `served_to` window of a copy rule,
90 days: `admin/settings.set` takes 365 and refuses 89. One reconcile pass puts
`ts + 365 days` on both receipt tables, and a merge of a month past it drops that month's
receipts from each while a recent receipt stays.

The TTL goes on tables every tenant shares, and the test runs `OPTIMIZE` on them: it
needs a ClickHouse no deployment serves from. It removes the TTL it set.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.memory.domain.copy_rules import MAX_SERVED_DAYS
from server.storage import retention_overrides
from tests.integration._eventually import overrides_adopted
from tests.integration._resources import unique_org
from tests.integration.test_retention_versions import _settled, _windows

if not os.environ.get("LOOM_CH_HOST"):
    pytest.skip("needs LOOM_CH_HOST", allow_module_level=True)

pytestmark = pytest.mark.asyncio

TABLES = ("loom.read_receipts", "loom.read_receipts_private")
DAYS = 365
SETTING = "retention_read_receipts_days"


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    """The server package's own client, which `apply` sends its statements through."""
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
async def reconcile(ch: Any) -> AsyncIterator[Callable[[int], Awaitable[None]]]:
    """One retention pass with the receipt window set to `days` and every other window
    off; after the test, a pass with the receipt window off too, which takes the TTL off
    both tables."""

    async def run(days: int) -> None:
        await _settled(ch)
        await retention_overrides.apply(
            _windows(retention_read_receipts_days=days),
            ch=ch,
            namespace_overrides=[],
            leader=True,
        )

    try:
        yield run
    finally:
        await run(0)


@pytest.fixture
async def admin(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """An admin client for the live setting; the override is cleared afterwards."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0, headers=headers) as c:
        try:
            yield c
        finally:
            cleared = await c.post("/v1/admin/settings.set", json={"name": SETTING, "clear": True})
            if "no override to reset" not in cleared.text:
                assert cleared.status_code == 200, cleared.text
                await overrides_adopted()


async def test_the_window_is_a_live_setting_no_shorter_than_a_served_to_window(
    admin: httpx.AsyncClient,
) -> None:
    kept = await admin.post("/v1/admin/settings.set", json={"name": SETTING, "value": DAYS})
    assert kept.status_code == 200, kept.text
    short = MAX_SERVED_DAYS - 1
    refused = await admin.post("/v1/admin/settings.set", json={"name": SETTING, "value": short})
    assert refused.status_code == 422, refused.text


def _write(ch_client: Any, table: str, org: str, at: list[datetime]) -> None:
    ch_client.insert(
        table,
        [[org, "ns", "memory", f"key-{n}", ts, "memory.get"] for n, ts in enumerate(at)],
        column_names=["org", "namespace", "kind", "item_key", "ts", "operation"],
    )


def _ages(ch_client: Any, table: str, org: str) -> list[int]:
    """The age in days of the org's receipts in `table`, oldest first."""
    rows = ch_client.query(
        f"SELECT dateDiff('day', ts, now()) FROM {table} WHERE org = {{org:String}} ORDER BY ts",
        parameters={"org": org},
    ).result_rows
    return [int(r[0]) for r in rows]


@pytest.mark.destructive
async def test_a_merge_drops_the_receipts_past_the_window_from_both_tables(
    ch: Any, ch_client: Any, reconcile: Callable[[int], Awaitable[None]]
) -> None:
    org = unique_org("receipt-window")
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    old, recent = now - timedelta(days=400), now - timedelta(days=5)
    for table in TABLES:
        _write(ch_client, table, org, [old, recent])
    await reconcile(DAYS)
    for table in TABLES:
        assert await retention_overrides.current_ttl(ch, table) == f"ts + toIntervalDay({DAYS})"
        # the clause went on as metadata: the old receipt stays until a merge reads it
        assert _ages(ch_client, table, org) == [400, 5]
        ch_client.command(
            f"OPTIMIZE TABLE {table} PARTITION ID '{old:%Y%m}' FINAL"
            " SETTINGS optimize_throw_if_noop = 1"
        )
        assert _ages(ch_client, table, org) == [5], table
