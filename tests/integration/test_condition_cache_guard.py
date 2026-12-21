"""A Loom connection's condition cache guard (server/core/ch.py, `condition_cache_unsafe`)
on the server under test. Before 26.12 a statement with a `JOIN`, whose build side
filters rows above a `LIMIT 1 BY`, can record the granules it read under the key of the
`WHERE` below that `LIMIT BY`. A later statement with the same `WHERE` then skips them
while the query condition cache is on. Through a connected `CHClient` the second
statement counts every row, on any release."""

from __future__ import annotations

import uuid

import pytest

from server.core.ch import CHClient

pytestmark = [pytest.mark.oldest_clickhouse, pytest.mark.usefixtures("ch_target_required")]


@pytest.mark.asyncio
async def test_a_join_does_not_hide_rows_from_a_later_read_with_the_same_condition() -> None:
    table = f"loom.condition_cache_guard_{uuid.uuid4().hex[:12]}"
    c = CHClient()
    await c.connect()
    try:
        await c.execute(f"CREATE TABLE {table} (k Int64, s String) ENGINE = MergeTree ORDER BY k")
        await c.execute(f"INSERT INTO {table} VALUES (1, 'x')")
        joined = await c.query_all(
            f"SELECT a.k FROM (SELECT k FROM {table} LIMIT 1 BY k) AS a "
            "INNER JOIN (SELECT * FROM "
            f"(SELECT k, s FROM {table} WHERE k > 0 LIMIT 1 BY k) WHERE s = 'z') AS r "
            "ON a.k = r.k"
        )
        assert joined == []
        got = await c.query_one(f"SELECT count() AS n FROM {table} WHERE k > 0")
        assert got == {"n": 1}
    finally:
        await c.execute(f"DROP TABLE IF EXISTS {table}")
        await c.disconnect()
