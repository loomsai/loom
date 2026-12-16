"""The block-number columns against a live ClickHouse, on whichever release the suite
runs on. Where the server sets them only at creation, a migration's `MODIFY SETTING`
rebuilds an empty table in place and lets a table with rows keep its layout; where it
accepts the statement, the table ends the same. Each case migrates one file from its own
directory over a table of its own, with a materialized view that reads it.

Skips cleanly when LOOM_CH_HOST is unset."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core.ch_names import database
from server.core.schema import block_columns as bc

ROOT = Path(__file__).resolve().parents[2]
PAIR = "enable_block_number_column = 1, enable_block_offset_column = 1"

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

# Everything a rebuild must carry over: a codec, a default, a skip index, a projection,
# a TTL and table settings.
_COLUMNS = """(
    id UInt64,
    v String CODEC(ZSTD(3)),
    n UInt32 DEFAULT 7,
    at DateTime DEFAULT now(),
    INDEX v_skip v TYPE bloom_filter(0.01) GRANULARITY 4,
    PROJECTION by_n (SELECT * ORDER BY n)
)
ENGINE = ReplacingMergeTree(n)
PARTITION BY toYYYYMM(at)
ORDER BY id
TTL at + toIntervalDay(3650)
SETTINGS index_granularity = 128, deduplicate_merge_projection_mode = 'rebuild'"""


def _migrate(mig_dir: Path) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-u", "-m", "server.cli", "migrate"]
    return subprocess.run(
        [*command, "--migrations-dir", str(mig_dir)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=300,
    )


@pytest.fixture
def scratch(ch_client: Any, tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """(table, the path of its migration file): an empty table, a materialized view
    that copies its rows into `<table>_log`, and a twin created at once with the pair,
    `<table>_ref`. All dropped, with the file's ledger row, when the test ends."""
    table = f"_itest_blocks_{uuid.uuid4().hex[:8]}"
    name = f"1999{table}.sql"
    ch_client.command(f"CREATE TABLE loom.{table} {_COLUMNS}")
    ch_client.command(f"CREATE TABLE loom.{table}_ref {_COLUMNS}, {PAIR}")
    ch_client.command(f"CREATE TABLE loom.{table}_log (id UInt64) ENGINE = MergeTree ORDER BY id")
    ch_client.command(
        f"CREATE MATERIALIZED VIEW loom.{table}_mv TO loom.{table}_log "
        f"AS SELECT id FROM loom.{table}"
    )
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    try:
        yield table, mig_dir / name
    finally:
        for suffix in ("_mv", "_log", "_ref", "_rebuild", ""):
            ch_client.command(f"DROP TABLE IF EXISTS loom.{table}{suffix} SYNC")
        ch_client.command(
            "ALTER TABLE loom._migrations DELETE WHERE filename = {f:String} "
            "SETTINGS mutations_sync = 2",
            parameters={"f": name},
        )


def _refuses(ch: Any, table: str) -> bool:
    """Whether this server sets the pair only at creation, asked of a table that
    carries it, where the statement changes nothing."""
    try:
        ch.command(f"ALTER TABLE loom.{table}_ref MODIFY SETTING {PAIR}")
    except Exception as e:  # noqa: BLE001 — any other error fails the test below
        assert bc.refused(e), e
        return True
    return False


def _lacking(ch: Any, table: str) -> bool:
    rows = ch.query(bc.LACKING_SQL, parameters={"db": database(), "tables": [table]}).result_rows
    return bool(rows)


def _carriers(ch: Any) -> set[str]:
    rows = ch.query(bc.CARRIERS_SQL, parameters={"db": database()}).result_rows
    return {str(r[0]) for r in rows}


def _ddl(ch: Any, name: str) -> str:
    return str(ch.query(f"SHOW CREATE TABLE loom.{name}").result_rows[0][0])


def _exists(ch: Any, name: str) -> bool:
    rows = ch.query(
        "SELECT count() FROM system.tables WHERE database = {db:String} AND name = {t:String}",
        parameters={"db": database(), "t": name},
    ).result_rows
    return bool(rows[0][0])


def _recorded(ch: Any, name: str) -> bool:
    rows = ch.query(
        "SELECT count() FROM loom._migrations FINAL WHERE filename = {f:String}",
        parameters={"f": name},
    ).result_rows
    return bool(rows[0][0])


