"""The scan slot statements against Postgres, on a database of the test's own
(LOOM_PG_DSN): an org claims its own rows before the pool, an org whose rows are missing
adds them rather than take the pool, a raised base adds the new row, renewal and release
act by token only, and two first claims that both find the rows missing each get a row
(server/core/scan_slots.py)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg, scan_slots
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "memory_search_org_vector_slots", 2)
        monkeypatch.setattr(settings, "memory_search_cell_pool_slots", 2)
        try:
            yield target
        finally:
            await pg.close_pool()


async def _claim(org: str, token: int) -> tuple[str, int] | None:
    found = await scan_slots._claim_row(org, token)
    return None if found is None else (found[0], found[1])


async def _held(org: str) -> dict[int, tuple[int, str]]:
    """The org's held rows: slot -> (holder, holder_org)."""
    rows = await pg.fetch(
        "SELECT slot, holder, holder_org FROM loom.org_scan_slots "
        "WHERE org = $1 AND held_until > clock_timestamp() ORDER BY slot",
        org,
    )
    return {r["slot"]: (r["holder"], r["holder_org"]) for r in rows}


async def test_an_org_claims_its_own_rows_then_the_pool_then_none(dsn: str) -> None:
    assert await _claim("acme", 1) == ("acme", 0)
    assert await _claim("acme", 2) == ("acme", 1)
    assert await _claim("acme", 3) == ("", 0)
    assert await _claim("acme", 4) == ("", 1)
    assert await _claim("acme", 5) is None
    assert await _held("") == {0: (3, "acme"), 1: (4, "acme")}
    # An org within its own rows is never refused because another holds the pool.
    assert await _claim("quiet", 6) == ("quiet", 0)


async def test_an_org_with_no_rows_beside_a_seeded_pool_takes_its_own_row(dsn: str) -> None:
    assert await _claim("acme", 1) == ("acme", 0)  # its seed added the pool's rows too
    # Beta has no row yet: the claim leaves the free pool rows alone and finds none.
    assert await pg.fetchrow(scan_slots.CLAIM_SQL, "beta", 2, 2, 2) is None
    assert await _claim("beta", 2) == ("beta", 0)
    assert await _held("") == {}


async def test_a_raised_base_adds_the_new_row_before_the_pool(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _claim("beta", 1) == ("beta", 0)
    assert await _claim("beta", 2) == ("beta", 1)
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 3)
    assert await _claim("beta", 3) == ("beta", 2)
    assert await _held("") == {}


async def test_renewal_and_release_act_by_token_only(dsn: str) -> None:
    assert await _claim("acme", 1) == ("acme", 0)
    assert await pg.fetchrow(scan_slots.RENEW_SQL, "acme", 0, 2) is None
    assert await pg.fetchrow(scan_slots.RENEW_SQL, "acme", 0, 1) is not None
    await pg.execute(scan_slots.RELEASE_SQL, "acme", 0, 2)
    assert await _held("acme") == {0: (1, "acme")}
    await pg.execute(scan_slots.RELEASE_SQL, "acme", 0, 1)
    assert await _held("acme") == {}
    # A release that arrives after the row was claimed again leaves the new hold.
    assert await _claim("acme", 3) == ("acme", 0)
    await pg.execute(scan_slots.RELEASE_SQL, "acme", 0, 1)
    assert await _held("acme") == {0: (3, "acme")}


async def test_two_first_claims_that_find_the_rows_missing_each_get_an_own_row(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _claim("acme", 1) == ("acme", 0)  # the pool's rows exist
    both_missed = asyncio.Barrier(2)
    execute = pg.execute

    async def _seed_after_both_missed(sql: str, *args: Any) -> str:
        if sql == scan_slots.SEED_SQL:
            await both_missed.wait()
        return await execute(sql, *args)

    monkeypatch.setattr(pg, "execute", _seed_after_both_missed)
    # One seed adds beta's rows and the other adds none; each claims again. Bounded, so a
    # claim that never seeds fails the case rather than leave the other at the barrier.
    async with asyncio.timeout(10):
        found = await asyncio.gather(_claim("beta", 2), _claim("beta", 3))
    assert set(found) == {("beta", 0), ("beta", 1)}
    assert await _held("") == {}
