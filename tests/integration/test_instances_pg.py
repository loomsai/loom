"""`loom.instances` under the Postgres authority (`server.core.pg_instances`), on a database
of the test's own (LOOM_PG_DSN) with the test ClickHouse (LOOM_CH_*): two processes read
each other's beats at once and a stopped one leaves the live read at its stop, with no
ClickHouse statement naming the table; the upgrade's copy carries every KeeperMap row, an
older build's included, which `read_below` then reports, a failed page leaves it open and a
second boot copies nothing; the leader's prune keeps the newest row of each schema version;
attach's recent read judges live and booted rows on Postgres's clock; billing's read answers
the oldest schema version of a day and 0 for a day with no row; and a workers pod beats
with every other connection of its pool held."""

from __future__ import annotations

import asyncio
import contextvars
import os
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from server import boot
from server.core import (
    election_fence,
    instances,
    mode_steps,
    pg,
    pg_instances,
    retirement,
    tenant_pool,
)
from server.core.ch import CHClient, query_tag
from server.core.paths import REPO_ROOT
from server.erasure.domain.scopes import Unfinished
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

# docs/operations/billing.md's read under the Postgres authority.
_BILLING = (
    "SELECT coalesce(min(schema_version), 0) FROM loom.instances "
    "WHERE started_at < $1 AND heartbeat_at >= $2"
)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(instances.deployment_config, "check", AsyncMock())
        instances._reset_for_tests()
        # A pool an earlier file left open would still point at another database.
        await pg.close_pool()
        try:
            yield target
        finally:
            await pg.close_pool()
            instances._reset_for_tests()


@pytest.fixture
async def client(dsn: str) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    try:
        yield conn
    finally:
        await conn.disconnect()


async def _fetch(dsn: str, sql: str, *args: Any) -> list[dict[str, Any]]:
    conn = await asyncpg.connect(dsn)
    try:
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


async def _beat_as(instance_id: str, **row: Any) -> None:
    """Another process's beat into the same Postgres."""
    async with pg.transaction() as conn:
        await pg_instances.upsert(conn, instances.row() | {"instance_id": instance_id, **row})


async def _store(rows: dict[str, dict[str, Any]]) -> None:
    """Rows as the copy writes them, each with the times and flags it names."""
    async with pg.transaction() as conn:
        await pg_instances.copy_rows(
            conn, [instances.row() | {"instance_id": i, **row} for i, row in rows.items()]
        )


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


async def test_two_processes_read_each_other_and_a_stopped_one_leaves_at_once(
    dsn: str, client: CHClient
) -> None:
    other = f"it-{uuid.uuid4().hex}"
    mine = instances.instance_id()
    tag = f"it.instances_pg.{uuid.uuid4().hex}"
    with query_tag(tag):
        await _beat_as(other)
        await instances.tick(client, term=None)
        assert sorted(r["instance_id"] for r in instances.live_rows()) == sorted([mine, other])
        await instances.stop(client)
        live = await instances.read_live(client, all_deployments=True)
        assert [(r["instance_id"], r["pid"]) for r in live] == [(other, os.getpid())]
        await client.query_one("SELECT 1 AS one")  # the tag reaches the log
    sent = await _statements(client, tag)
    assert sent and not [r for r in sent if "loom.instances" in r["tables"]], sent
    stored = await _fetch(dsn, "SELECT instance_id, stopped FROM loom.instances")
    assert sorted((r["instance_id"], r["stopped"]) for r in stored) == sorted(
        [(mine, True), (other, False)]
    )
    # Neither beat reached the KeeperMap, so billing's ClickHouse read answers 0 for any
    # day after the upgrade.
    keeper = await client.query_one(
        "SELECT count() AS n FROM loom.instances WHERE instance_id IN {ids:Array(String)}",
        params={"ids": [mine, other]},
    )
    assert keeper["n"] == 0


