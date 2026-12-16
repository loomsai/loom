"""The budget warning claim statements against Postgres, on a database of the test's
own (LOOM_PG_DSN): of concurrent claims of one warning one wins, a released claim can be
taken again, and a claim deletes its org's claims from before the previous day
(server/tasks/store/budget_notifications.py)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import date, timedelta

import pytest

from server.core import pg
from server.settings import settings
from server.tasks.store import budget_notifications as store
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

_DAY = date(2026, 3, 10)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


async def _claimed(org: str) -> set[tuple[date, str]]:
    rows = await pg.fetch(
        "SELECT day, event_id FROM loom.budget_warning_claims WHERE org = $1", org
    )
    return {(r["day"], str(r["event_id"])) for r in rows}


async def test_one_of_concurrent_claims_wins_and_a_release_frees_it(dsn: str) -> None:
    event = str(uuid.uuid4())
    won = await asyncio.gather(*(store.claim("acme", event, _DAY) for _ in range(8)))
    assert sorted(won) == [False] * 7 + [True]
    assert await _claimed("acme") == {(_DAY, event)}
    # Another org's warning of the same id is its own.
    assert await store.claim("other", event, _DAY)
    await store.release("acme", event, _DAY)
    assert await _claimed("acme") == set()
    assert await store.claim("acme", event, _DAY)
    assert await _claimed("other") == {(_DAY, event)}


async def test_a_claim_deletes_its_orgs_claims_from_before_the_previous_day(dsn: str) -> None:
    old, yesterday, today = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    assert await store.claim("acme", old, _DAY - timedelta(days=2))
    assert await store.claim("other", old, _DAY - timedelta(days=2))
    assert await store.claim("acme", yesterday, _DAY - timedelta(days=1))
    assert await store.claim("acme", today, _DAY)
    assert await _claimed("acme") == {
        (_DAY - timedelta(days=1), yesterday),
        (_DAY, today),
    }
    assert await _claimed("other") == {(_DAY - timedelta(days=2), old)}
    # A claim that loses still clears them.
    await pg.execute(
        "INSERT INTO loom.budget_warning_claims (org, day, event_id) VALUES ($1, $2, $3)",
        "other",
        _DAY,
        uuid.UUID(today),
    )
    assert not await store.claim("other", today, _DAY)
    assert await _claimed("other") == {(_DAY, today)}
