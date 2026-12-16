"""The version history keeps a second order of its key columns, by key.

`loom.memory_versions` is sorted by the identity tuple before the key; the `by_key`
projection sorts the key columns of each part by the key, so a read that names a key and
no identity finds the identities that hold it in the key's range. These tests pin what
the schema dump must carry for it, the order of the migration's statements, and that the
read which uses it takes only identities from it. That ClickHouse answers that read from
the projection is checked against a server, in the query log of a run whose keys lie
beside each other in key order (`tests/integration/test_run_as_served_scale.py`).
"""

from __future__ import annotations

import re

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import split_statements
from server.memory.store import past_time as store
from server.storage import retention_overrides, retention_state
from tests.unit.schema_ddl import ddl

_KEY_COLUMNS = "org, namespace, memory_key, agent, user_id, session_id"


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_schema_dump_carries_the_projection_and_its_settings() -> None:
    # Fails when the dump loses the projection, sorts it by another key, gives it a
    # column that holds content, or drops a setting: without the first a
    # ReplacingMergeTree refuses the projection, without the second a lightweight
    # delete is refused on the table.
    squashed = _squash(ddl("memory_versions"))
    assert f"PROJECTION by_key ( SELECT {_KEY_COLUMNS} ORDER BY {_KEY_COLUMNS} )" in squashed
    assert "deduplicate_merge_projection_mode = 'rebuild'" in squashed
    assert "lightweight_mutation_projection_mode = 'rebuild'" in squashed
    # The table's own order stays the one a read by key and a write ask in.
    assert "ORDER BY (org, namespace, agent, user_id, session_id, memory_key, version)" in squashed


def test_the_migration_sets_adds_then_materializes() -> None:
    # Fails when the projection is added before the settings that allow it, when the
    # parts stored before the migration are never given it, or when a statement
    # cannot run a second time.
    (path,) = MIGRATIONS_DIR.glob("*_memory_versions_by_key.sql")
    steps = [_squash(s) for s in split_statements(path.read_text())]
    assert [s.split("loom.memory_versions ", 1)[1].split(" ", 2)[:2] for s in steps] == [
        ["MODIFY", "SETTING"],
        ["ADD", "PROJECTION"],
        ["MATERIALIZE", "PROJECTION"],
    ]
    assert "ADD PROJECTION IF NOT EXISTS by_key" in steps[1]


def test_the_ladder_takes_only_identities_from_the_projection() -> None:
    # Fails when the statement serves a version from the read by key, which runs
    # without FINAL: the versions come from the outer read of the table's own order.
    sql = _squash(store._LADDER_SQL)
    outer, inner = sql.split(" IN ( SELECT ", 1)
    assert "FROM loom.memory_versions FINAL" in outer
    names, rest = inner.split(" FROM loom.memory_versions WHERE ", 1)
    assert names == "agent, user_id, session_id, memory_key"
    assert rest.startswith("org = {org:String} AND namespace = {ns:String} AND memory_key IN")
    # Both reads are bounded to the caller's read scope.
    assert sql.count(store._SCOPE) == 2


def test_no_restamp_reaches_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    # ClickHouse answers no read of a table from a projection while the table holds a
    # patch part, and the retention restamp sends the one lightweight update. Fails
    # when a restamp reaches the version history: under the Postgres authority its
    # clause reads no stamp, whichever tables hold the warm volume, and a
    # ClickHouse-only deployment runs no restamp.
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    warm = frozenset({"loom.memory_versions"})
    assert retention_overrides.stamp_targets("loom.memory_versions", warm) == frozenset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert not retention_state.stamped_clauses()
