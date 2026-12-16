"""The capacity diagnostic's statements against migrated stores of the test's own
(server/memory/store/capacity.py): the write-request window over `sli_minute`, live heads
under both authorities and physical vector rows. Needs LOOM_PG_DSN and LOOM_CH_HOST."""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from server import boot
from server.core import cell, namespace_write_marks, pg
from server.core import ch as ch_core
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import capacity as capacity_app
from server.memory.store import capacity
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration.test_cell_attach import (
    cell_clickhouse_databases as cell_clickhouse_databases,
)


@pytest.mark.asyncio
async def test_capacity_statements_run_on_migrated_stores(
    cell_clickhouse_databases: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_deployment = cell.deployment_id()
    async with own_database() as dsn:
        for key, value in {
            "storage_authority": "postgres",
            "pg_dsn": dsn,
            "ch_database": cell_clickhouse_databases[0],
            "ch_telemetry_database": cell_clickhouse_databases[1],
            "ch_reader_user": "",
            "ch_cluster": "",
        }.items():
            monkeypatch.setattr(settings, key, value)
        ch = ch_core.CHClient()
        monkeypatch.setattr(ch_core, "_ch", ch)
        # Marks an earlier test left buffered would flush through this client into the pair.
        monkeypatch.setattr(namespace_write_marks, "_pending", {})
        try:
            await pg.close_pool()
            pg.expect_deployment(None)
            await ch.connect()
            await boot.start_postgres(ch)
            await boot.require_storage_authority(ch)

            # The window is the five whole minutes ending a minute before the watermark's
            # minute: both edge minutes inside it count, the minutes just outside do not.
            # The rollup's own refresh writes a watermark every minute: this one, an hour
            # ahead, is the newest.
            mark = datetime.now(UTC).replace(microsecond=0, tzinfo=None) + timedelta(hours=1)
            until = mark.replace(second=0) - timedelta(minutes=1)
            sli = [
                {
                    "minute": mark.replace(second=0),
                    "slo_class": "",
                    "operation": "",
                    "requests": 0,
                    "server_errors": 0,
                    "client_errors": 0,
                    "ingested_hwm": mark,
                },
            ]
            for minute, operation, requests, errors, client in (
                (until - timedelta(minutes=6), "memory.set", 100, 0, 0),  # before the window
                (
                    until - timedelta(minutes=5),
                    "memory.set",
                    10,
                    0,
                    2,
                ),  # its first minute, 2 refused
                (until - timedelta(minutes=1), "memory.set", 10, 3, 0),  # its last, 3 failed
                (until - timedelta(minutes=3), "memory.bulk_set", 4, 0, 0),
                (until - timedelta(minutes=2), "memory.update", 2, 0, 0),  # a single write too
                (until - timedelta(minutes=2), "memory.append_batch", 5, 0, 0),  # bulk too
                (until - timedelta(minutes=3), "memory.search", 50, 0, 0),  # not a write
                (until, "memory.set", 100, 0, 0),  # the minute after the window
            ):
                sli.append(
                    {
                        "minute": minute,
                        "slo_class": "standard",
                        "operation": operation,
                        "requests": requests,
                        "server_errors": errors,
                        "client_errors": client,
                        "ingested_hwm": mark,
                    }
                )
            await ch.insert("loom_telemetry.sli_minute", sli)
            rates = await capacity.write_requests(*capacity_app.write_operations(), ch=ch)
            assert rates is not None
            assert rates["window_end"] == until and rates["window_start"] == until - timedelta(
                minutes=5
            )
            assert (rates["single_requests"], rates["bulk_requests"]) == (17, 9)

            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 0
            assert heads["observed_at"].tzinfo is not None  # Postgres statement_timestamp()

            vectors = await capacity.vector_rows("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert vectors is not None and vectors["n"] == 0

            # A head stored without `status` is served as active and counted; a tombstone
            # is not; a narrowed read scope counts only its user's rows.
            conn = await asyncpg.connect(dsn)
            try:
                for n, (user, row) in enumerate(
                    [
                        ("u1", {}),
                        ("u1", {"status": "active"}),
                        ("u2", {"status": "active"}),
                        ("u1", {"status": "active", "tombstoned_at": "2026-01-01 00:00:00"}),
                    ]
                ):
                    await conn.execute(
                        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, "
                        "session_id, memory_key, memory_id, version, seq, content_sha256, row) "
                        "VALUES ('acme', 'work', 'a', $1, '-', $2, $3, 1, $4, '', $5::jsonb)",
                        user,
                        f"k{n}",
                        uuid.uuid4(),
                        n + 1,
                        json.dumps(row),
                    )
            finally:
                await conn.close()
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 3
            own = ReadFilters(scope="own_user", user_id="u1", session_id=None)
            heads = await capacity.live_heads("acme", "work", scope=own, ch=ch)
            assert heads is not None and heads["n"] == 2

            # Past the threshold a count reads one more row than it, so the diagnostic
            # reports at least that.
            monkeypatch.setattr(settings, "capacity_scope_max_rows", 1)
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 2
            monkeypatch.setattr(settings, "capacity_scope_max_rows", 1_000_000)
            vectors = await capacity.vector_rows("acme", "work", scope=own, ch=ch)
            assert vectors is not None and vectors["n"] == 0
            # Physical vector rows count tombstones too, not only served heads.
            await ch.insert(
                "loom.memory_embeddings",
                [
                    {
                        "org": "acme",
                        "namespace": "work",
                        "user_id": user,
                        "memory_key": key,
                        "tombstoned_at": tombstoned,
                        # Each vector column's codec takes exactly its declared dimensions.
                        "embedding": [0.0] * 3072,
                        "memory_key_embedding": [0.0] * 3072,
                    }
                    for user, key, tombstoned in (
                        ("u1", "v0", None),
                        ("u1", "v1", datetime(2026, 1, 1)),
                        ("u2", "v2", None),
                    )
                ],
            )
            vectors = await capacity.vector_rows("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert vectors is not None and vectors["n"] == 3
            vectors = await capacity.vector_rows("acme", "work", scope=own, ch=ch)
            assert vectors is not None and vectors["n"] == 2

            # The ClickHouse authority reads live heads from `loom.memory FINAL`, and with
            # no physical-row ceiling a count past the threshold is read, not refused.
            monkeypatch.setattr(settings, "storage_authority", "clickhouse")
            await ch.insert(
                "loom.memory",
                [
                    {
                        "org": "acme",
                        "namespace": "work",
                        "user_id": "u1",
                        "memory_key": key,
                        "status": status,
                        "tombstoned_at": tombstoned,
                    }
                    for key, status, tombstoned in (
                        ("m0", "active", None),
                        ("m1", "active", None),
                        ("m2", "conflicted", None),
                        ("m2", "active", None),  # a later version of m2: one head
                        # Neither is served: a tombstone and a superseded row.
                        ("gone", "active", datetime(2026, 1, 1)),
                        ("old", "superseded", None),
                    )
                ],
            )
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 3
            monkeypatch.setattr(settings, "capacity_scope_max_rows", 1)
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 2
        finally:
            for close in (pg.close_pool, ch.disconnect):
                with contextlib.suppress(Exception):
                    await close()
            pg.expect_deployment(None)
            cell.set_deployment_id(previous_deployment)
