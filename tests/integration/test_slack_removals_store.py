"""`slack_removals.retention_removed_days` against ClickHouse: the (channel, UTC day) of
a source's Slack documents removed for retention, a thread's day its parent's, once per
day and after the cursor; nothing of another source, another cause or an open record."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

TEAM, DESIGN, LEADERSHIP = "T0123ABCD", "C0123ABCD", "C0456EFGH"
NAME = "eng-slack"


async def test_the_returns_probe_reads_the_retention_removed_days_of_its_source() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.app.document_removals import _new_row
    from server.knowledge.app.document_state import HeadFacts
    from server.knowledge.domain import slack
    from server.knowledge.domain.removals import MECHANISM_OF_CAUSE, Decided
    from server.knowledge.store import document_removals as removals_store
    from server.knowledge.store import slack_removals

    ch = get_client()
    set_query_tag("test.slack_retention_removed_days")
    org, ns = unique_org("slack-returns"), "eng"
    day = date(2026, 9, 1)

    def at(n: int, hour: int = 10) -> datetime:
        return datetime(day.year, day.month, day.day, hour, tzinfo=UTC) + timedelta(days=n)

    def thread(cid: str, n: int, hour: int = 10) -> tuple[str, str]:
        return slack.thread_address(TEAM, cid, slack.ts_of(at(n, hour))), "slack_thread"

    def record(
        address: tuple[str, str],
        *,
        state: str = "purged",
        cause: str = "retention",
        source: str = NAME,
    ) -> dict[str, Any]:
        uri, item_type = address
        md = {"source_item_type": item_type, "source_modified_at": at(0).isoformat()}
        head = HeadFacts(1, False, None, "-", "", 1, md, ())
        return _new_row(
            org,
            ns,
            uri,
            removal_id=str(uuid.uuid4()),
            kind="document",
            cause=cause,
            state=state,
            head=head,
            source_name=source,
            hold_ids=[],
            pass_id="p",
            actor="system:source_governance",
            decided=Decided(MECHANISM_OF_CAUSE[cause]),
        )

    rows = [
        record(thread(DESIGN, 0)),
        record(thread(DESIGN, 0, hour=23)),  # the same day: one pair
        record((slack.day_address(TEAM, DESIGN, day + timedelta(days=1)), "slack_channel_day")),
        record(thread(DESIGN, 2), state="removed"),
        record(thread(LEADERSHIP, 0)),
        record(thread(DESIGN, 3), source="other-slack"),
        record(thread(DESIGN, 4), cause="rule"),
        record(thread(DESIGN, 5), state="deferred"),
        record(thread(DESIGN, 6), state="candidate"),
    ]
    await ch.connect()
    await removals_store.insert(rows)
    start = ("", date(1970, 1, 1))
    assert await slack_removals.retention_removed_days(org, ns, NAME, after=start) == [
        (DESIGN, day),
        (DESIGN, day + timedelta(days=1)),
        (DESIGN, day + timedelta(days=2)),
        (LEADERSHIP, day),
    ]
    after = await slack_removals.retention_removed_days(org, ns, NAME, after=(DESIGN, day))
    assert after == [(DESIGN, day + timedelta(days=1)), (DESIGN, day + timedelta(days=2))] + [
        (LEADERSHIP, day)
    ]
    assert await slack_removals.retention_removed_days(org, "other", NAME, after=start) == []
