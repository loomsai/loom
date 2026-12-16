"""Modifying an explicit-TO materialized view must not leave an insert gap."""

from __future__ import annotations

import asyncio
import uuid

import pytest


@pytest.mark.asyncio
async def test_modify_materialized_view_query_is_safe_with_concurrent_inserts() -> None:
    from server.core.ch import get_client, set_query_tag

    ch = get_client()
    await ch.connect()
    suffix = uuid.uuid4().hex
    source = f"test_mv_replace_source_{suffix}"
    target = f"test_mv_replace_target_{suffix}"
    view = f"test_mv_replace_view_{suffix}"
    set_query_tag("test.materialized_view.replace_atomic")
    try:
        await ch.execute(f"CREATE TABLE loom.{source} (x UInt64) ENGINE = MergeTree ORDER BY x")
        await ch.execute(
            f"CREATE TABLE loom.{target} (value UInt64) ENGINE = MergeTree ORDER BY value"
        )
        await ch.execute(
            f"CREATE MATERIALIZED VIEW loom.{view} TO loom.{target} AS "
            f"SELECT x AS value FROM loom.{source}"
        )
        await ch.execute(f"INSERT INTO loom.{source} VALUES (0)")

        async def insert_rows() -> None:
            for i in range(1, 101):
                await ch.execute(f"INSERT INTO loom.{source} VALUES ({i})")

        async def alter_view() -> None:
            for _ in range(20):
                await ch.execute(
                    f"ALTER TABLE loom.{view} MODIFY QUERY SELECT x AS value FROM loom.{source}"
                )

        await asyncio.gather(insert_rows(), alter_view())
        rows = await ch.query_all(
            f"SELECT count() AS total, uniqExact(value) AS distinct_values FROM loom.{target}"
        )
        assert int(rows[0]["total"]) == 101
        assert int(rows[0]["distinct_values"]) == 101
    finally:
        await ch.execute(f"DROP VIEW IF EXISTS loom.{view}")
        await ch.execute(f"DROP TABLE IF EXISTS loom.{target}")
        await ch.execute(f"DROP TABLE IF EXISTS loom.{source}")
        await ch.disconnect()
