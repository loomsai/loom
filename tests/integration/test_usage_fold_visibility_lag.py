"""The usage fold on the store under test, under the ClickHouse authority (a server, or
Loom Lite on chDB): a totals row that becomes visible after a newer one was folded is
still folded, inside the visibility lag, and migration 184's projection is in place.

A totals row inserted with an explicit `bumped_at` behind a row the fold already read
stands in for a row another replica showed late."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def fold_ch(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The async client the fold reads and writes through. The fold is held to the test's
    org: other tests' totals on the same store are not its to fold."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client
    from server.memory.workers import usage_fold

    if pg.enabled():
        pytest.skip("a ClickHouse-authority test: the Postgres fold has its own")

    async def _no_acted(_ch: Any, result: Any, **_kw: Any) -> Any:
        return result

    monkeypatch.setattr(usage_fold, "acted_pass", _no_acted)
    usage_fold.reset_watermark()
    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        await ch.disconnect()
        usage_fold.reset_watermark()


async def _pass(ch: Any, cursor: str) -> str:
    """One fold pass resuming from `cursor`; the cursor it leaves."""
    from server.memory.workers import usage_fold
    from server.workers import pass_context

    ctx = pass_context.begin("usage_fold", resume_cursor=cursor)
    try:
        await usage_fold.run_pass(ch=ch)
    finally:
        pass_context.clear()
    return ctx.cursor


def _totals(ch_client: Any, org: str, mid: str, at: datetime, recall: int) -> None:
    ch_client.insert(
        "loom.memory_usage_totals",
        [[org, "n", uuid.UUID(mid), recall, at, at]],
        column_names=[
            "org",
            "namespace",
            "memory_id",
            "recall_count",
            "last_recalled_at",
            "bumped_at",
        ],
    )


async def _reinforcement(ch: Any, org: str) -> dict[str, int]:
    rows = await ch.query_all(
        "SELECT memory_key, reinforcement_count FROM loom.memory_reinforcement FINAL "
        "WHERE org = {org:String}",
        params={"org": org},
    )
    return {str(r["memory_key"]): int(r["reinforcement_count"]) for r in rows}


async def test_a_total_that_appears_late_is_folded(
    fold_ch: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import org_registry

    org = unique_org("fold-lag")
    monkeypatch.setattr(org_registry, "takes_work", lambda o, refused: o == org)
    m1, m2 = str(uuid.uuid4()), str(uuid.uuid4())
    ch_client.command(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version) VALUES ('{org}', 'n', 'a', '-', '-', 'k1', '{m1}', 'v', 1), "
        f"('{org}', 'n', 'a', '-', '-', 'k2', '{m2}', 'v', 1)"
    )
    # The store's own clock: the fold's lag is measured against it.
    now = ch_client.query("SELECT now()").result_rows[0][0].replace(tzinfo=None)
    start = json.dumps(((now - timedelta(minutes=1)).replace(tzinfo=UTC).isoformat(), "", "", ""))
    _totals(ch_client, org, m2, now, 2)
    cursor = await _pass(fold_ch, start)
    assert await _reinforcement(fold_ch, org) == {"k2": 1 + 2}

    _totals(ch_client, org, m1, now - timedelta(seconds=30), 4)  # appears after M2 was read
    await _pass(fold_ch, cursor)
    assert await _reinforcement(fold_ch, org) == {"k1": 1 + 4, "k2": 1 + 2}


async def test_the_totals_carry_the_by_bumped_projection(ch_client: Any) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    names = ch_client.query(
        "SELECT name FROM system.projections "
        "WHERE database = 'loom' AND table = 'memory_usage_totals'"
    ).result_rows
    assert ("by_bumped",) in names
