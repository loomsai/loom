"""memory.link over the wire: `refutes` is evidence against to_key, written as one edge in
the direction given, and leaves both rows live with no conflict; `contradicts` between the
same two rows still opens one."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ORG = unique_org("link-relations")
RESULT = "exp:latency-run"
CLAIM = "hyp:ledger-latency"


@pytest.fixture
async def agent_with_pair(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    """An agent in a fresh namespace holding two live rows that no write judged against each
    other, so only the link can relate them."""
    from loom import Agent

    ns = f"link-rel-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(CLAIM, "Ledger reads stay fast when every query uses FINAL.")
        second = await a.memory.set(RESULT, "The overnight load run measured an 80 ms p99.")
        assert second["conflict_verdict"] == "clear"
        yield a


async def _status(agent: Any, key: str) -> str:
    return str((await agent.memory.get(key))["status"])


async def test_a_refutes_link_leaves_both_rows_active_and_lists_no_conflict(
    agent_with_pair: Any,
) -> None:
    a = agent_with_pair
    out = await a.memory.link(RESULT, CLAIM, relation="refutes", explanation="p99 rose to 80 ms")
    assert (out["from_key"], out["to_key"], out["relation"]) == (RESULT, CLAIM, "refutes")
    assert out["conflict_opened"] is False
    assert await _status(a, RESULT) == "active"
    assert await _status(a, CLAIM) == "active"
    assert (await a.conflicts.list())["rows"] == []
    out_links = (await a.memory.provenance(RESULT))["links"]
    in_links = (await a.memory.provenance(CLAIM))["links"]
    assert [(ln["direction"], ln["memory_key"], ln["relation"]) for ln in out_links] == [
        ("out", CLAIM, "refutes")
    ]
    assert [(ln["direction"], ln["memory_key"], ln["relation"]) for ln in in_links] == [
        ("in", RESULT, "refutes")
    ]


async def test_a_contradicts_link_still_opens_a_conflict(agent_with_pair: Any) -> None:
    a = agent_with_pair
    out = await a.memory.link(RESULT, CLAIM, relation="contradicts")
    assert out["relation"] == "contradicts" and out["conflict_opened"] is True

    async def both_listed() -> bool:
        rows = (await a.conflicts.list(limit=50))["rows"]
        return {r["memory_key"] for r in rows} >= {RESULT, CLAIM}

    await eventually(both_listed, max_wait=10.0, description="both rows listed as conflicted")
    assert await _status(a, RESULT) == "conflicted"
    assert await _status(a, CLAIM) == "conflicted"