async def test_the_copy_carries_every_keepermap_row_once(dsn: str, client: CHClient) -> None:
    tag = uuid.uuid4().hex[:8]
    old, current = f"it-{tag}-old", f"it-{tag}-current"
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    rows = [
        # An older build's last beat, stopped two hours ago: read_below tells from it when
        # that build last ran.
        instances.row()
        | {
            "instance_id": old,
            "schema_version": 1,
            "started_at": now - timedelta(hours=3),
            "heartbeat_at": now - timedelta(hours=2),
            "stopped": 1,
        },
        instances.row() | {"instance_id": current, "heartbeat_at": now, "stopped": 0},
    ]
    await client.insert(instances.TABLE, rows)
    try:

        class _Down:
            async def query_all(self, *_a: Any, **_k: Any) -> list[Any]:
                raise ConnectionError("clickhouse")

        with pytest.raises(ConnectionError):
            await mode_steps.run_once(
                boot.COPY_INSTANCES, boot.MODE_STEPS[boot.COPY_INSTANCES](_Down(), Unfinished())
            )
        assert await mode_steps.open_steps([boot.COPY_INSTANCES]) == [boot.COPY_INSTANCES]

        # Tagged as the boot tags the step, the one sender the moved-table check lets read
        # the KeeperMap once the step passed (tests/integration/_moved_tables.py).
        with query_tag(f"boot.{boot.COPY_INSTANCES}"):
            step = boot.MODE_STEPS[boot.COPY_INSTANCES](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_INSTANCES, step) >= 2
        copied = {
            r["instance_id"]: r
            for r in await _fetch(
                dsn, "SELECT * FROM loom.instances WHERE instance_id = ANY($1)", [old, current]
            )
        }
        assert set(copied) == {old, current}
        assert copied[old]["schema_version"] == 1 and copied[old]["stopped"] is True
        assert copied[old]["heartbeat_at"] == (now - timedelta(hours=2)).replace(tzinfo=UTC)
        assert copied[current]["host"] == instances.row()["host"]
        # A second boot finds the step passed.
        with query_tag(f"boot.{boot.COPY_INSTANCES}"):
            again = boot.MODE_STEPS[boot.COPY_INSTANCES](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_INSTANCES, again) == 0

        # The database is the test's own: leave the copied rows of this test alone, so no
        # other process's row is below version 2.
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "DELETE FROM loom.instances WHERE NOT instance_id = ANY($1)", [old, current]
            )
        finally:
            await conn.close()
        age_ms, live = await instances.read_below(client, 2)
        assert not live
        # Postgres's clock against the test's, a minute either way.
        assert (2 * 3600 - 60) * 1000 <= age_ms < (2 * 3600 + 60) * 1000
    finally:
        await client.execute(
            "ALTER TABLE loom.instances DELETE WHERE has({ids:Array(String)}, instance_id)",
            params={"ids": [old, current]},
        )


async def test_the_prune_keeps_the_newest_row_of_each_schema_version(dsn: str) -> None:
    """Fails on an inverted age comparison or a prune that drops the newest row of a
    version, from which `read_below` tells when an older build last ran; a term that does
    not hold the election's row deletes nothing."""
    now = datetime.now(UTC)
    beats = {
        # Version 1, gone for hours: only the later of its two rows is kept.
        "v1-older": (1, now - timedelta(hours=3)),
        "v1-newest": (1, now - timedelta(hours=2)),
        # Version 2: the row gone two hours goes, the ones under an hour old stay.
        "v2-gone": (2, now - timedelta(hours=2)),
        "v2-recent": (2, now - timedelta(minutes=30)),
        "v2-now": (2, now),
    }
    await _store(
        {
            i: {"schema_version": v, "started_at": at - timedelta(hours=1), "heartbeat_at": at}
            for i, (v, at) in beats.items()
        }
    )
    with election_fence.bound(election_fence.NO_TERM):
        await pg_instances.prune(instances.PRUNE_AFTER_S)
    assert len(await _fetch(dsn, "SELECT instance_id FROM loom.instances")) == len(beats)
    with election_fence.bound(election_fence.UNFENCED):
        await pg_instances.prune(instances.PRUNE_AFTER_S)
    kept = await _fetch(dsn, "SELECT instance_id FROM loom.instances ORDER BY instance_id")
    assert [r["instance_id"] for r in kept] == ["v1-newest", "v2-now", "v2-recent"]


