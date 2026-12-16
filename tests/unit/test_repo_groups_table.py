"""`loom.code_repo_groups`: the migration's key and columns, what a namespace retire
purges, its erasure classification, and the statements the store sends.

These fail when a write row and the table's columns drift apart, when a retire would purge
a group that names the namespace, and when a read of the row an edit replaces could miss
another replica's last write.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from server.code.app.index import retire
from server.code.domain.repo_groups import MAX_GROUPS_PER_ORG, GroupRecord
from server.code.store import repo_groups as store
from server.erasure.store.census import NO_MEMORY_CONTENT
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]


def _migration() -> str:
    (path,) = sorted((ROOT / "schemas" / "migrations").glob("*_code_repo_groups.sql"))
    return path.read_text()


def _columns(sql: str) -> list[str]:
    return re.findall(r"^\s*`(\w+)`", sql, re.M)


def test_the_table_is_keyed_by_org_and_name_and_has_no_namespace_column() -> None:
    """No namespace column: `code_tables_keyed_by_namespace` purges every code table with
    org and namespace when a repository is removed, and a group naming that namespace
    must stay (its readers skip a member no longer indexed)."""
    sql = _migration()
    assert "ENGINE = ReplacingMergeTree(version)" in sql
    assert "ORDER BY (org, repo_group)" in sql
    assert "non_replicated_deduplication_window = 1000" in sql
    cols = _columns(sql)
    assert "namespace" not in cols and "org" in cols
    assert not {"user_id", "actor", "subject"} & set(cols)


async def test_a_namespace_retire_leaves_the_table_out() -> None:
    """The retire reads the tables it purges from `system.columns`: given this table's
    columns beside a table it purges, it names only the other one."""
    ch = RecordingCH().on(
        "FROM system.columns",
        [
            {"table": "code_chunks", "cols": ["org", "namespace", "path"]},
            {"table": "code_repo_groups", "cols": _columns(_migration())},
        ],
    )
    assert await retire.code_tables_keyed_by_namespace(ch) == ["loom.code_chunks"]


def test_erasure_classifies_it_as_holding_no_memory_content() -> None:
    assert "loom.code_repo_groups" in NO_MEMORY_CONTENT


class _CH:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.queries: list[tuple[str, dict[str, Any], Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], *, settings: Any = None) -> Any:
        self.queries.append((sql, params, settings))
        return self.rows

    async def insert(self, table: str, rows: list[dict[str, Any]], *, settings: Any) -> None:
        self.inserts.append((table, rows, settings))


def _rec(**over: Any) -> GroupRecord:
    at = datetime(2026, 1, 2, 3, 4, 5)
    fields: dict[str, Any] = {
        "org": "acme",
        "repo_group": "checkout",
        "members": ("orders", "billing"),
        "description": "pay",
        "created_at": at,
        "updated_at": at,
        "is_deleted": False,
        "version": 7,
    }
    return GroupRecord(**(fields | over))


async def test_a_write_carries_every_column_and_lands_once_per_base_version() -> None:
    ch = _CH()
    await store.write_group(_rec(is_deleted=True), base_version=6, ch=ch)
    ((table, (row,), settings),) = ch.inserts
    assert table == "loom.code_repo_groups"
    assert list(row) == _columns(_migration())
    assert row["members"] == ["orders", "billing"] and row["is_deleted"] == 1
    assert settings == {
        "async_insert": 0,
        "wait_for_async_insert": 1,
        "insert_deduplication_token": "code.repo_group:acme:checkout:6",
    }


async def test_the_row_an_edit_replaces_is_read_fresh_deleted_or_not() -> None:
    row = {**_rec(is_deleted=True).__dict__, "members": ["orders", "billing"], "is_deleted": 1}
    ch = _CH([row])
    got = await store.fetch_group("acme", "checkout", ch=ch)
    assert got == _rec(is_deleted=True)
    ((sql, params, settings),) = ch.queries
    assert "FINAL" in sql and "is_deleted" not in sql.split("WHERE", 1)[1]
    assert params == {"org": "acme", "name": "checkout"}
    assert settings == {"select_sequential_consistency": 1}
    assert await store.fetch_group("acme", "nosuch", ch=_CH()) is None


async def test_the_org_list_reads_live_groups_one_past_the_cap() -> None:
    ch = _CH()
    await store.groups_of_org("acme", ch=ch)
    await store.groups_of_org("acme", fresh=True, ch=ch)
    (sql, params, cached), (_, _, fresh) = ch.queries
    assert sql.split("WHERE", 1)[1].lstrip().startswith("org = {org:String}")
    assert "is_deleted = 0" in sql and "ORDER BY repo_group" in sql
    assert params == {"org": "acme", "limit": MAX_GROUPS_PER_ORG + 1}
    assert cached is None and fresh == {"select_sequential_consistency": 1}
