"""The runtime overrides' Postgres table (`server.core.pg_overrides`), on a database of the
test's own (LOOM_PG_DSN): a write stores its row, versioned by Postgres above the row it
replaces, and moves the deployment's `config` generation; a second process applies it at
its next read, and a process whose generation did not move reads no row. With the test
ClickHouse (LOOM_CH_*), the first boot's copy takes the rows of a ClickHouse table of the
production definition in a database of the test's own, cleared ones too, a page at a time;
they are served after it, a second boot copies nothing, and the paths send no ClickHouse
statement on the table."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from server import boot
from server.core import ch, mode_steps, pg
from server.core import runtime_overrides as ro
from server.core.ch import CHClient, query_tag
from server.erasure.domain.scopes import Unfinished
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

KIND = "it.overrides"
# The table a governed write names (`governance_fields.TABLE_KEYS`).
TABLE = ro.TABLE


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(ro, "_own", {})
        monkeypatch.setattr(ro, "_read_at", None)
        try:
            yield target
        finally:
            await pg.close_pool()


async def _fetch(dsn: str, sql: str, *args: object) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(dsn)
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await conn.close()


async def _config(dsn: str) -> int:
    rows = await _fetch(
        dsn, "SELECT generation FROM loom.cache_generations WHERE org = '' AND kind = 'config'"
    )
    return int(rows[0]["generation"]) if rows else 0


async def _row(dsn: str, key: tuple[str, ...]) -> dict[str, Any]:
    rows = await _fetch(
        dsn,
        "SELECT * FROM loom.runtime_overrides WHERE kind = $1 AND key = $2",
        KIND,
        json.dumps(list(key)),
    )
    return dict(rows[0])


def _another_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process as another one sees it: no own writes, nothing read yet."""
    monkeypatch.setattr(ro, "_own", {})
    monkeypatch.setattr(ro, "_read_at", None)


async def test_a_write_stores_its_row_and_moves_config(dsn: str) -> None:
    await ro.put(KIND, ("acme", "a"), {"limit": 5})
    first = await _row(dsn, ("acme", "a"))
    assert first["kind"] == KIND and first["key"] == '["acme", "a"]'
    assert first["value"] == '{"limit": 5}' and first["deleted"] is False
    assert first["version"] > 10**18  # Postgres's clock in nanoseconds
    assert await _config(dsn) == 1

    await ro.clear(KIND, ("acme", "a"))
    cleared = await _row(dsn, ("acme", "a"))
    assert cleared["value"] == "null" and cleared["deleted"] is True
    assert cleared["version"] > first["version"]
    assert await _config(dsn) == 2


async def test_a_second_process_reads_the_table_again_only_once_config_moved(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await ro.put(KIND, ("acme", "a"), 1)
    _another_process(monkeypatch)
    assert await ro.load() == {KIND: {("acme", "a"): 1}}

    # A change that moved no generation is not read: the snapshot is kept.
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("UPDATE loom.runtime_overrides SET value = '2' WHERE kind = $1", KIND)
    finally:
        await conn.close()
    assert await ro.load() == {KIND: {("acme", "a"): 1}}

    # Another process's write moves it: the next read takes the whole table.
    await ro.put(KIND, ("acme", "b"), 3)
    _another_process(monkeypatch)
    assert await ro.load() == {KIND: {("acme", "a"): 2, ("acme", "b"): 3}}


# -- with the test ClickHouse -------------------------------------------------------------


@pytest.fixture
async def client(
    dsn: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[CHClient]:
    """A connected client, with `ro.TABLE` a table of the production definition in a
    ClickHouse database of the test's own."""
    from tests.unit.clickhouse_local import ddl

    database = f"loom_it_overrides_{uuid.uuid4().hex[:10]}"
    ch_client.command(f"CREATE DATABASE {database}")
    try:
        table = f"{database}.runtime_overrides"
        ch_client.command(ddl("runtime_overrides").replace(ro.TABLE, table, 1))
        monkeypatch.setattr(ro, "TABLE", table)
        conn = CHClient()
        await conn.connect()
        monkeypatch.setattr(ch, "get_client", lambda: conn)
        try:
            yield conn
        finally:
            await conn.disconnect()
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


@pytest.mark.usefixtures("ch_target_required")
async def test_the_copy_takes_every_clickhouse_row_and_they_are_served_after_it(
    dsn: str, client: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"key": json.dumps(["acme", "a"]), "value": "3", "deleted": 0, "version": 11},
        {"key": json.dumps(["acme", "b"]), "value": "null", "deleted": 1, "version": 12},
    ]
    ch_client.insert(ro.TABLE, [[KIND, *r.values()] for r in rows], column_names=["kind", *rows[0]])
    # A page a row: each page stores its cursor in `loom.mode_step_passes`.
    monkeypatch.setattr(ro, "_COPY_PAGE", 1)
    step = boot.MODE_STEPS[boot.COPY_OVERRIDES](client, Unfinished())
    assert await mode_steps.run_once(boot.COPY_OVERRIDES, step) == 2
    for source in rows:
        head = await _row(dsn, tuple(json.loads(source["key"])))
        assert head["value"] == source["value"] and head["version"] == source["version"]
        assert head["deleted"] is bool(source["deleted"])
    assert await _config(dsn) == 2
    # A second boot finds the step passed.
    again = boot.MODE_STEPS[boot.COPY_OVERRIDES](client, Unfinished())
    assert await mode_steps.run_once(boot.COPY_OVERRIDES, again) == 0
    # The copy read the test's table; the writes below name the production one.
    monkeypatch.setattr(ro, "TABLE", TABLE)

    # The copied rows are served, and a later write versions above the copied one.
    _another_process(monkeypatch)
    tag = f"it.runtime_overrides.{uuid.uuid4().hex}"
    with query_tag(tag):
        assert (await ro.load()).get(KIND, {}).get(("acme", "a")) == 3
        await ro.put(KIND, ("acme", "a"), 4)
        await ro.clear(KIND, ("acme", "b"))
        assert (await ro.load())[KIND][("acme", "a")] == 4
        await client.query_one("SELECT 1 AS one")  # the tag reaches the log
    assert (await _row(dsn, ("acme", "a")))["version"] > 11
    sent = await _statements(client, tag)
    assert [r["tables"] for r in sent] == [["system.one"]], sent