async def test_the_recent_read_judges_live_and_booted_rows_on_postgres_clock(dsn: str) -> None:
    """Fails on an inverted comparison or a wrong `live` or `booted` expression: a process
    past its boot allowance is booted and one that started a second ago is not, a stopped
    row or one past the live window is not live, and a row past the read's window comes
    back only from a `since` it reaches."""
    now = datetime.now(UTC)
    hour_ago = now - timedelta(hours=1)
    await _store(
        {
            "booted": {"started_at": hour_ago, "heartbeat_at": now},
            "booting": {"started_at": now - timedelta(seconds=1), "heartbeat_at": now},
            "stopped": {"started_at": hour_ago, "heartbeat_at": now, "stopped": 1},
            "earlier": {"started_at": hour_ago, "heartbeat_at": now - timedelta(minutes=4)},
            "gone": {"started_at": hour_ago, "heartbeat_at": now - timedelta(minutes=10)},
        }
    )

    async def judged(since: datetime | None) -> dict[str, tuple[bool, bool]]:
        rows = await instances.read_recent(window_s=60, since=since)
        return {r["instance_id"]: (r["live"], r["booted"]) for r in rows}

    current = {"booted": (True, True), "booting": (True, False), "stopped": (False, True)}
    assert await judged(None) == current
    # Attach's watch reads from the time its rescan started, on Postgres's clock.
    since = await pg.fetchval("SELECT clock_timestamp()") - timedelta(minutes=5)
    assert await judged(since) == current | {"earlier": (False, True)}


async def test_billing_reads_the_oldest_schema_version_of_a_day(dsn: str) -> None:
    text = re.sub(r"\s+", " ", (REPO_ROOT / "docs/operations/billing.md").read_text())
    assert _BILLING in text
    day = datetime(2026, 3, 4, tzinfo=UTC)
    rows = [
        # Ran into the day on migration 171, then one on 172 served the rest of it.
        ("it-billing-171", 171, day - timedelta(hours=14), day + timedelta(hours=12)),
        ("it-billing-172", 172, day + timedelta(hours=6), day + timedelta(hours=25)),
    ]
    async with pg.transaction() as conn:
        await pg_instances.copy_rows(
            conn,
            [
                instances.row()
                | {
                    "instance_id": instance_id,
                    "schema_version": version,
                    "started_at": started,
                    "heartbeat_at": beat,
                    "stopped": 1,
                }
                for instance_id, version, started, beat in rows
            ],
        )
    end = day + timedelta(days=1)
    assert await _fetch(dsn, _BILLING, end, day) == [{"coalesce": 171}]
    later = day + timedelta(days=30)
    assert await _fetch(dsn, _BILLING, later + timedelta(days=1), later) == [{"coalesce": 0}]


async def test_a_workers_pod_beats_with_every_other_connection_held(
    dsn: str, client: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chart workers pod runs main.py's lifespan, of role `server`, with
    LOOM_SERVES_TRAFFIC=false. Fails unless it opens the heartbeat connection beside its
    pool: with the request places, the reserved ones and the latch proof's connection held,
    that connection is the only one left for its beat."""
    monkeypatch.setattr(retirement.get_gate(), "role", "server")
    monkeypatch.setattr(settings, "serves_traffic", False)
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(settings, "tenant_pool_reserve", 0.5)
    monkeypatch.setattr(settings, "pg_acquire_wait_ms", 200)
    places = settings.pg_pool_max_size + pg.RESERVED_CONNECTIONS
    leave = asyncio.Event()
    entered = [asyncio.Event() for _ in range(places + 1)]

    async def hold(ready: asyncio.Event, key: str) -> None:
        # One org per connection: once the unreserved places are taken, the reserve admits
        # only light orgs.
        tenant_pool.set_key(key)
        async with pg.transaction() as conn:
            await conn.execute("SELECT 1")
            ready.set()
            await leave.wait()

    async def hold_proof(ready: asyncio.Event) -> None:
        async with pg.latch_proof_place():
            await hold(ready, tenant_pool.OUTSIDE)

    holders = [asyncio.create_task(hold(e, f"org-{i}")) for i, e in enumerate(entered[:-1])]
    holders.append(asyncio.create_task(hold_proof(entered[-1])))
    try:
        for e in entered:
            await asyncio.wait_for(e.wait(), timeout=10)
        answering = contextvars.copy_context()
        answering.run(pg.answer_request)
        answering.run(tenant_pool.set_key, "org-request")
        with pytest.raises(pg.PgPoolBusyError):
            await asyncio.create_task(pg.fetchval("SELECT 1"), context=answering)
        async with asyncio.timeout(10):
            await instances.tick(client, term=None)
        assert [r["instance_id"] for r in instances.live_rows()] == [instances.instance_id()]
        reading = pg.pool_reading()
        assert reading["heartbeat_max"] == 1
        assert reading["size"] == places + pg.LATCH_PROOF_CONNECTIONS + pg.HEARTBEAT_CONNECTIONS
    finally:
        leave.set()
        await asyncio.gather(*holders)
    stored = await _fetch(dsn, "SELECT serving FROM loom.instances")
    assert stored == [{"serving": False}]
