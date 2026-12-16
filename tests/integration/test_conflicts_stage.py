"""An undecided write disputes nothing, and a decision disputes no idea, over the wire.

A coding capture's assistant-only preference reads undecided (`memory_stage`). Written
close to a decided rule it is no `conflict`: both rows stay `active`. A decided rule
written close to an idea, by the idea's writer or by another writer of the namespace,
flags neither row either. An event distilled from a run disputes nothing: two that read
alike both stay `active`. Each close write first waits until the earlier row's embedding
is searchable, since the conflict check reads `memory_embeddings`.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("conflict-stage")
CODING = "source:claude-code"
IDEA_TAGS = [CODING, "source_role:assistant"]
RULE_TAGS = [CODING, "source_role:user"]
STEP_TAGS = ["event", "from_observation"]
STEP_TRACE = "observe.extract:event:obs:s:1>obs:s:2"


async def _searchable(agent: Any, query: str, key: str, memory_type: str = "preference") -> None:
    async def probe() -> Any:
        hits = await agent.memory.search(query, memory_type=memory_type, top_k=5)
        return hits if any(h.memory_key == key for h in hits) else None

    await eventually(probe, description=f"embedding for {key!r} to be visible")


async def _status(agent: Any, key: str) -> str:
    return str((await agent.memory.get(key))["status"])


async def _register(agent: Any) -> None:
    # The fake embedder puts the two texts at about 0.73 cosine: a threshold of 0.60
    # makes them a close pair, below the duplicate gate.
    await agent.namespaces.register(owner_email="itest@loom", conflict_threshold=0.60)


@pytest.mark.asyncio
async def test_undecided_leaves_rule_active(control_plane_url: str, mint_test_token: Any) -> None:
    from loom import Agent

    ns = f"stage-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await _register(a)
        await a.memory.set(
            "style", "Always use 2-space indentation", memory_type="preference", tags=RULE_TAGS
        )
        await _searchable(a, "2-space indentation", "style")
        idea = await a.memory.set(
            "style_idea",
            "Always use 2-space indentation throughout the project",
            memory_type="preference",
            tags=IDEA_TAGS,
        )
        assert idea["conflict_verdict"] == "clear" and idea["peers"] == []
        assert await _status(a, "style") == "active"
        assert await _status(a, "style_idea") == "active"
        assert (await a.conflicts.list())["rows"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["same", "teammate"])
async def test_decided_write_leaves_idea_live(
    control_plane_url: str, mint_test_token: Any, writer: str
) -> None:
    from loom import Agent

    ns = f"stage-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    other = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="teammate")
    async with (
        Agent(org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok) as a,
        Agent(
            org=ORG,
            namespace=ns,
            agent="t" if writer == "same" else "t2",
            base_url=control_plane_url,
            api_key=tok if writer == "same" else other,
        ) as b,
    ):
        await _register(a)
        await a.memory.set(
            "style_idea",
            "Always use 2-space indentation",
            memory_type="preference",
            tags=IDEA_TAGS,
        )
        await _searchable(a, "2-space indentation", "style_idea")
        rule = await b.memory.set(
            "style",
            "Always use 2-space indentation throughout the project",
            memory_type="preference",
            tags=RULE_TAGS,
        )
        assert rule["conflict_verdict"] == "clear" and rule["peers"] == []
        assert await _status(a, "style_idea") == "active"
        assert await _status(b, "style") == "active"
        assert (await a.conflicts.list())["rows"] == []


@pytest.mark.asyncio
async def test_step_records_dispute_nothing(control_plane_url: str, mint_test_token: Any) -> None:
    from loom import Agent

    ns = f"stage-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        await _register(a)
        await a.memory.set(
            "step_1",
            "Always use 2-space indentation",
            memory_type="semantic",
            tags=STEP_TAGS,
            source_trace=STEP_TRACE,
        )
        await _searchable(a, "2-space indentation", "step_1", memory_type="semantic")
        step = await a.memory.set(
            "step_2",
            "Always use 2-space indentation throughout the project",
            memory_type="semantic",
            tags=STEP_TAGS,
            source_trace=STEP_TRACE,
        )
        assert step["conflict_verdict"] == "clear" and step["peers"] == []
        assert await _status(a, "step_1") == "active"
        assert await _status(a, "step_2") == "active"
        assert (await a.conflicts.list())["rows"] == []
