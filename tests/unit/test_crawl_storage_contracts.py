"""Every crawl membership version carries its complete declared row."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.source_crawl import Expansion
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import crawl_publication as publication
from tests.unit.schema_ddl import columns

pytestmark = pytest.mark.asyncio


class _Rows:
    def __init__(self) -> None:
        self.version = 100
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_one(self, sql: str, *, params: dict[str, Any]) -> dict[str, int]:
        assert sql.startswith("SELECT greatest(") and "max(version) + 1" in sql
        assert params["k0"] == "org"
        self.version += 1
        return {"v": self.version}

    async def query_all(self, sql: str, *, params: dict[str, Any]):
        assert "FROM loom.knowledge_group_members FINAL" in sql
        assert params == {
            "org": "org",
            "ns": "mirror",
            "id": "source",
            "found": ["new@example.com"],
            "limit": 5,
        }
        return [{"group": "old@example.com"}]

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert all(set(row) == set(columns(table.removeprefix("loom."))) for row in rows)
        self.inserted.append((table, copy.deepcopy(rows)))


async def test_complete_group_replacement_clears_removed_members_without_losing_columns() -> None:
    rows = _Rows()
    source = KnowledgeSource("org", "namespace", "name", "gdrive", "source", mirror="mirror")
    now = datetime.now(UTC)
    expansion = Expansion("customer", (), (("new@example.com", ("person@example.com",)),))
    await publication.groups(source, expansion, now, maximum=4, ch=rows)
    assert rows.inserted == [
        (
            publication.GROUPS,
            [
                {
                    "org": "org",
                    "namespace": "mirror",
                    "source_id": "source",
                    "group": "new@example.com",
                    "name": "name",
                    "members": ["person@example.com"],
                    "read_at": now,
                    "deleted": False,
                    "version": 101,
                },
                {
                    "org": "org",
                    "namespace": "mirror",
                    "source_id": "source",
                    "group": "old@example.com",
                    "name": "name",
                    "members": [],
                    "read_at": now,
                    "deleted": True,
                    "version": 101,
                },
            ],
        )
    ]
