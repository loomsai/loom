"""The statements behind each org's cost (server/insights/store/usage.py) on a live
ClickHouse: an hour of query_log grouped by the quota key's org, the query tag and the
table an insert names, its materialized views' targets credited to its writers; merges by
table; the rollup's marks and the month read; each org's bytes in ClickHouse and in the
document bucket, whose catalog under the Postgres authority is Postgres's. Under the
Postgres authority, each org's bytes in Postgres, on a database of the test's own."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest

from server.core import pg
from server.core.ch import CHClient, quota_key_var, set_query_tag
from server.core.ch_writes import async_insert_settings
from server.insights.domain import usage_cost
from server.insights.store import usage
from server.knowledge.store import pg_blobs
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]


@pytest.fixture
async def ch() -> AsyncIterator[CHClient]:
    c = CHClient()
    await c.connect()
    try:
        yield c
    finally:
        await c.disconnect()


@pytest.fixture
async def probe(ch: CHClient) -> AsyncIterator[str]:
    """A private table with an `org` column."""
    table = f"loom.usage_probe_{uuid.uuid4().hex[:12]}"
    await ch.execute(f"CREATE TABLE {table} (org String, n UInt64) ENGINE = MergeTree ORDER BY n")
    try:
        yield table
    finally:
        await ch.execute(f"DROP TABLE IF EXISTS {table}")


def _as(org: str, tag: str) -> None:
    """This task's statements carry `org`'s quota key and `tag`."""
    quota_key_var.set(f"{org}:" if org else "")
    set_query_tag(tag)


@pytest.mark.lite_differs("chDB keeps no query_log and sends no quota key")
async def test_an_hours_statements_group_by_org_tag_and_table(ch: CHClient, probe: str) -> None:
    org = unique_org("usage-log")
    lo = datetime.now(UTC) - timedelta(minutes=1)
    _as(org, "worker.usage_probe")
    await ch.insert(probe, [{"org": org, "n": i} for i in range(3)])
    await ch.query_all(f"SELECT count() AS n FROM {probe}")
    _as("", "pg_lanes")
    await ch.query_all(f"SELECT count() AS n FROM {probe}")
    _as("", "")
    await ch.execute("SYSTEM FLUSH LOGS query_log")

    rows = await usage.read_log(ch, lo, datetime.now(UTC) + timedelta(minutes=1), lane="pg_lanes")

    mine = [r for r in rows if r.org == org]
    assert {r.kind for r in mine} == {usage_cost.WORKER}
    insert = next(r for r in mine if r.table == probe)
    assert (insert.inserts, insert.written_rows) == (1, 3)
    assert sum(r.reads for r in mine) >= 1
    assert sum(r.reads for r in rows if r.kind == usage_cost.LANE) >= 1


@pytest.fixture
async def viewed(ch: CHClient) -> AsyncIterator[tuple[str, str]]:
    """A private table with an `org` column and a materialized view that copies it into a
    second one: (the table, the view's target)."""
    name = f"loom.usage_probe_{uuid.uuid4().hex[:12]}"
    source, target, view = name, f"{name}_dst", f"{name}_mv"
    await ch.execute(f"CREATE TABLE {source} (org String, n UInt64) ENGINE = MergeTree ORDER BY n")
    await ch.execute(f"CREATE TABLE {target} (org String, n UInt64) ENGINE = MergeTree ORDER BY n")
    await ch.execute(f"CREATE MATERIALIZED VIEW {view} TO {target} AS SELECT org, n FROM {source}")
    try:
        yield source, target
    finally:
        for table in (view, target, source):
            await ch.execute(f"DROP TABLE IF EXISTS {table}")


@pytest.mark.lite_differs("chDB keeps no query_log and sends no quota key")
async def test_an_insert_through_a_view_counts_under_its_table_and_credits_the_target(
    ch: CHClient, viewed: tuple[str, str]
) -> None:
    source, target = viewed
    sync, waited = unique_org("usage-view"), unique_org("usage-view")
    lo = datetime.now(UTC) - timedelta(minutes=1)
    _as(sync, "usage_probe")
    await ch.insert(source, [{"org": sync, "n": i} for i in range(3)])
    _as(waited, "usage_probe")
    await ch.insert(source, [{"org": waited, "n": 9}], async_insert_settings())
    _as("", "")
    await ch.execute("SYSTEM FLUSH LOGS query_log")

    rows = await usage.read_log(ch, lo, datetime.now(UTC) + timedelta(minutes=1), lane="pg_lanes")
    sources = await usage.view_sources(ch)

    by_org = {r.org: r for r in rows if r.org in (sync, waited) and r.table}
    # each insert under the table it names, its view's rows counted once, never twice
    assert (by_org[sync].table, by_org[sync].written_rows) == (source, 6)
    assert (by_org[waited].table, by_org[waited].written_rows) == (source, 2)
    assert sources[target] == [source]
    # the target's merges go by the rows each insert wrote through the view, 6 to 2
    alone = usage_cost.allocate(rows, {}, {}, sources)
    meters = usage_cost.allocate(rows, {target: 800.0}, {}, sources)
    merged = {
        org: meters[org][usage_cost.CPU] - alone.get(org, {}).get(usage_cost.CPU, 0)
        for org in (sync, waited)
    }
    assert merged == {sync: 600, waited: 200}


@pytest.mark.lite_differs("chDB keeps no part_log")
async def test_an_hours_merges_go_by_table(ch: CHClient, probe: str) -> None:
    lo = datetime.now(UTC) - timedelta(minutes=1)
    for i in range(2):
        await ch.insert(probe, [{"org": "a", "n": i}])
    await ch.execute(f"OPTIMIZE TABLE {probe} FINAL")
    await ch.execute("SYSTEM FLUSH LOGS part_log")

    merges = await usage.read_merges(ch, lo, datetime.now(UTC) + timedelta(minutes=1))

    assert probe in merges


async def test_the_month_read_names_the_hours_rolled_up(ch: CHClient) -> None:
    org = unique_org("usage-month")
    now = datetime.now(UTC)
    first, after = usage_cost.month_bounds(f"{now:%Y-%m}")
    hour = datetime(first.year, first.month, first.day, tzinfo=UTC)
    meters = {org: {usage_cost.CPU: 40}, usage_cost.UNATTRIBUTED: {usage_cost.CPU: 0}}
    await usage.write(ch, first, usage_cost.hour_key(hour), meters)
    # A rerun of the hour replaces its rows.
    meters[org][usage_cost.CPU] = 50
    await usage.write(ch, first, usage_cost.hour_key(hour), meters)

    marked = await usage.marks(ch, first)
    rows = await usage.month(ch, first, after, [org])

    assert (usage_cost.CPU, usage_cost.hour_key(hour)) in marked
    by_org = {(r["org"], r["meter"]): r for r in rows}
    assert by_org[(org, usage_cost.CPU)]["value"] == 50
    assert by_org[("", usage_cost.CPU)]["value"] >= 50
    rolled = {
        uuid.UUID(str(p)) for p in by_org[(usage_cost.UNATTRIBUTED, usage_cost.CPU)]["rolled"]
    }
    assert usage_cost.hour_key(hour) in rolled
    assert {r["org"] for r in rows} <= {org, "", usage_cost.UNATTRIBUTED}


async def test_each_orgs_bytes_in_clickhouse_and_the_bucket(ch: CHClient, probe: str) -> None:
    if pg.enabled():
        pytest.skip("under the Postgres authority the catalog is Postgres's")
    org = unique_org("usage-held")
    await ch.insert(probe, [{"org": org, "n": i} for i in range(5)])
    await ch.insert(
        "loom.document_blobs",
        [
            {
                "org": org,
                "namespace": "ns",
                "sha256": "a" * 64,
                "data": "",
                "size": 7,
                "location": "blobs/a",
            },
            {
                "org": org,
                "namespace": "ns",
                "sha256": "b" * 64,
                "data": "x",
                "size": 1,
                "location": "",
            },
        ],
    )

    held = await usage.held_ch_bytes(ch)
    bucket = await usage.held_bucket_bytes(ch)

    assert held[org] > 0
    assert bucket[org] == 7


async def test_each_orgs_bucket_bytes_from_the_postgres_catalog(ch: CHClient, probe: str) -> None:
    if not pg.enabled():
        pytest.skip("the pytest process is not of the Postgres authority")
    org = unique_org("usage-held-pg")
    await ch.insert(probe, [{"org": org, "n": i} for i in range(5)])
    # The catalog names an original whose bytes ClickHouse holds by the location '', which
    # the bucket's sum leaves out.
    await pg_blobs.put(org, "ns", "a" * 64, 7, "blobs/a")
    await pg_blobs.put(org, "ns", "b" * 64, 1, "")

    held = await usage.held_ch_bytes(ch)
    bucket = await usage.held_bucket_bytes(ch)

    assert held[org] > 0
    assert bucket[org] == 7


async def test_each_orgs_bytes_in_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    from bench import scale_drain as drain

    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    if not pg.enabled():
        pytest.skip("the pytest process is not of the Postgres authority")
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        try:
            org = unique_org("usage-pg")
            await drain.stage([(org, "ns0")] * 3, 1)

            held = await usage.held_pg_bytes(60.0)

            assert held[org] > 0
            assert all(n > 0 for n in held.values())
        finally:
            await pg.close_pool()
