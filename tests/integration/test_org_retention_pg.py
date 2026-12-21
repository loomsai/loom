"""An org's default retention in its Postgres table (`server.core.pg_org_retention`), on a
database of the test's own (LOOM_PG_DSN) with the test ClickHouse (LOOM_CH_*), its
statements under the mirrors' guard: a change is written to Postgres, namespace.get and the
session reach answer it at once, the cell-wide retention passes right after it bind the
head's rows (an org owing its registry delivery patched beside them, with no landing to
wait for), the upgrade's copy takes ClickHouse's rows but those of an org deleting, and no
path sends a ClickHouse statement naming the table."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from server import boot
from server.core import ch, mode_steps, pg, pg_mirrors, pg_registry
from server.core.ch import CHClient, query_tag
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import retention_backfill, retention_recalc, retention_restamp
from server.identity.api.models_org_retention import OrgRetentionInput, OrgSetRetentionInput
from server.identity.app import namespace, org_retention
from server.knowledge.store import conversations
from server.settings import settings
from server.storage import retention_overrides, retention_state
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

TABLE = "loom.conversations"


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        # The database has no sender: a registry write owes its delivery and does not wait.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        monkeypatch.setattr(org_retention, "one_org", lambda org: None)
        monkeypatch.setattr(org_retention, "caller", lambda: ("admin", None))
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def client(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    monkeypatch.setattr(ch, "get_client", lambda: conn)
    monkeypatch.setattr(org_retention, "get_client", lambda: conn)
    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [pg_mirrors.guard])
    try:
        yield conn
    finally:
        await conn.disconnect()


async def _row(dsn: str, org: str) -> dict[str, Any] | None:
    conn = await asyncpg.connect(dsn)
    try:
        found = await conn.fetchrow("SELECT * FROM loom.org_retention WHERE org = $1", org)
    finally:
        await conn.close()
    return None if found is None else dict(found)


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


async def _set(org: str, days: int) -> None:
    await org_retention.handle_org_set_retention(OrgSetRetentionInput(org=org, retention_days=days))


async def test_a_change_is_read_at_once_by_the_head_reads_and_the_passes(
    dsn: str, client: CHClient
) -> None:
    org = unique_org("org-retention")
    changed = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
    # The org's namespace, owing its registry delivery: the passes patch it from the head.
    await pg_registry.write(
        [
            {
                "org": org,
                "namespace": "home",
                "owner_email": "agent-1",
                "retention_changed_at": changed,
                "retention_lengthened_at": changed,
            }
        ]
    )
    tag = f"it.org_retention.{uuid.uuid4().hex}"
    with query_tag(tag):
        # A short default first, so that 90 days lengthens the retention on every table.
        await _set(org, 7)
        await _set(org, 90)
        stored = await _row(dsn, org)
        assert stored is not None and stored["retention_days"] == 90
        assert stored["version"] > 10**18  # Postgres's clock in nanoseconds
        read = await org_retention.handle_org_retention(OrgRetentionInput(org=org))
        assert read.retention_days == 90 and read.retention_changed_at == stored[
            "retention_changed_at"
        ].astimezone(UTC)

        row = await namespace._registry_row(org, "home")
        assert row is not None and row["org_retention_days"] == 90
        reach = await conversations.session_reach_rows(org, ["home"])
        assert [r["org_retention_days"] for r in reach] == [90]

        pending = [e for e in await retention_restamp.pending(TABLE) if e.org == org]
        assert [(e.namespace, e.days) for e in pending] == [("home", 0), ("", 90)]
        assert pending[1].changed_at == stored["retention_changed_at"].replace(tzinfo=None)
        held = (await retention_state.holds(client, [TABLE]))[TABLE]
        assert [(p.namespace, p.org_days) for p in held.pairs if p.org == org] == [("home", 90)]
        assert [o.org_days for o in held.orgs if o.org == org] == [90]

        # A lowering is due for a recalculation at once.
        await _set(org, 30)
        due = (await retention_recalc.due([TABLE])).get(TABLE, [])
        lowered = await _row(dsn, org)
        assert lowered is not None and lowered["version"] > stored["version"]
        assert [(e.namespace, e.days, e.lowered_at) for e in due if e.org == org] == [
            ("", 30, lowered["retention_lowered_at"].replace(tzinfo=None))
        ]
        # The backfill's walk, here bounded to the org, and the TTL clauses' defaults.
        items = await retention_backfill._org_items((org, ""), (org, "~"), client)
        assert [(i.org, i.namespace, i.days, i.changed_at) for i in items] == [
            (org, "", 30, lowered["retention_changed_at"].replace(tzinfo=None))
        ]
        assert (await retention_overrides.fetch_org_defaults(client))[org] == 30
        await client.query_one("SELECT 1 AS one")  # the tag reaches the log
    sent = await _statements(client, tag)
    assert sent and not [r for r in sent if "loom.org_retention" in r["tables"]], sent


async def test_the_copy_takes_the_clickhouse_rows_but_those_of_an_org_deleting(
    dsn: str, client: CHClient
) -> None:
    kept, leaving = unique_org("retention-copy"), unique_org("retention-leaving")
    at = datetime(2026, 1, 2, 3, 4, 5, 678000)
    rows = [
        {
            "org": org,
            "retention_days": 45,
            "retention_changed_at": at,
            "retention_lowered_at": at,
            "retention_lengthened_at": datetime(1970, 1, 1),
            "updated_by": "ops",
            "updated_at": at,
            "version": 11,
        }
        for org in (kept, leaving)
    ]
    await client.insert(
        "loom.org_retention", rows, settings={"async_insert": 0, "wait_for_async_insert": 1}
    )
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)", leaving
        )
    finally:
        await conn.close()
    try:
        # Tagged as the boot tags the step, the one sender the moved-table check lets read
        # the ClickHouse table once the step passed (tests/integration/_moved_tables.py).
        with query_tag(f"boot.{boot.COPY_ORG_RETENTION}"):
            step = boot.MODE_STEPS[boot.COPY_ORG_RETENTION](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_ORG_RETENTION, step) >= 1
        head = await _row(dsn, kept)
        assert head is not None
        assert (head["retention_days"], head["updated_by"], head["version"]) == (45, "ops", 11)
        assert head["retention_changed_at"] == at.replace(tzinfo=UTC)
        assert head["retention_lowered_at"] == at.replace(tzinfo=UTC)
        assert head["retention_lengthened_at"] == datetime(1970, 1, 1, tzinfo=UTC)
        assert await _row(dsn, leaving) is None
        # A second boot finds the step passed.
        with query_tag(f"boot.{boot.COPY_ORG_RETENTION}"):
            again = boot.MODE_STEPS[boot.COPY_ORG_RETENTION](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_ORG_RETENTION, again) == 0

        # The copied row is served, and a later write versions above it.
        read = await org_retention.handle_org_retention(OrgRetentionInput(org=kept))
        assert read.retention_days == 45
        await _set(kept, 60)
        after = await _row(dsn, kept)
        assert after is not None and after["version"] > 11
        assert after["retention_lowered_at"] == at.replace(tzinfo=UTC)
    finally:
        await client.execute(
            "DELETE FROM loom.org_retention WHERE org IN {orgs:Array(String)}",
            params={"orgs": [kept, leaving]},
        )
