"""A carried batch held in transit past an ALTER is refused by the server (server/core/rmt_carry.py).

The batch is built and its request kept, a column is added and given a value by a
newer write, then the kept request is delivered: ClickHouse's guard refuses its
rows, so the value stays. Runs on a private table this test registers as carried.

A column this build carries that is dropped under it: the next write's version lookup
answers a retry and lands nothing, and the retry lands.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch as ch_mod
from server.core import ch_errors, rmt_carry
from server.core.ch import CHClient

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.mark.asyncio
async def test_a_batch_delivered_after_an_alter_keeps_the_new_columns_value() -> None:
    table = f"loom.carry_fence_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()
    try:
        await c.execute(
            f"CREATE TABLE {table} (k String, v String, version UInt64) "
            "ENGINE = ReplacingMergeTree(version) ORDER BY k"
        )
        rmt_carry.register(table, key=("k",), columns=("k", "v", "version"))
        await c.insert(table, [{"k": "a", "v": "first", "version": 1}])  # guarded, lands

        held: dict[str, Any] = {}
        deliver = c.client.data_insert

        async def keep(ctx: Any) -> Any:  # the request is held in transit
            held["ctx"] = ctx
            return SimpleNamespace(written_rows=1)

        c.client.data_insert = keep
        await c.insert(table, [{"k": "a", "v": "stale", "version": 9}])
        c.client.data_insert = deliver

        await c.execute(
            f"ALTER TABLE {table} ADD COLUMN new_state String DEFAULT '' "
            "SETTINGS mutations_sync = 2"
        )
        await c.execute(f"INSERT INTO {table} VALUES ('a', 'newer', 5, 'preserve-me')")
        with pytest.raises(Exception) as refused:
            await deliver(held["ctx"])
        assert ch_errors.is_throw_if_refusal(refused.value, ch_mod.FENCE_MESSAGE)
        rows = await c.query_all(f"SELECT v, new_state FROM {table} FINAL")
        assert rows == [{"v": "newer", "new_state": "preserve-me"}]
    finally:
        rmt_carry._TABLES.pop(table, None)
        ch_mod.describe_cache_clear()
        await c.execute(f"DROP TABLE IF EXISTS {table} SYNC")
        await c.disconnect()


@pytest.mark.asyncio
async def test_a_batch_delivered_after_its_start_deadline_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Still in transit when its writer was released: it may not start late."""
    import asyncio

    monkeypatch.setattr(rmt_carry, "_TRANSIT_S", 1.0)
    table = f"loom.carry_late_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()
    try:
        await c.execute(
            f"CREATE TABLE {table} (k String, v String, version UInt64) "
            "ENGINE = ReplacingMergeTree(version) ORDER BY k"
        )
        rmt_carry.register(table, key=("k",), columns=("k", "v", "version"))
        held: dict[str, Any] = {}
        deliver = c.client.data_insert

        async def keep(ctx: Any) -> Any:
            held["ctx"] = ctx
            return SimpleNamespace(written_rows=1)

        c.client.data_insert = keep
        await c.insert(table, [{"k": "a", "v": "late", "version": 9}])
        c.client.data_insert = deliver
        await asyncio.sleep(2.0)  # past its deadline
        with pytest.raises(Exception) as refused:
            await deliver(held["ctx"])
        assert ch_errors.is_throw_if_refusal(refused.value, ch_mod.DEADLINE_MESSAGE)
        assert await c.query_all(f"SELECT k FROM {table}") == []
    finally:
        rmt_carry._TABLES.pop(table, None)
        ch_mod.describe_cache_clear()
        await c.execute(f"DROP TABLE IF EXISTS {table} SYNC")
        await c.disconnect()


@pytest.mark.asyncio
async def test_a_write_after_a_carried_column_is_dropped_is_retried_and_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A column this build carries is dropped under it. The next write's version lookup
    names the column: the write answers a retry and lands nothing, and the retry reads
    the lists again and lands."""
    from server.core.errors import BackendUnavailableError

    # Only the refused lookup re-reads the lists, however long the statements take.
    monkeypatch.setattr(rmt_carry, "_POLL_S", 3600.0)
    monkeypatch.setattr(rmt_carry, "_ADMIT_S", 3600.0)
    table = f"loom.carry_drop_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()
    try:
        await c.execute(
            f"CREATE TABLE {table} (org String, k String, v String, retired String, "
            "version UInt64) ENGINE = ReplacingMergeTree(version) ORDER BY (org, k)"
        )
        rmt_carry.register(table, key=("org", "k"), columns=("org", "k", "v", "version"))
        await c.execute(f"INSERT INTO {table} VALUES ('o', 'a', 'first', 'kept', 1)")
        await c.insert(table, [{"org": "o", "k": "a", "v": "second", "version": 2}])
        rows = await c.query_all(f"SELECT * FROM {table} FINAL")
        # The write carried the column its builder does not know.
        assert rows == [{"org": "o", "k": "a", "v": "second", "retired": "kept", "version": 2}]

        await c.execute(f"ALTER TABLE {table} DROP COLUMN retired SETTINGS mutations_sync = 2")
        row = {"org": "o", "k": "a", "v": "third", "version": 3}
        with pytest.raises(BackendUnavailableError, match="changed under this write"):
            await c.insert(table, [row])
        assert await c.query_all(f"SELECT v FROM {table} FINAL") == [{"v": "second"}]
        await c.insert(table, [row])
        assert await c.query_all(f"SELECT * FROM {table} FINAL") == [row]
    finally:
        rmt_carry._TABLES.pop(table, None)
        ch_mod.describe_cache_clear()
        await c.execute(f"DROP TABLE IF EXISTS {table} SYNC")
        await c.disconnect()
