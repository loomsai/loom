"""`loom erasure-re-verify --purge`: the rows an older build's erasure stamped, counted
and deleted in the tables the census counts and the alias map, bounded by the saga's
census time."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from server.erasure.store import census, stamped
from server.erasure.store.mutations import LIGHTWEIGHT_PURGE_TABLES, TOMBSTONED_BY

_CUT = datetime(2026, 1, 2, 3, 4, 5)
_SCHEMA = (Path(__file__).resolve().parents[2] / "schemas" / "schema.sql").read_text()


def _columns(table: str) -> set[str]:
    m = re.search(
        rf"CREATE TABLE IF NOT EXISTS {re.escape(table)}\n\((.*?)\n\)\nENGINE", _SCHEMA, re.S
    )
    assert m, table
    return set(re.findall(r"^\s+`([a-z_0-9]+)`", m.group(1), re.M))


class _CH:
    """One memory key, one record; every count finds a row and every mutation is done."""

    def __init__(self) -> None:
        self.counts: list[tuple[str, dict[str, Any]]] = []
        self.commands: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.counts.append((" ".join(sql.split()), params or {}))
        return {"n": 1}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "system.mutations" in sql:
            return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        if "DISTINCT namespace, memory_key" in sql:
            return [{"namespace": "ns", "memory_key": "k"}]
        if "toString(record_id) AS id" in sql:
            return [{"id": "00000000-0000-0000-0000-000000000001"}]
        return []

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.commands.append((" ".join(sql.split()), params or {}))


def test_the_stamped_tables_are_census_tables() -> None:
    assert set(stamped.STAMPED) <= set(census.census_tables("namespace"))
    # the delete takes every row the count finds: no census exception applies
    assert not [s.table for s in census._CENSUS if s.table in stamped.STAMPED and s.not_residue]
    for table, pred in stamped.STAMPED.items():
        for col in re.findall(r"\b([a-z_]+) (?:<=|IS|=)", pred):
            assert col in _columns(table), (table, col)


def _deletes(ch: _CH) -> list[tuple[str, str, dict[str, Any]]]:
    """(table, statement, params) of each delete the fake ran."""
    return [(sql.split()[2], sql, params) for sql, params in ch.commands if "DELETE" in sql]


def test_a_namespace_scope_counts_and_deletes_by_the_census_time() -> None:
    ch = _CH()
    found = asyncio.run(stamped.count_stamped("o", "namespace", ["a", "b"], before=_CUT, ch=ch))
    assert set(found) == set(stamped.STAMPED) and all(n == 1 for n in found.values())
    for sql, params in ch.counts:
        assert "namespace IN {ns:Array(String)}" in sql and " FINAL" not in sql
        assert params == {"org": "o", "cut": _CUT, "ns": ["a", "b"]}

    ch = _CH()
    asyncio.run(stamped.delete_stamped("o", "namespace", ["a", "b"], before=_CUT, ch=ch))
    deletes = _deletes(ch)
    assert [table for table, _, _ in deletes] == list(stamped.STAMPED)
    for table, sql, params in deletes:
        # what the old saga stamped and nothing written since
        if table in LIGHTWEIGHT_PURGE_TABLES:
            assert sql.startswith(f"DELETE FROM {table} WHERE"), sql
        else:  # a narrow table: the bytes leave when the mutation finishes
            assert sql.startswith(f"ALTER TABLE {table} DELETE WHERE"), sql
        assert stamped.STAMPED[table] in sql and params["cut"] == _CUT
        assert params["ns"] == ["a", "b"]


def test_a_user_scope_deletes_by_its_steps_every_table_it_counts() -> None:
    """A user saga stamped the shared copies promoted from the user's memories and the
    search rows of those copies and of the summaries: the census counts them in a user's
    scope, and the user steps delete them as they bind them, each limited to the rows
    tombstoned by the census time. A mutation on a replicated table takes no subquery
    (code 36)."""
    ch = _CH()
    found = asyncio.run(stamped.count_stamped("o", "user_id", "alice", before=_CUT, ch=ch))
    counted = {sql.split()[5]: sql for sql, _ in ch.counts}  # SELECT count() AS n FROM t
    assert "promoted_from" in counted["loom.shared"]
    assert "scope = 'shared'" in counted["loom.memory_embeddings"]
    assert "has(tags, 'consolidated')" in counted["loom.memory_embeddings"]

    ch = _CH()
    asyncio.run(stamped.delete_stamped("o", "user_id", "alice", before=_CUT, ch=ch))
    deletes = _deletes(ch)
    # and the records' history, which an older saga deleted, under the same bound
    assert {table for table, _, _ in deletes} == set(found) | {"loom.memory_record_versions"}
    for table, sql, params in deletes:
        assert "SELECT" not in sql, sql
        assert stamped.STAMPED.get(table, TOMBSTONED_BY) in sql and params["cut"] == _CUT, sql
    embeddings = [sql for table, sql, _ in deletes if table == "loom.memory_embeddings"]
    assert any("scope = 'shared'" in sql for sql in embeddings)
    assert any("has(tags, 'consolidated')" in sql for sql in embeddings)
    # the shared copies' search rows before the copies; loom.memory, read by the rest, last
    tables = [table for table, _, _ in deletes]
    assert tables.index("loom.memory_embeddings") < tables.index("loom.shared")
    assert tables[-1] == "loom.memory" and tables.count("loom.memory") == 2


def test_the_owner_steps_are_the_steps_an_older_build_ran_as_a_stamp() -> None:
    for scope in ("namespace", "user_id"):
        owners = stamped.owner_steps(scope)
        assert owners and not any(step.startswith("pg_") for step in owners)
        assert {"documents.tombstone", "chunks.supersede"} <= owners
    assert {"memory.tombstone", "entity_canonical_map.tombstone"} <= stamped.owner_steps(
        "namespace"
    )
    assert {"memory.retire", "working_memory.tombstone"} <= stamped.owner_steps("user_id")
