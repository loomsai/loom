"""The row-link tables keep a second order, by fact.

`loom.entity_triple_rows` and `loom.entity_edge_rows` are sorted by `memory_id`; the
`by_fact` projection sorts each part by the triple or the pair. These tests pin what
the schema dump must carry for it, the order of the migration's statements, and that
the columns a link names its row by are added without a rewrite of the stored parts.
That ClickHouse reads it is checked against a server
(`tests/integration/test_graph_link_projection.py`).
"""

from __future__ import annotations

import re

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import split_statements
from tests.unit.schema_ddl import ddl

_FACT = {
    "entity_triple_rows": "subject, relation, object",
    "entity_edge_rows": "entity_a, entity_b",
}
_OWN_ORDER = {
    "entity_triple_rows": (
        "org, namespace, memory_id, user_id, content_sha256, subject, relation, object, inferred"
    ),
    "entity_edge_rows": "org, namespace, memory_id, user_id, content_sha256, entity_a, entity_b",
}


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text)


@pytest.mark.parametrize("table", sorted(_FACT))
def test_schema_dump_carries_the_projection_and_its_settings(table: str) -> None:
    # Fails when the dump loses the projection, sorts it by another key, or drops a
    # setting: without the first a ReplacingMergeTree refuses the projection, without
    # the second a lightweight delete is refused on the table.
    squashed = _squash(ddl(table))
    assert (
        "PROJECTION by_fact ( SELECT * ORDER BY org, namespace,"
        f" {_FACT[table]}, memory_id, content_sha256 )"
    ) in squashed
    assert "deduplicate_merge_projection_mode = 'rebuild'" in squashed
    assert "lightweight_mutation_projection_mode = 'rebuild'" in squashed
    # The table's own order stays the one a write and an erasure ask in.
    assert f"ORDER BY ({_OWN_ORDER[table]})" in squashed


@pytest.mark.parametrize("table", sorted(_FACT))
def test_the_migration_sets_adds_then_materializes(table: str) -> None:
    # Fails when the projection is added before the settings that allow it, when the
    # parts stored before the migration are never given it, or when a statement
    # cannot run a second time.
    (path,) = MIGRATIONS_DIR.glob("*_graph_links_by_fact.sql")
    statements = [_squash(s) for s in split_statements(path.read_text())]
    steps = [s for s in statements if f"loom.{table} " in s]
    assert [s.split(f"loom.{table} ", 1)[1].split(" ", 2)[:2] for s in steps] == [
        ["MODIFY", "SETTING"],
        ["ADD", "PROJECTION"],
        ["MATERIALIZE", "PROJECTION"],
    ]
    assert "ADD PROJECTION IF NOT EXISTS by_fact" in steps[1]


_KEY_COLUMNS = (
    "`agent` LowCardinality(String) DEFAULT ''",
    "`session_id` String DEFAULT ''",
    "`memory_key` String DEFAULT ''",
)


@pytest.mark.parametrize("table", sorted(_FACT))
def test_a_link_table_carries_its_rows_key_outside_its_order(table: str) -> None:
    # Fails when the dump loses a column of the key a link names its row by, or gives it
    # a default a stored row's key can be. The table's order is pinned above: a keyed
    # copy of a link replaces the stored one only while the key is outside it.
    squashed = _squash(ddl(table))
    assert all(column in squashed for column in _KEY_COLUMNS)
    (path,) = MIGRATIONS_DIR.glob("*_graph_link_row_key.sql")
    (added,) = [
        _squash(s) for s in split_statements(path.read_text()) if f"loom.{table} " in _squash(s)
    ]
    assert added == f"ALTER TABLE loom.{table} " + ", ".join(
        f"ADD COLUMN IF NOT EXISTS {column}" for column in _KEY_COLUMNS
    )


def test_no_migration_after_the_key_columns_materializes_on_a_link_table() -> None:
    # A MATERIALIZE on a link table rewrites every stored part: the columns are written
    # into the parts stored before them, and the projection of those parts is left
    # without them, so a read by fact would read those parts in the table's own order.
    # Fails when the migration that adds the key columns, or one after it, does that.
    (keys,) = MIGRATIONS_DIR.glob("*_graph_link_row_key.sql")
    number = int(keys.name.split("_", 1)[0])
    later = [p for p in MIGRATIONS_DIR.glob("*.sql") if int(p.name.split("_", 1)[0]) >= number]
    assert keys in later
    for path in later:
        for statement in split_statements(path.read_text()):
            squashed = _squash(statement)
            if any(f"loom.{table} " in squashed for table in _FACT):
                assert "MATERIALIZE" not in squashed.upper(), (path.name, squashed)
