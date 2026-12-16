"""Unit tests for server/insights/store/admin.py."""

from __future__ import annotations

from typing import Any

import pytest

from server.insights.store import admin as admin_repo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


class StubCH:
    def __init__(self) -> None:
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        raise AssertionError("not used")

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def insert(self, table, rows, settings=None):
        self.insert_calls.append((table, rows, settings or {}))


@pytest.mark.asyncio
async def test_list_loom_tables_filters_inner_bookkeeping() -> None:
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {"database": "loom", "name": "memory"},
            {"database": "loom", "name": ".inner_id.some-mv"},
            {"database": "loom", "name": "audit_log"},
            {"database": "loom_telemetry", "name": "sli_minute"},
        ]
    )
    out = await admin_repo.list_loom_tables(ch=ch)
    assert "memory" in out
    assert "audit_log" in out
    assert "loom_telemetry.sli_minute" in out
    # CH MV inner_id bookkeeping is excluded.
    assert all(not n.startswith(".inner") for n in out)


@pytest.mark.asyncio
async def test_audit_summary_optional_filters() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await admin_repo.audit_summary(3600, ch=ch)
    sql, _ = ch.query_all_calls[0]
    # By org too: the handler sums each event type over the orgs its caller may read.
    assert "GROUP BY org, event_type" in sql
    # No org/namespace filter when not supplied.
    assert "org = {p_org:String}" not in sql


@pytest.mark.asyncio
async def test_events_tail_threads_all_filters() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await admin_repo.events_tail(
        60,
        100,
        orgs=["clickhouse"],
        filters={
            "namespace": "ns",
            "agent": "bot",
            "operation": "memory.set",
            "success": False,
        },
        ch=ch,
    )
    sql, params = ch.query_all_calls[0]
    assert "org IN {orgs:Array(String)}" in sql and params["orgs"] == ["clickhouse"]
    assert "operation = {p_operation:String}" in sql
    assert "success = {p_success:Bool}" in sql
    assert params["p_success"] is False


@pytest.mark.asyncio
async def test_fleet_cost_namespace_omits_namespaces_distinct() -> None:
    """When grouping by namespace, the redundant namespaces_distinct
    column shouldn't appear (group is already namespace)."""
    ch = StubCH()
    ch.query_all_returns.append([])
    await admin_repo.fleet_cost(3600, 20, "namespace", ch=ch)
    sql, _ = ch.query_all_calls[0]
    assert "namespaces_distinct" not in sql


@pytest.mark.asyncio
async def test_fleet_cost_agent_includes_namespaces_distinct() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await admin_repo.fleet_cost(3600, 20, "agent", ch=ch)
    sql, _ = ch.query_all_calls[0]
    assert "uniqExact(namespace) AS namespaces_distinct" in sql


@pytest.mark.asyncio
async def test_budget_violations_org_filter() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await admin_repo.budget_violations(600, 50, orgs=["clickhouse"], ch=ch)
    sql, params = ch.query_all_calls[0]
    # Violations are `budget_violation` events on loom.events
    assert "kind = 'budget_violation'" in sql and "FROM loom.events" in sql
    assert params["orgs"] == ["clickhouse"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_tail_reads_back_the_pack_size_and_drops_a_cut_pair() -> None:
    """Fails when the tail's statement answers a pack row's size as text, keeps the pair
    the map's bound cut, answers a number for a row that recorded none, or serves either
    figure of a row marked private."""
    packed = "other_namespaces=400,memories=310,decisions=2…"

    def event(table: str, operation: str, args: str, marked: int = 0) -> str:
        return (
            f"INSERT INTO loom.{table} (ts, org, namespace, agent, operation, request_id,"
            " latency_ms, success, kind, args, mirror_marked) VALUES (now64(3), 'o', 'team',"
            f" 'bot', '{operation}', 'r', 1, true, 'request', {args}, {marked})"
        )

    size = f"map('out_pack_tokens', '910', 'out_pack_sections', '{packed}')"
    ch = LocalCH(
        ddl("agent_events"),
        ddl("agent_events_private"),
        event("agent_events", "context.pack", size),
        event("agent_events", "memory.set", "map('memory_key', 'k')"),
        # A pack row of a build that records no size, and one whose size is no count.
        event("agent_events", "context.pack.old", "map('out_token_budget', '1200')"),
        event("agent_events", "context.pack.odd", "map('out_pack_tokens', '+5')"),
        event("agent_events_private", "context.pack.marked", size, marked=1),
    )
    rows = await admin_repo.events_tail(3600, 10, ch=ch)  # type: ignore[arg-type]
    by_op = {r["operation"]: r for r in rows}
    assert len(by_op) == 5
    pack = by_op.pop("context.pack")
    assert int(pack["pack_tokens"]) == 910
    assert {k: int(v) for k, v in pack["pack_sections"].items()} == {
        "other_namespaces": 400,
        "memories": 310,
    }
    for operation, row in by_op.items():
        assert row["pack_tokens"] is None and row["pack_sections"] == {}, operation
