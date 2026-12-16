"""The usage reconcile walk on a Postgres database of its own beside the test ClickHouse:
it raises a counter row the fold left short of its totals, writes nothing for a row that
is covered and reads no head for it, leaves a memory the fold has yet to read alone, and
raises nothing for a deleted head."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import org_registry, pg
from server.memory.store import pg_memory
from server.memory.workers import usage_reconcile
from server.workers import pass_context, status_store
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import asyncpg

    async with own_database() as dsn:
        c = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(c)
            await c.execute("CREATE TEMP SEQUENCE seqs")
            monkeypatch.setattr(pg, "fetch", c.fetch)
            monkeypatch.setattr(pg, "execute", c.execute)
            yield c
        finally:
            await c.close()


async def _head(conn: Any, org: str, key: str, **row: Any) -> str:
    memory_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, 'n', 'a', '-', '-', $2, $3, 1, nextval('seqs'), '', $4)",
        org,
        key,
        memory_id,
        {"updated_at": "2026-01-01T00:00:00", **row},
    )
    return str(memory_id)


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


async def _tick(cursor: str) -> tuple[str, dict[str, int]]:
    ctx = pass_context.begin("usage_reconcile", resume_cursor=cursor)
    try:
        outcome = await usage_reconcile.run_pass()
    finally:
        pass_context.clear()
    return ctx.cursor or cursor, outcome


async def test_the_walk_raises_what_the_fold_left_short(
    conn: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import get_client

    org = unique_org("usage-reconcile")
    monkeypatch.setattr(org_registry, "takes_work", lambda o, refused: o == org)
    now = ch_client.query("SELECT now()").result_rows[0][0].replace(tzinfo=None)
    fold_cursor = now + timedelta(minutes=10)

    async def _resume_cursor(worker: str, **_: Any) -> str:
        return json.dumps((fold_cursor.replace(tzinfo=UTC).isoformat(), "", "", ""))

    monkeypatch.setattr(status_store, "resume_cursor", _resume_cursor)
    m1 = await _head(conn, org, "k1")
    m2 = await _head(conn, org, "k2")
    gone = await _head(conn, org, "k3", tombstoned_at="2026-01-02T00:00:00")
    await pg_memory.fold_usage([(org, "n", m1, 1, 1, now - timedelta(hours=1))])
    # Three recalls of M1 the fold passed; M2's are past its cursor, still the fold's.
    for at in (now - timedelta(minutes=3), now - timedelta(minutes=2), now):
        _totals(ch_client, org, m1, at, 1)
    _totals(ch_client, org, m2, fold_cursor + timedelta(hours=1), 5)
    _totals(ch_client, org, gone, now, 2)

    counter_sql = (
        "SELECT recall_count, last_recalled_at, xmin::text AS xmin "
        "FROM loom.memory_usage_counters WHERE org = $1 AND memory_id = $2"
    )
    ch = get_client()
    await ch.connect()
    try:
        usage_reconcile.reset()
        cursor, first = await _tick("")
        assert first == {"orgs": 1, "slices": 1, "checked": 2, "raised": 1}
        raised = await conn.fetchrow(counter_sql, org, uuid.UUID(m1))
        assert (raised["recall_count"], raised["last_recalled_at"]) == (3, now)
        assert await conn.fetchrow(counter_sql, org, uuid.UUID(m2)) is None
        assert await conn.fetchrow(counter_sql, org, uuid.UUID(gone)) is None
        assert len(json.loads(cursor)) == 3  # the walk ended

        # The next walk, a day on: fold_usage writes nothing for the covered M1 (its row
        # keeps its xmin), and nothing for the deleted head, which is still short.
        sent: list[list[Any]] = []
        fold_usage = pg_memory.fold_usage

        async def _spy(targets: Any) -> int:
            sent.append([t[2] for t in targets])
            return await fold_usage(targets)

        monkeypatch.setattr(pg_memory, "fold_usage", _spy)
        later = usage_reconcile._now() + 2 * 86_400
        monkeypatch.setattr(usage_reconcile, "_now", lambda: later)
        _, second = await _tick(cursor)
        assert second == {"orgs": 1, "slices": 1, "checked": 2, "raised": 0}
        assert [sorted(s) for s in sent] == [sorted([m1, gone])]
        assert await conn.fetchrow(counter_sql, org, uuid.UUID(m1)) == raised

        # A covered target never reaches the head check: the walk re-sends a day of
        # covered targets, and each head read is an index probe plus a heap fetch.
        plan: list[str] = []

        async def _explain(sql: str, *args: Any) -> str:
            rows = await conn.fetch("EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) " + sql, *args)
            plan.extend(r[0] for r in rows)
            return "INSERT 0 0"

        monkeypatch.setattr(pg, "execute", _explain)
        await fold_usage([(org, "n", m1, 1, 3, now)])
        heads = [line for line in plan if "memory_current" in line]
        assert heads and all("never executed" in line for line in heads), plan
    finally:
        await ch.disconnect()
        usage_reconcile.reset()
