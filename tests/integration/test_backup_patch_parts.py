"""A native BACKUP after a retention restamp, taken as the backup page says
(docs/operations/backup-and-recovery.md, "Patch parts and a native backup"), with the
statements read from the page. The restamp's lightweight UPDATE leaves a patch part,
which BACKUP does not copy, so the page folds the patches into the parts first: the
restored table then holds the stamps the live one answers.

The table is a scratch copy of `loom.documents`, which carries the block-number
columns a patch part names its rows by, backed up to the `backups` disk that
`dev/ci_start_clickhouse.sh` mounts. Skips without LOOM_CH_HOST, without that disk, and
where the restamp writes no patch part (lightweight updates off)."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.erasure.domain.retention_restamp import Entry, Statement
from server.erasure.store.retention_restamp import lightweight_update, restamp_sql
from server.storage import retention_state
from tests.integration._documented_sql import statements
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("LOOM_CH_HOST"),
        reason="LOOM_CH_HOST not set — integration tests require a live CH",
    ),
    pytest.mark.oldest_clickhouse,
]

# The page's steps 2, 3, 4 and 6; tests/unit/test_pages_match_code.py checks step 6 on
# replicated tables.
_LIST, _FOLD, _CHECK, _WRITTEN, _ = statements(
    "operations/backup-and-recovery.md", "Patch parts and a native backup", level=3
)


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
async def scratch(ch: Any) -> AsyncIterator[str]:
    """A table created from `loom.documents`' DDL; it and its restore are dropped."""
    if not await ch.query_one("SELECT name FROM system.disks WHERE name = 'backups'"):
        pytest.skip("this ClickHouse has no 'backups' disk (dev/clickhouse-ci/backups.xml)")
    table = f"backup_it_{uuid.uuid4().hex[:8]}"
    ddl = (await ch.query_one("SHOW CREATE TABLE loom.documents"))["statement"]
    await ch.execute(ddl.replace("loom.documents", f"loom.{table}", 1))
    try:
        lightweight = await retention_state.lightweight_tables(ch)
        if retention_state.rewrite_path(f"loom.{table}", lightweight):
            pytest.skip("a restamp of this table is a mutation here: it writes no patch part")
        yield table
    finally:
        for name in (table, f"{table}_restored"):
            await ch.execute(f"DROP TABLE IF EXISTS loom.{name} SYNC")


async def _restamp(ch: Any, table: str, org: str, days: int) -> None:
    """The restamp worker's statement for namespace `eng` of `org`, at `days`."""
    statement = Statement((Entry(org, "eng", naive_utc_now(), days),))
    set_clause, where, params = restamp_sql(statement, retention=True, warm=False)
    await lightweight_update(table, set_clause, where, params, ch=ch)


async def _patched_tables(ch: Any) -> set[str]:
    return {r["table"] for r in await ch.query_all(_LIST)}


async def _patched_since(ch: Any, since: datetime) -> set[str]:
    await ch.execute("SYSTEM FLUSH LOGS part_log")
    sql = _WRITTEN.replace("'<the time from step 1>'", "{since:DateTime}")
    return {r["table"] for r in await ch.query_all(sql, params={"since": since})}


async def _stamps_per_part(ch: Any, table: str, apply: int) -> dict[str, int]:
    sql = _CHECK.replace("loom.<table>", table).replace(
        "apply_patch_parts = 0", f"apply_patch_parts = {apply}"
    )
    _, _, rows = await ch.query_columns(sql)
    return {part: int(stamps) for part, stamps in rows}


async def _days(ch: Any, table: str) -> list[int]:
    rows = await ch.query_all(f"SELECT DISTINCT retention_days AS d FROM {table} ORDER BY d")
    return [int(r["d"]) for r in rows]


async def _step_one(ch: Any) -> datetime:
    """Step 1's time, a second after the last write: event_time counts whole seconds, so
    a patch part written just before stays out of step 6."""
    await asyncio.sleep(1)
    return (await ch.query_one("SELECT now() AS t"))["t"]


async def _fold(ch: Any, table: str) -> None:
    """Steps 3 and 4."""
    await ch.execute(_FOLD.replace("loom.<table>", table))
    base = await _stamps_per_part(ch, table, 0)
    assert base and base == await _stamps_per_part(ch, table, 1)


async def _merge_patches_away(ch: Any, scratch: str) -> None:
    """A merge applies the patches; the server removes them about half a minute later,
    and step 2's query lists them no more."""
    await ch.execute(f"OPTIMIZE TABLE loom.{scratch} FINAL")

    async def gone() -> bool:
        return scratch not in await _patched_tables(ch)

    await eventually(gone, max_wait=120, interval=2, description="the merged patch parts to go")


@pytest.mark.asyncio
async def test_a_backup_after_the_fold_restores_the_restamped_stamps(ch: Any, scratch: str) -> None:
    table = f"loom.{scratch}"
    org = unique_org("backup")
    await ch.execute(
        f"INSERT INTO {table} (org, namespace, source_uri, content, version, retention_days)"
        " SELECT {org:String}, 'eng', concat('doc://', toString(number)), 'a document', 1, 30"
        " FROM numbers(5)",
        params={"org": org},
        settings={"async_insert": 0},
    )
    # No merge applies the patch before the fold does.
    await ch.execute(f"SYSTEM STOP MERGES {table}")
    await _restamp(ch, table, org, 90)
    assert await _days(ch, table) == [90]

    # The page's steps: no patch part is written while they run, and the restore holds
    # the stamps the live table answers.
    since = await _step_one(ch)
    assert scratch in await _patched_tables(ch)
    # Step 4's check tells the unfolded patch apart.
    assert await _stamps_per_part(ch, table, 0) != await _stamps_per_part(ch, table, 1)
    await ch.execute(f"SYSTEM START MERGES {table}")
    await _fold(ch, table)
    await ch.execute(f"BACKUP TABLE {table} TO Disk('backups', '{scratch}')")
    assert scratch not in await _patched_since(ch, since)
    await ch.execute(f"RESTORE TABLE {table} AS {table}_restored FROM Disk('backups', '{scratch}')")
    assert await _days(ch, f"{table}_restored") == await _days(ch, table) == [90]

    # A restamp during the steps writes a patch part the backup may lack. Step 6 lists it
    # even once a merge has applied it and the server has removed it.
    since = await _step_one(ch)
    await _restamp(ch, table, org, 120)
    await _merge_patches_away(ch, scratch)
    assert scratch in await _patched_since(ch, since)
