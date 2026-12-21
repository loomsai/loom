"""`loom.discussion_turns` keeps the settings fixed at CREATE: granules of 16 wide rows,
a dedup window for retried inserts, the key every read names and the speaker-key index;
the per-turn author kind is added with an empty default and changes no key."""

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


def test_the_author_kind_column_is_added_after_the_permalinks_with_an_empty_default() -> None:
    (migration,) = sorted(
        (ROOT / "schemas" / "migrations").glob("*_discussion_turn_author_kind.sql")
    )
    sql = " ".join(re.sub(r"--[^\n]*", "", migration.read_text()).split())
    assert sql == (
        "ALTER TABLE loom.discussion_turns ADD COLUMN IF NOT EXISTS `turn_author_kind` "
        "Array(LowCardinality(String)) DEFAULT [] AFTER `turn_permalink`;"
    )
    ddl = " ".join(_statement((ROOT / "schemas" / "schema.sql").read_text()).split())
    assert (
        "`turn_permalink` Array(String), `turn_author_kind` Array(LowCardinality(String)) "
        "DEFAULT [], `turn_confidence`" in ddl
    )
    assert "ORDER BY (org, namespace, source_uri, revision)" in ddl
    assert "ReplacingMergeTree(version)" in ddl
