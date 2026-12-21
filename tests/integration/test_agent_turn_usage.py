"""Client-posted turns name their prompt and join Loom's calls of that prompt, against a
running server.

A client posts its model turns with `cost.record_turns`, each naming the prompt it answered;
its Loom calls of that prompt declare the same id (`X-Loom-Prompt-Id`). `cost.agent_summary`
grouped by `prompt_id` counts the client's turns per prompt and `cost.summary` grouped by
`prompt_id` its Loom calls, so one key joins the two. The reach case runs the handler in
this process, under a bound token, over the server's ClickHouse.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import context
from server.auth.jwt import AuthInfo
from server.core.ch import CHClient
from server.insights.api.models_cost import CostAgentSummaryInput
from server.insights.app import cost as handlers
from server.operations.base import Role
from tests.integration._cost_calls import Writer, handler_store, window, writer
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ORG = unique_org("turn-prompts")


def _turn(message_id: str, prompt_id: str, **counters: int) -> dict[str, Any]:
    return {
        "message_id": message_id,
        "model": "claude-opus-5-5",
        "input_tokens": 100,
        "output_tokens": 10,
        "prompt_id": prompt_id,
        **counters,
    }


@pytest_asyncio.fixture
async def client(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Writer]:
    async with writer(control_plane_url, mint_test_token, ORG) as w:
        yield w


@pytest_asyncio.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    async with handler_store(monkeypatch) as ch:
        yield ch


async def _grouped(
    client: Writer, op: str, want: dict[str, int], field: str
) -> dict[str, dict[str, Any]]:
    """`op` by prompt once each prompt in `want` has its `field` count."""

    async def rows() -> dict[str, dict[str, Any]] | None:
        got = {r["prompt_id"]: r for r in (await client.by("prompt_id", op))["rows"]}
        return got if all(got.get(p, {}).get(field) == n for p, n in want.items()) else None

    return await eventually(rows, max_wait=10.0, description=f"{op} by prompt: {want}")


@pytest.mark.asyncio
async def test_a_prompts_turns_and_loom_calls_join_on_its_id(client: Writer) -> None:
    p1, p2 = f"p1-{uuid.uuid4().hex}", f"p2-{uuid.uuid4().hex}"
    out = await client.record(
        f"s-{uuid.uuid4().hex[:8]}",
        _turn("m1", p1, reasoning_tokens=4),
        _turn("m2", p1),
        _turn("m3", p2),
    )
    assert (out["recorded"], out["reasoning_dropped"]) == (3, 0)
    await client("memory.set", {"memory_key": "facts/export", "value": "the export job runs"})
    for _ in range(2):
        await client("memory.get", {"memory_key": "facts/export"}, prompt_id=p1)

    turns = await _grouped(client, "cost.agent_summary", {p1: 2, p2: 1}, "turns")
    assert set(turns) == {p1, p2}
    assert (turns[p1]["reasoning_tokens"], turns[p1]["output_tokens"]) == (4, 20)
    calls = await _grouped(client, "cost.summary", {p1: 2}, "calls")
    assert p2 not in calls


@pytest.mark.asyncio
async def test_a_turn_posted_again_reads_its_newer_prompt(client: Writer, ch_client: Any) -> None:
    session = f"s-{uuid.uuid4().hex[:8]}"
    first, second = f"pa-{uuid.uuid4().hex}", f"pb-{uuid.uuid4().hex}"
    await client.record(session, _turn("m1", first))
    # Flushed apart, the second post gets a later version, which FINAL keeps.
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
    await client.record(session, _turn("m1", second))
    turns = await _grouped(client, "cost.agent_summary", {second: 1}, "turns")
    assert first not in turns


@pytest.mark.asyncio
async def test_reasoning_above_the_output_is_stored_as_zero(client: Writer) -> None:
    prompt = f"p-{uuid.uuid4().hex}"
    out = await client.record(
        f"s-{uuid.uuid4().hex[:8]}",
        _turn("m1", prompt, reasoning_tokens=11),
        _turn("m2", prompt, reasoning_tokens=10),
        _turn("m3", "not an id"),
    )
    assert (out["recorded"], out["reasoning_dropped"]) == (3, 1)
    turns = await _grouped(client, "cost.agent_summary", {prompt: 2, "": 1}, "turns")
    assert (turns[prompt]["reasoning_tokens"], turns[prompt]["output_tokens"]) == (10, 20)


@pytest.mark.asyncio
@pytest.mark.usefixtures("store")
async def test_an_org_wide_summary_counts_only_the_turns_in_reach(
    monkeypatch: pytest.MonkeyPatch,
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
) -> None:
    prompt = f"p-{uuid.uuid4().hex}"
    a, b = f"reach-a-{uuid.uuid4().hex[:6]}", f"reach-b-{uuid.uuid4().hex[:6]}"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as http:
        for ns, n in ((a, 1), (b, 2)):
            token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="turns")
            turns = (_turn(f"m{i}", prompt) for i in range(n))
            await Writer(http, token, ORG, ns).record("s-1", *turns)
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
    stored = ch_client.query(
        "SELECT namespace, count() FROM loom.agent_turn_usage FINAL "
        "WHERE org = {org:String} AND prompt_id = {p:String} GROUP BY namespace",
        parameters={"org": ORG, "p": prompt},
    ).result_rows
    assert dict(stored) == {a: 1, b: 2}
    viewer = AuthInfo(
        subject="viewer",
        org=ORG,
        namespaces=(a,),
        roles=(Role.VIEWER,),
        is_service_account=False,
        ns_roles=((a, "viewer"),),
    )
    monkeypatch.setattr(context, "current_auth", lambda: viewer)
    start, end = window()
    inp = CostAgentSummaryInput(org=ORG, from_date=start, to_date=end, group_by=["prompt_id"])

    rows = {r.prompt_id: r for r in (await handlers.handle_cost_agent_summary(inp)).rows}
    assert rows[prompt].turns == 1
