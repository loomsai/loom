"""scripts/ops/materialize_partitions.py against ClickHouse: after migration
185's statements on a table with rows in three months, the script builds the
word columns and their text indexes into every part, and a rerun issues
nothing. A patch part that an UPDATE leaves is not a part lacking them."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import pytest

from scripts.ops import materialize_partitions as mp
from server.core.paths import MIGRATIONS_DIR
from server.core.schema import build_check as bc

COLUMNS = ["content_excerpt_cased", "content_excerpt_plain"]
INDEXES = {f"{c}_text": c for c in COLUMNS}


@pytest.fixture
def table(ch_client: Any) -> Any:
    name = f"test_materialize_{uuid.uuid4().hex[:10]}"
    ch_client.command(
        f"""
        CREATE TABLE loom.{name}
        (org String, memory_key String, version UInt64, created_at DateTime,
         content_excerpt String, note String DEFAULT '')
        ENGINE = ReplacingMergeTree(version)
        PARTITION BY toYYYYMM(created_at)
        ORDER BY (org, memory_key)
        SETTINGS index_granularity = 256,
                 enable_block_number_column = 1, enable_block_offset_column = 1
        """
    )
    yield name
    ch_client.command(f"DROP TABLE IF EXISTS loom.{name}")


def _lacking(ch: Any, table: str) -> dict[str, int]:
    parts = sum(n for _, n in ch.query(bc.PARTS_SQL, parameters={"table": table}).result_rows)
    stored = ch.query(bc.COLUMN_PARTS_SQL, parameters={"table": table, "columns": COLUMNS})
    out = {c: parts - sum(n for _, col, n in stored.result_rows if col == c) for c in COLUMNS}
    for name, expr in INDEXES.items():
        sql = bc.index_probe_sql(f"loom.{table}", expr, in_partition=False)
        plan = "\n".join(str(r[0]) for r in ch.query(sql).result_rows)
        out[name] = bc.parts_lacking_index(plan, name)
    return out


def _migrate(ch: Any, table: str) -> None:
    """Migration 185's statements, on `table` in place of memory_embeddings."""
    migration = (MIGRATIONS_DIR / "185_memory_spelling_word_indexes.sql").read_text()
    body = "\n".join(ln for ln in migration.splitlines() if not ln.lstrip().startswith("--"))
    for statement in filter(str.strip, body.split(";")):
        ch.command(statement.replace("loom.memory_embeddings", f"loom.{table}"))


def _args(table: str) -> list[str]:
    args = ["--table", table, "--poll-s", "0.2"]
    for c in COLUMNS:
        args += ["--column", c]
    for i in INDEXES:
        args += ["--index", i]
    return args


def test_the_script_builds_every_partition_and_a_rerun_issues_nothing(ch_client, table):
    texts = ["Run DataLakeCatalog and PREWHERE", "open the json file", "the JSON parser, What"]
    rows = [
        ("o", f"k{month}-{i}", 1, datetime(2025, month, 10), texts[i % 3])
        for month in (1, 2, 3)
        for i in range(600)
    ]
    ch_client.insert(
        f"loom.{table}",
        rows,
        column_names=["org", "memory_key", "version", "created_at", "content_excerpt"],
    )
    _migrate(ch_client, table)
    assert _lacking(ch_client, table) == {name: 3 for name in [*COLUMNS, *INDEXES]}

    args = _args(table)
    assert mp.main(args, ch=ch_client) == 4  # the plan, without --yes
    assert mp.main([*args, "--yes"], ch=ch_client) == 0
    assert _lacking(ch_client, table) == {name: 0 for name in [*COLUMNS, *INDEXES]}

    wrong = ch_client.query(
        f"""
        SELECT count() FROM loom.{table}
        WHERE content_excerpt_cased != arrayStringConcat(arrayDistinct(arrayMap(w -> lower(w),
                  arrayFilter(w -> substring(w, 2) != lower(substring(w, 2)),
                  extractAll(content_excerpt, '\\\\b[A-Za-z]{{4,}}\\\\b')))), ' ')
           OR content_excerpt_plain != arrayStringConcat(arrayDistinct(arrayMap(w -> lower(w),
                  arrayFilter(w -> substring(w, 2) = lower(substring(w, 2)),
                  extractAll(content_excerpt, '\\\\b[A-Za-z]{{4,}}\\\\b')))), ' ')
        """
    ).result_rows[0][0]
    assert wrong == 0
    mutations = ch_client.query(
        "SELECT count() FROM system.mutations WHERE database = 'loom' AND table = {t:String}",
        parameters={"t": table},
    ).result_rows[0][0]
    assert mp.main([*args, "--yes"], ch=ch_client) == 0
    assert (
        ch_client.query(
            "SELECT count() FROM system.mutations WHERE database = 'loom' AND table = {t:String}",
            parameters={"t": table},
        ).result_rows[0][0]
        == mutations
    )


def test_a_patch_part_is_not_a_part_lacking_the_columns(ch_client, table):
    rows = [("o", f"k{i}", 1, datetime(2025, 1, 10), "the JSON parser") for i in range(300)]
    ch_client.insert(
        f"loom.{table}",
        rows,
        column_names=["org", "memory_key", "version", "created_at", "content_excerpt"],
    )
    _migrate(ch_client, table)
    args = _args(table)
    assert mp.main([*args, "--yes"], ch=ch_client) == 0
    # A lightweight UPDATE writes a patch part that stores only `note`.
    ch_client.command(f"UPDATE loom.{table} SET note = 'x' WHERE memory_key = 'k1'")
    patches = ch_client.query(
        "SELECT count() FROM system.parts WHERE database = 'loom' AND table = {t:String} "
        "AND active AND startsWith(name, 'patch')",
        parameters={"t": table},
    ).result_rows[0][0]
    assert patches == 1
    assert mp.Build(ch_client, mp.parse(args)).missing() == {}
