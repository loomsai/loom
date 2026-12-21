"""Unit tests for server/identity/store/grants.py."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.identity.store.grants import find_active_grant, insert_row, list_active


class StubCH:
    def __init__(self) -> None:
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_returns: list[dict[str, Any] | None] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        self.query_one_calls.append((sql, params or {}))
        return self.query_one_returns.pop(0) if self.query_one_returns else None

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def insert(self, table, rows, settings=None):
        self.insert_calls.append((table, rows, settings or {}))


@pytest.mark.asyncio
async def test_insert_row_forces_synchronous_visibility() -> None:
    ch = StubCH()
    await insert_row(
        {
            "org": "clickhouse",
            "namespace": "ns",
            "subject": "alice",
            "role": "writer",
            "granted_at": datetime(2026, 5, 17, tzinfo=UTC),
            "granted_by": "admin",
            "revoked_at": None,
            "version": 1,
        },
        ch=ch,
    )
    table, _, settings = ch.insert_calls[0]
    assert table == "loom.namespace_grants"
    assert settings.get("async_insert") == 0


@pytest.mark.asyncio
async def test_list_active_excludes_revoked() -> None:
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {
                "subject": "alice",
                "role": "writer",
                "granted_at": datetime(2026, 5, 1, tzinfo=UTC),
                "granted_by": "admin",
            },
        ]
    )
    rows = await list_active("clickhouse", "ns", limit=50, ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "revoked_at IS NULL" in sql
    assert "ORDER BY granted_at DESC" in sql
    assert params["lim"] == 50
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_find_active_grant_filters_to_subject() -> None:
    """revoke flow: look up the live grant by (org, ns, subject), use
    its role + granted_by to write a matching revoke row."""
    ch = StubCH()
    ch.query_one_returns.append({"role": "writer", "granted_by": "admin"})
    out = await find_active_grant("clickhouse", "ns", "alice", ch=ch)
    sql, params = ch.query_one_calls[0]
    assert "subject = {sub:String}" in sql
    assert "revoked_at IS NULL" in sql
    assert params["sub"] == "alice"
    assert out is not None and (out.role, out.granted_by) == ("writer", "admin")


@pytest.mark.asyncio
async def test_find_active_grant_returns_none_when_revoked() -> None:
    """If the live row is gone, revoke returns False without writing."""
    ch = StubCH()
    ch.query_one_returns.append(None)
    out = await find_active_grant("clickhouse", "ns", "alice", ch=ch)
    assert out is None


@pytest.mark.asyncio
async def test_lineage_reach_reads_each_subjects_best_live_grant_in_clickhouse() -> None:
    """A collection's lineage reach: each subject's highest live grant over the lineage,
    read at sequential consistency, a subject with no rank left out."""
    from server.core.ch import sequential_reads_active
    from server.identity.store.grants import lineage_reach

    seen: list[bool] = []

    class Reach(StubCH):
        async def query_all(self, sql, params=None):
            seen.append(sequential_reads_active())
            return await super().query_all(sql, params)

    ch = Reach()
    ch.query_all_returns.append(
        [
            {"subject": "user:ada@example.com", "rank": 2},
            {"subject": "user:bo@example.com", "rank": 0},
        ]
    )
    reach = await lineage_reach("acme", ["team/docs", "team"], ch=ch)
    assert reach == {"user:ada@example.com": 2}
    sql, params = ch.query_all_calls[0]
    assert "FINAL" in sql and "revoked_at IS NULL AND status = 'active'" in sql
    assert params == {"org": "acme", "nss": ["team/docs", "team"]}
    assert seen == [True]


@pytest.mark.asyncio
async def test_lineage_reach_reads_the_postgres_head(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.store import grants

    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append((sql, args))
        return [{"subject": "everyone", "rank": 1}]

    monkeypatch.setattr(grants.pg, "enabled", lambda: True)
    monkeypatch.setattr(grants.pg, "fetch_rows", fetch_rows)
    assert await grants.lineage_reach("acme", ["team"]) == {"everyone": 1}
    ((sql, args),) = calls
    assert "namespace = ANY($2::text[])" in sql and "GROUP BY subject" in sql
    assert args == ("acme", ["team"])
    assert await grants.lineage_reach("acme", []) == {} and len(calls) == 1
