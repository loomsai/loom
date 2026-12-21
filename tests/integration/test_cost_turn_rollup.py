"""cost.summary grouped by `prompt_id`, `run_id` or `session_id` against a running server.

A turn is the calls a caller declared with one prompt id (the `X-Loom-Prompt-Id` header, or
MCP's `_meta.loom.prompt_id`). Its row counts the calls, the reads that found nothing, and
the time from the first call's start to the end of the first read that returned items, as
the ledger rows of those calls record them. Rows written without the turn columns form the
undeclared group ''. A turn that spans namespaces sums over the caller's alone, and marked
rows count for a platform admin only (these two run the handler in this process, under a
bound token, over the server's ClickHouse).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

from bench.agent_arms import McpDispatcher, McpSession
from server.auth import context
from server.auth.jwt import AuthInfo
from server.core.ch import CHClient
from server.core.ch_writes import async_insert_settings
from server.insights.api.models_cost import CostSummaryInput
from server.insights.app import cost as handlers
from server.insights.store.cost import READ_OPS
from server.observability.events import AgentEvent
from server.operations.base import Role
from tests.fixtures.ledger_rows import insert_sql, n1_event_row
from tests.integration._cost_calls import Writer, handler_store, window, writer
from tests.integration._event_fixtures import insert_event_rows
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ORG = unique_org("cost-turns")
OTHER_ORG = unique_org("cost-turns-other")


@pytest_asyncio.fixture
async def caller(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Writer]:
    async with writer(control_plane_url, mint_test_token, ORG) as w:
        yield w


@pytest_asyncio.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    async with handler_store(monkeypatch) as ch:
        yield ch


def _ledger(ch_client: Any, prompt_id: str) -> list[dict[str, Any]]:
    return list(
        ch_client.query(
            "SELECT toUnixTimestamp64Milli(ts) AS end_ms, latency_ms, operation, success, "
            "args['out_hits'] AS hits, args['out_found'] AS found "
            "FROM loom.agent_events WHERE org = {org:String} AND prompt_id = {p:String}",
            parameters={"org": ORG, "p": prompt_id},
        ).named_results()
    )


async def _landed(ch_client: Any, prompt_id: str, n: int) -> list[dict[str, Any]]:
    async def rows() -> list[dict[str, Any]] | None:
        got = _ledger(ch_client, prompt_id)
        return got if len(got) >= n else None

    return await eventually(rows, max_wait=10.0, description=f"{n} ledger rows of {prompt_id}")


async def _seeded(call: Writer, query: str) -> None:
    """Two memories, written and searchable."""
    for i, value in enumerate(("the export job runs nightly", "exports land in the bucket")):
        await call("memory.set", {"memory_key": f"facts/export-{i}", "value": value})

    async def found() -> bool:
        return bool((await call("memory.search", {"query": query}))["results"])

    await eventually(found, description="the seeded memories are searchable")


@pytest.mark.asyncio
async def test_a_four_call_turn_with_one_empty_call(caller: Writer, ch_client: Any) -> None:
    query = "export job nightly"
    await _seeded(caller, query)
    turn = f"t-{uuid.uuid4().hex}"
    for _ in range(3):
        await caller("memory.search", {"query": query}, prompt_id=turn)
    await caller("memory.get", {"memory_key": "facts/absent"}, prompt_id=turn)
    ledger = await _landed(ch_client, turn, 4)

    rows = {r["prompt_id"]: r for r in (await caller.by("prompt_id"))["rows"]}
    row = rows[turn]
    assert (row["calls"], row["calls_empty"]) == (4, 1)
    start = min(r["end_ms"] - r["latency_ms"] for r in ledger)
    finds = [
        r["end_ms"]
        for r in ledger
        if r["success"]
        and r["operation"] in READ_OPS
        and (r["found"] == "true" or int(r["hits"] or 0) > 0)
    ]
    assert row["first_evidence_ms"] == min(finds) - start
    assert {(o["op"], o["n"]) for o in row["top_ops"]} == {("memory.search", 3), ("memory.get", 1)}
    assert row["started_at"].startswith(
        datetime.fromtimestamp(start / 1000, UTC).date().isoformat()
    )


@pytest.mark.asyncio
async def test_three_prompts_read_as_three_turns_over_http_and_mcp(
    caller: Writer, ch_client: Any, control_plane_url: str
) -> None:
    await caller("memory.set", {"memory_key": "facts/export", "value": "the export job runs"})
    turns = [f"p{i}-{uuid.uuid4().hex[:12]}" for i in range(3)]
    for turn in turns:
        for _ in range(2):
            await caller("memory.get", {"memory_key": "facts/export"}, prompt_id=turn)
    session = McpSession(caller.http, control_plane_url, caller.token, name="turns")
    await session.open()
    try:
        dispatcher = McpDispatcher(
            session, namespace=caller.namespace, meta={"prompt_id": turns[2]}
        )
        out = await dispatcher.call("loom_search", {"query": "export"}, call_id="toolu_turns")
        assert not out.is_error, out.text
    finally:
        await session.close()
    await _landed(ch_client, turns[2], 3)
    for turn in turns[:2]:
        await _landed(ch_client, turn, 2)

    answer = await caller.by("prompt_id")
    rows = {r["prompt_id"]: r for r in answer["rows"] if r["prompt_id"] in turns}
    assert {t: rows[t]["calls"] for t in turns} == dict(zip(turns, (2, 2, 3), strict=True))
    assert all(r["response_tokens_basis"] == "estimated_bytes_by_class" for r in rows.values())
    assert all(r["response_tokens"] > 0 for r in rows.values())
    assert {"prompt_id", "run_id", "session_id"} <= set(answer["group_by_values"])


@pytest.mark.asyncio
async def test_rows_an_older_build_wrote_read_as_the_undeclared_group(
    caller: Writer, ch_client: Any
) -> None:
    now = datetime.now(UTC)
    rows = [
        n1_event_row(ts=now - timedelta(seconds=i), org=ORG, namespace=caller.namespace)
        for i in range(2)
    ]
    ch_client.command(insert_sql("loom.agent_events", rows))
    answer = await caller.by("prompt_id")
    assert [(r["prompt_id"], r["ops"], r["first_evidence_ms"]) for r in answer["rows"]] == [
        ("", 2, None)
    ]


def _event(namespace: str, prompt_id: str, **fields: Any) -> dict[str, Any]:
    return AgentEvent(
        ts=datetime.now(UTC),
        org=fields.pop("org", ORG),
        namespace=namespace,
        agent="turns",
        user_id="-",
        session_id="-",
        operation="memory.search",
        request_id=uuid.uuid4().hex,
        latency_ms=10,
        success=True,
        kind="request",
        prompt_id=prompt_id,
        **fields,
    ).to_row()


async def _turns(**kw: Any) -> dict[str, Any]:
    start, end = window()
    out = await handlers.handle_cost_summary(
        CostSummaryInput(org=ORG, from_date=start, to_date=end, group_by=["prompt_id"], **kw)
    )
    return {r.prompt_id: r for r in out.rows}


@pytest.mark.asyncio
async def test_cost_summary_turn_out_of_reach_rows_are_left_out(
    store: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = f"t-{uuid.uuid4().hex}"
    a, b = f"reach-a-{uuid.uuid4().hex[:6]}", f"reach-b-{uuid.uuid4().hex[:6]}"
    await insert_event_rows(
        store,
        "loom.agent_events",
        [
            *(_event(a, turn) for _ in range(2)),
            *(_event(b, turn, upstream_cost_usd=5) for _ in range(3)),
            _event(a, turn, org=OTHER_ORG, upstream_cost_usd=7),
        ],
        async_insert_settings(),
    )
    viewer = AuthInfo(
        subject="viewer",
        org=ORG,
        namespaces=(a,),
        roles=(Role.VIEWER,),
        is_service_account=False,
        ns_roles=((a, "viewer"),),
    )
    monkeypatch.setattr(context, "current_auth", lambda: viewer)

    async def counted() -> Any:
        return (await _turns()).get(turn)

    row = await eventually(counted, description="the turn's rows in reach")
    assert (row.calls, row.ops, row.cost_usd) == (2, 2, 0.0)


@pytest.mark.asyncio
async def test_marked_rows_count_in_a_turn_for_a_platform_admin_only(
    store: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = f"t-{uuid.uuid4().hex}"
    ns = f"marked-{uuid.uuid4().hex[:6]}"
    await insert_event_rows(
        store,
        "loom.agent_events",
        [_event(ns, turn), {**_event(ns, turn, upstream_cost_usd=2), "mirror_marked": 1}],
        async_insert_settings(),
        required_columns={"mirror_marked"},
    )

    def bound(*roles: Role) -> None:
        auth = AuthInfo(
            subject="reader", org=ORG, namespaces=(ns,), roles=roles, is_service_account=False
        )
        monkeypatch.setattr(context, "current_auth", lambda: auth)

    async def landed() -> Any:
        row = (await _turns(namespace=ns)).get(turn)
        return row if row and row.ops == 2 else None

    bound(Role.PLATFORM_ADMIN)
    admin = await eventually(landed, description="both rows for a platform admin")
    assert admin.cost_usd == 2.0
    bound(Role.VIEWER)
    viewer = (await _turns(namespace=ns))[turn]
    assert (viewer.ops, viewer.cost_usd) == (1, 0.0)