def test_an_empty_table_ends_as_one_created_with_the_columns(
    ch_client: Any, scratch: tuple[str, Path]
) -> None:
    table, path = scratch
    assert _lacking(ch_client, table) and not _lacking(ch_client, f"{table}_ref")
    after = "non_replicated_deduplication_window = 1000"
    path.write_text(
        f"ALTER TABLE loom.{table} ADD COLUMN IF NOT EXISTS extra UInt8;\n"
        f"ALTER TABLE loom.{table} MODIFY SETTING {PAIR};\n"
        f"ALTER TABLE loom.{table} MODIFY SETTING {after};\n"
    )
    done = _migrate(path.parent)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _recorded(ch_client, path.name)

    # The statements before and after it applied, in the file's order, and the table is
    # the one a CREATE with the pair gives: columns, codec, index, projection, TTL, settings.
    ch_client.command(f"ALTER TABLE loom.{table}_ref ADD COLUMN IF NOT EXISTS extra UInt8")
    ch_client.command(f"ALTER TABLE loom.{table}_ref MODIFY SETTING {after}")
    assert _ddl(ch_client, table) == _ddl(ch_client, f"{table}_ref").replace(f"{table}_ref", table)
    assert f"{PAIR}, {after}" in _ddl(ch_client, table)
    assert table in _carriers(ch_client) and not _lacking(ch_client, table)
    assert not _exists(ch_client, f"{table}_rebuild")

    # The view reads whichever table holds the name, and a lightweight UPDATE patches it.
    ch_client.command(f"INSERT INTO loom.{table} (id, v) VALUES (1, 'a'), (2, 'b')")
    logged = ch_client.query(f"SELECT id FROM loom.{table}_log ORDER BY id").result_rows
    assert [r[0] for r in logged] == [1, 2]
    ch_client.command(
        f"UPDATE loom.{table} SET v = 'patched' WHERE id = 2",
        settings={"enable_lightweight_update": 1},
    )
    rows = ch_client.query(f"SELECT id, v, n FROM loom.{table} ORDER BY id").result_rows
    assert [tuple(r) for r in rows] == [(1, "a", 7), (2, "patched", 7)]


def test_a_table_with_rows_keeps_them_and_is_named_where_it_keeps_its_layout(
    ch_client: Any, scratch: tuple[str, Path]
) -> None:
    table, path = scratch
    ch_client.command(f"INSERT INTO loom.{table} (id, v) VALUES (1, 'a'), (2, 'b'), (3, 'c')")
    before = _ddl(ch_client, table)
    path.write_text(f"ALTER TABLE loom.{table} MODIFY SETTING {PAIR};\n")
    done = _migrate(path.parent)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _recorded(ch_client, path.name)
    rows = ch_client.query(f"SELECT id, v FROM loom.{table} ORDER BY id").result_rows
    assert [tuple(r) for r in rows] == [(1, "a"), (2, "b"), (3, "c")]
    assert not _exists(ch_client, f"{table}_rebuild")

    if not _refuses(ch_client, table):
        assert not _lacking(ch_client, table)
        return
    # Nothing copied and nothing changed; the run says so, the catalog read the doctor
    # makes names the table, and the read a restamp makes leaves it out.
    assert f"loom.{table} holds 3 rows and keeps its layout" in done.stdout, done.stdout
    assert _ddl(ch_client, table) == before
    assert _lacking(ch_client, table) and table not in _carriers(ch_client)


def test_a_boot_stopped_between_the_twin_and_the_exchange_is_finished_by_the_next(
    ch_client: Any, scratch: tuple[str, Path]
) -> None:
    table, path = scratch
    # What such a boot leaves: the table as it was, its twin created, the file unrecorded.
    ch_client.command(f"CREATE TABLE loom.{table}_rebuild {_COLUMNS}, {PAIR}")
    path.write_text(f"ALTER TABLE loom.{table} MODIFY SETTING {PAIR};\n")
    done = _migrate(path.parent)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _recorded(ch_client, path.name)
    assert not _lacking(ch_client, table)
    assert _ddl(ch_client, table) == _ddl(ch_client, f"{table}_ref").replace(f"{table}_ref", table)
    if _refuses(ch_client, table):
        assert not _exists(ch_client, f"{table}_rebuild")
    ch_client.command(f"INSERT INTO loom.{table} (id, v) VALUES (5, 'e')")
    logged = ch_client.query(f"SELECT id FROM loom.{table}_log").result_rows
    assert [r[0] for r in logged] == [5]


def test_every_table_a_migration_sets_the_columns_on_carries_them(ch_client: Any) -> None:
    # The suite's ClickHouse was migrated from empty: on a server that refuses the
    # ALTER, each of these was rebuilt while empty.
    declared = bc.declared_tables()
    lacking = ch_client.query(
        bc.LACKING_SQL, parameters={"db": database(), "tables": declared}
    ).result_rows
    assert lacking == []
    assert set(declared) <= _carriers(ch_client)
