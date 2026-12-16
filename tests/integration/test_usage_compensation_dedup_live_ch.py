"""A retried compensation lands once, on live ClickHouse. Under the retraction's claim the
insert is a fenced `INSERT … SELECT FROM input()`, and the events table's insert
deduplication drops a resend under the same token, so the totals view sums it once too.
A plain MergeTree keeps the tokens through `non_replicated_deduplication_window`, which
migration 032 sets on both tables; replicated and Shared engines keep their own.

Skips cleanly when LOOM_CH_HOST is unset.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime
from typing import Any

import pytest

from server.core import lease_writes, leases, rmt_carry
from server.core.ch import query_tag
from server.core.datetimes import naive_utc_now
from server.memory.store import usage_credit
from tests.integration._resources import unique_org

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


async def _compensate(ch: Any, org: str, groups: list[dict[str, Any]], tag: str) -> None:
    rows = usage_credit.compensating_rows(org, "credit", groups, now=naive_utc_now())
    async with leases.holding(
        f"run.retract_credit/{org}/credit",
        ttl_s=lease_writes.lease_ttl_s(rmt_carry.send_bound_s()),
        wait_s=10,
        ch=ch,
        settle_writes=True,
    ) as held:
        assert held
        with query_tag(tag):
            await usage_credit.insert_compensation(
                rows, token=usage_credit.compensation_token(org, "credit", groups), ch=ch
            )


@pytest.mark.asyncio
async def test_a_resent_compensation_lands_once_in_the_events_and_the_totals(ch: Any) -> None:
    org = unique_org("compensation-dedup")
    group = {
        "mid": str(uuid.uuid4()),
        "event_type": "used",
        "net": 1,
        "n": 1,
        "run_id": "r1",
        "actor": "process:sa:bot",
        "agent": "bot",
        "consumer": "",
        "credited_at": datetime(2026, 1, 5, 10, 0, 0),
    }
    tag = f"it.compensation_dedup.{org}"
    await _compensate(ch, org, [group], tag)
    await _compensate(ch, org, [group], tag)  # the same read's insert, resent
    # A read taken after another label landed in the group: its own token.
    await _compensate(ch, org, [{**group, "n": 3}], tag)
    params = {"org": org}
    events = await ch.query_one(
        "SELECT count() AS n, sum(event_count) AS net FROM loom.memory_usage_events "
        "WHERE org = {org:String}",
        params,
    )
    assert (int(events["n"]), int(events["net"])) == (2, -2)
    totals = await ch.query_one(
        "SELECT sum(used_count) AS used FROM loom.memory_usage_totals WHERE org = {org:String}",
        params,
    )
    assert int(totals["used"]) == -2
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    # `written_rows` counts a dropped block's rows too; the dedup counter tells them apart.
    sent = await ch.query_all(
        "SELECT ProfileEvents['DuplicatedInsertedBlocks'] AS dropped, query "
        "FROM system.query_log WHERE type = 'QueryFinish' AND log_comment = {tag:String} "
        "AND query_kind = 'Insert' AND has(tables, 'loom.memory_usage_events') "
        "ORDER BY event_time_microseconds",
        {"tag": tag},
    )
    assert len(sent) == 3 and all("FROM input(" in r["query"] for r in sent)
    assert [int(r["dropped"]) > 0 for r in sent] == [False, True, False]
