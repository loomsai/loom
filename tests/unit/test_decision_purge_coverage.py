"""Every table that names a memory by key or id is purged with an extractor decision or
says why not: a table added with such a column and in neither map fails here. Postgres
tables are pinned in tests/unit/test_pg_authority.py."""

from __future__ import annotations

from server.memory.store import decision_purge
from tests.unit.schema_ddl import columns, tables

_KEYED = {
    "memory_key",
    "memory_keys",
    "memory_id",
    "parent_memory_key",
    "cited_keys",
    "window_keys",
}
_CH = {t for t in decision_purge.DECISION_PURGE_TABLES if not t.startswith("pg:")}


def test_every_table_naming_a_memory_is_purged_or_says_why_not() -> None:
    named = {f"loom.{t}" for t in tables() if _KEYED & set(columns(t))}
    assert named - _CH - set(decision_purge.NOT_PURGED) == set()
    assert not _CH & set(decision_purge.NOT_PURGED)


def test_every_reason_says_something() -> None:
    for why in (
        *decision_purge.DECISION_PURGE_TABLES.values(),
        *decision_purge.NOT_PURGED.values(),
    ):
        assert len(why) >= 20, why


def test_every_listed_table_exists() -> None:
    assert {t.removeprefix("loom.") for t in _CH | set(decision_purge.NOT_PURGED)} <= tables()


def test_the_mutation_tables_carry_a_projection() -> None:
    from tests.unit.schema_ddl import ddl

    for table in decision_purge.MUTATION_TABLES:
        assert "PROJECTION" in ddl(table), table
