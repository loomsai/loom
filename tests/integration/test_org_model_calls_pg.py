"""The org model-call switch's Postgres table (`server.core.pg_model_calls`), on a database
of the test's own (LOOM_PG_DSN) with the test ClickHouse (LOOM_CH_*): a change is written to
Postgres and read back, another process's copy follows it within its refresh, the extraction
queue's drop pass drops the waiting requests of an org switched off past the wait by
Postgres's row, the upgrade's copy takes ClickHouse's rows but those of an org deleting or
named with text Postgres cannot store, and none of these paths sends a ClickHouse statement
naming the table."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg
import pytest

from server import boot
from server.core import ch, mode_steps, pg
from server.core.ch import CHClient, query_tag
from server.erasure.domain.scopes import Unfinished
from server.identity.api.models_model_calls import OrgModelCallsInput, OrgSetModelCallsInput
from server.identity.app import model_calls
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.llm import customer
from server.memory.api.models_bulk import MemorySetFromMessagesInput, _Message
from server.memory.app import extraction_queue
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.switch_state import switch_unread

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

_SYNC = {"async_insert": 0, "wait_for_async_insert": 1}


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        switch_unread()
        try:
            yield target
        finally:
            switch_unread()
            await pg.close_pool()


@pytest.fixture
async def client(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    monkeypatch.setattr(ch, "get_client", lambda: conn)
    try:
        yield conn
    finally:
        await conn.disconnect()


async def _execute(dsn: str, sql: str, *args: object) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(dsn)
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await conn.close()


async def _row(dsn: str, org: str) -> dict[str, Any]:
    rows = await _execute(dsn, "SELECT * FROM loom.org_model_calls WHERE org = $1", org)
    return dict(rows[0])


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


async def test_a_change_is_written_in_postgres_and_every_copy_follows_it(
    dsn: str, client: CHClient
) -> None:
    org, other = unique_org("ai-off"), unique_org("ai-on")
    tag = f"it.org_model_calls.{uuid.uuid4().hex}"
    with query_tag(tag):
        out = await model_calls.handle_org_set_model_calls(
            OrgSetModelCallsInput(org=org, enabled=False, reason="AI off")
        )
        assert await customer.switched_off(org) is True
        assert await customer.switched_off(other) is False
        await client.query_one("SELECT 1 AS one")  # the tag reaches the log
    stored = await _row(dsn, org)
    assert stored["enabled"] is False and stored["locked"] is False
    assert (stored["reason"], stored["updated_by"], stored["locked_by"]) == ("AI off", "admin", "")
    assert stored["updated_at"].replace(tzinfo=None) == out.updated_at
    read = await model_calls.handle_org_model_calls(OrgModelCallsInput(org=org))
    assert read == out

    # Another process, which never read the switch, reads it from Postgres.
    switch_unread()
    assert await customer.switched_off_orgs() >= {org}

    await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org=org, enabled=True))
    assert (await _row(dsn, org))["enabled"] is True
    assert await customer.switched_off(org) is False
    sent = await _statements(client, tag)
    assert not [r for r in sent if "loom.org_model_calls" in r["tables"]], sent


async def test_the_drop_pass_drops_the_waiting_requests_of_an_org_off_past_the_wait(
    dsn: str, client: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("server.memory.app.provenance.writer_actor", lambda: "sa:bot")
    off, recent = unique_org("ai-off"), unique_org("ai-recent")
    namespace = f"model-calls-{off}"
    await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org=off, enabled=False))
    await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org=recent, enabled=False))
    # `off` was switched off ten days ago, `recent` two.
    for org, days in ((off, 10), (recent, 2)):
        await _execute(
            dsn,
            "UPDATE loom.org_model_calls SET updated_at = now() - make_interval(days => $2) "
            "WHERE org = $1",
            org,
            days,
        )
    queued = {
        org: await extraction_queue.enqueue(
            MemorySetFromMessagesInput(
                org=org,
                namespace=namespace,
                agent="a",
                messages=[_Message(role="user", content="I moved to Lisbon last week")],
                defer=True,
            ),
            scope=WHOLE_NAMESPACE,
        )
        for org in (off, recent)
    }
    await _execute(
        dsn,
        "UPDATE loom.jobs SET created_at = now() - interval '20 days' WHERE id = ANY($1)",
        [UUID(i) for i in queued.values()],
    )
    tag = f"it.org_model_calls.drop.{uuid.uuid4().hex}"
    with query_tag(tag):
        dropped = await extraction_queue.drop_waiting(
            frozenset({off, recent}), older_than_days=7, namespace_filter=namespace
        )
    assert dropped == 1
    rows = await _execute(
        dsn,
        "SELECT org, state FROM loom.jobs WHERE id = ANY($1)",
        [UUID(i) for i in queued.values()],
    )
    assert {r["org"]: r["state"] for r in rows} == {off: "failed", recent: "ready"}
    # The drop's record is written in ClickHouse, and no statement there reads the switch.
    sent = await _statements(client, tag)
    assert sent and not [r for r in sent if "loom.org_model_calls" in r["tables"]], sent


async def test_the_copy_takes_the_clickhouse_rows_but_those_of_an_org_deleting(
    dsn: str, client: CHClient
) -> None:
    kept, leaving = unique_org("ai-copy"), unique_org("ai-leaving")
    # Stored under the ClickHouse authority, which takes any org a platform admin names.
    nul = unique_org("ai-nul")
    unstorable = f"{nul}\x00b"
    at = datetime(2026, 1, 2, 3, 4, 5)
    rows = [
        {
            "org": org,
            "enabled": 0,
            "reason": "AI off",
            "updated_by": "ops",
            "updated_at": at,
            "locked": 1,
            "locked_by": "root",
            "version": 11,
        }
        for org in (kept, leaving, unstorable)
    ]
    await client.insert("loom.org_model_calls", rows, settings=_SYNC)
    await _execute(
        dsn,
        "INSERT INTO loom.orgs (org, state, change_seq) VALUES ($1, 'deleting', 1)",
        leaving,
    )
    try:
        # Tagged as the boot tags the step, the one sender the moved-table check lets read
        # the ClickHouse table once the step passed (tests/integration/_moved_tables.py).
        with query_tag(f"boot.{boot.COPY_MODEL_CALLS}"):
            step = boot.MODE_STEPS[boot.COPY_MODEL_CALLS](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_MODEL_CALLS, step) >= 1
        head = await _row(dsn, kept)
        assert head["enabled"] is False and head["locked"] is True
        assert (head["reason"], head["updated_by"], head["locked_by"]) == ("AI off", "ops", "root")
        assert head["updated_at"] == at.replace(tzinfo=UTC)
        assert not await _execute(dsn, "SELECT 1 FROM loom.org_model_calls WHERE org = $1", leaving)
        assert not await _execute(
            dsn, "SELECT 1 FROM loom.org_model_calls WHERE starts_with(org, $1)", nul
        )
        # A second boot finds the step passed.
        with query_tag(f"boot.{boot.COPY_MODEL_CALLS}"):
            again = boot.MODE_STEPS[boot.COPY_MODEL_CALLS](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_MODEL_CALLS, again) == 0

        # The copied row is served, and a later write replaces it.
        assert await customer.switched_off(kept) is True
        await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org=kept, enabled=True))
        assert (await _row(dsn, kept))["enabled"] is True
        assert await customer.switched_off(kept) is False
    finally:
        await client.execute(
            "DELETE FROM loom.org_model_calls WHERE org IN {orgs:Array(String)}",
            params={"orgs": [kept, leaving, unstorable]},
        )
