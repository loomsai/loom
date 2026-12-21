"""A new Postgres-mode deployment against a live ClickHouse: every migration file applies
to an empty database under LOOM_STORAGE_AUTHORITY=postgres, and the memory tables and the
tenant tables without a vector index end with no partition key and the files' sort keys.

`loom migrate` applies Postgres's files first, and the lock that fences ClickHouse's is a
Postgres row, so the case runs on an empty Postgres database of its own beside the empty
ClickHouse one. Skips cleanly when LOOM_CH_HOST or LOOM_PG_DSN is unset."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema.partition_layout import TENANT_PARTITIONED, UNPARTITIONED
from tests.integration._pg_database import create_database, drop_database
from tests.unit.schema_ddl import ddl

pytestmark = [
    pytest.mark.slow,
    pytest.mark.lite_differs("Loom Lite runs under the ClickHouse authority alone"),
    pytest.mark.skipif(
        not os.environ.get("LOOM_CH_HOST"),
        reason="LOOM_CH_HOST not set — integration tests require a live CH",
    ),
    pytest.mark.skipif(
        not os.environ.get("LOOM_PG_DSN"),
        reason="LOOM_PG_DSN not set: the Postgres authority's migrate needs a Postgres",
    ),
]

ROOT = Path(__file__).resolve().parents[2]


def _dumped(table: str, clause: str) -> str:
    """The key after `clause` at the start of a line of the table's schema dump. Not
    `table_rebuild.layout_of`: it reads the ORDER BY of memory_versions' projection, and
    strips the parentheses system.tables keeps on a partition key."""
    found = re.search(rf"^{clause} (.+)$", ddl(table), re.M)
    assert found, (table, clause)
    return found.group(1)


def test_a_new_postgres_deployment_creates_the_tables_unpartitioned(ch_client: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    schema, telemetry = f"loomitest_layout_{tag}", f"loomitest_layout_{tag}_telemetry"
    admin_dsn = os.environ["LOOM_PG_DSN"]
    pg_name, pg_dsn = asyncio.run(create_database(admin_dsn))
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "LOOM_ENV_FILE": "",
        "LOOM_CH_DATABASE": schema,
        "LOOM_CH_TELEMETRY_DATABASE": telemetry,
        "LOOM_STORAGE_AUTHORITY": "postgres",
        "LOOM_PG_DSN": pg_dsn,
    }
    try:
        ch_client.command(f"CREATE DATABASE {schema}")
        done = subprocess.run(
            [sys.executable, "-m", "server.cli", "migrate"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=900,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert "creates gets no partition key (Postgres authority)" in done.stdout

        files = len(list(MIGRATIONS_DIR.glob("*.sql")))
        ledger = ch_client.query(f"SELECT count() FROM {schema}._migrations FINAL").result_rows
        assert ledger[0][0] == files
        rows = ch_client.query(
            "SELECT name, partition_key, sorting_key FROM system.tables "
            "WHERE database = {d:String} AND name IN {t:Array(String)}",
            parameters={"d": schema, "t": sorted(TENANT_PARTITIONED.keys() | UNPARTITIONED)},
        ).result_rows
        live = {str(name): (str(part), str(order)) for name, part, order in rows}
        assert live.keys() == TENANT_PARTITIONED.keys() | UNPARTITIONED
        for name, (part, order) in live.items():
            # system.tables prints a sort key's columns without the tuple's parentheses
            assert order == _dumped(name, "ORDER BY").removeprefix("(").removesuffix(")"), name
            assert part == ("" if name in UNPARTITIONED else _dumped(name, "PARTITION BY")), name
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {schema} SYNC")
        ch_client.command(f"DROP DATABASE IF EXISTS {telemetry} SYNC")
        asyncio.run(drop_database(admin_dsn, pg_name))
