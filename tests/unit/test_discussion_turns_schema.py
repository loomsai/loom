"""`loom.discussion_turns` keeps the settings fixed at CREATE: granules of 16 wide rows,
a dedup window for retried inserts, the key every read names and the speaker-key index."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _statement(sql: str) -> str:
    """The table's CREATE statement, its comments dropped."""
    sql = re.sub(r"--[^\n]*", "", sql)
    start = sql.index("CREATE TABLE IF NOT EXISTS loom.discussion_turns")
    return sql[start : sql.index(";", start)]


def test_the_migration_fixes_the_table_settings() -> None:
    (migration,) = sorted((ROOT / "schemas" / "migrations").glob("*_discussion_turns.sql"))
    ddl = " ".join(_statement(migration.read_text()).split())
    assert "index_granularity = 16" in ddl
    assert "non_replicated_deduplication_window = 1000" in ddl
    assert "ORDER BY (org, namespace, source_uri, revision)" in ddl
    assert re.search(r"INDEX speaker_keys_bloom speaker_keys TYPE bloom_filter", ddl)
    assert "ReplacingMergeTree(version)" in ddl


def test_the_schema_dump_keeps_the_granularity() -> None:
    ddl = " ".join(_statement((ROOT / "schemas" / "schema.sql").read_text()).split())
    assert "index_granularity = 16" in ddl
