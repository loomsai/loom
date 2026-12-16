"""`retention_applies_by`, the estimate namespace.register and org.set_retention answer for
a lowering: it waits for the TTL merge of each table the lowering reaches, within that
table's own `merge_with_ttl_timeout` (a day on the event ledgers, 178_ttl_merge_interval.sql),
not the server's default alone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.settings import settings
from server.storage import retention_admission, retention_state
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, migration

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="needs clickhouse-local"),
]

NOW = datetime(2026, 3, 1, 12, 0)
# The event ledgers' merge_with_ttl_timeout (178_ttl_merge_interval.sql).
DAY = timedelta(days=1)
PASS = timedelta(seconds=settings.retention_reconcile_interval_seconds)
RESTAMP = timedelta(seconds=settings.retention_restamp_interval_s)
LEDGERS = ("agent_events", "agent_events_private", "memory_usage_events")


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    monkeypatch.setattr(retention_admission, "naive_utc_now", lambda: NOW)
    kept = KeptCH(tmp_path, *(ddl(t) for t in (*LEDGERS, "conversations")))
    kept.create(*migration("178_ttl_merge_interval.sql"))
    return kept


def _held(monkeypatch: pytest.MonkeyPatch, table: str) -> None:
    """Under the Postgres authority, `table` reads its stamps; its last daily restamp ran
    now, so the next is a restamp interval away, and the org has nothing else waiting."""

    async def held_tables(ch: Any) -> list[str]:
        return [table]

    async def states(ch: Any) -> dict[str, retention_state.TableState]:
        return {table: retention_state.TableState(table, daily_at=NOW)}

    async def lightweight(ch: Any) -> frozenset[str]:
        return frozenset({table})

    async def backlog(ch: Any, org: str, tables: list[str]) -> dict[str, int]:
        return {}

    monkeypatch.setattr(retention_admission, "held_tables", held_tables)
    monkeypatch.setattr(retention_state, "table_states", states)
    monkeypatch.setattr(retention_state, "lightweight_tables", lightweight)
    monkeypatch.setattr(retention_admission, "_org_backlog", backlog)


async def _lowering(ch: KeptCH) -> datetime | None:
    return await retention_admission.applies_by(ch, "o", lowers=True, lengthens=False)


async def test_a_clickhouse_only_lowering_waits_for_the_ledgers_daily_ttl_merge(
    ch: KeptCH,
) -> None:
    # Every clause names each namespace: the next pass installs it, the recalculation
    # follows, and agent_events takes up to a day to merge.
    assert await _lowering(ch) == (NOW + 2 * PASS + DAY).replace(tzinfo=UTC)


async def test_a_lowering_restamped_on_agent_events_waits_a_day_for_its_merge(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _held(monkeypatch, "loom.agent_events")
    # About 49 h: the daily restamp, a pass, then the ledger's day.
    assert await _lowering(ch) == (NOW + RESTAMP + PASS + DAY).replace(tzinfo=UTC)


async def test_a_lowering_restamped_on_conversations_waits_four_hours_for_its_merge(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _held(monkeypatch, "loom.conversations")
    # About 29 h: conversations keeps the server's 4 h, which outlasts agent_events, whose
    # clause takes the change at the next pass and merges within a day.
    four_hours = timedelta(seconds=14_400)
    assert await _lowering(ch) == (NOW + RESTAMP + PASS + four_hours).replace(tzinfo=UTC)


async def test_a_lengthening_holds_at_the_next_pass(ch: KeptCH) -> None:
    got = await retention_admission.applies_by(ch, "o", lowers=False, lengthens=True)
    assert got == (NOW + PASS).replace(tzinfo=UTC)
