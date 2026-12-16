"""A memory's speaker and stage, end to end: every read carries `said_by` and `stage`, the
session-start primer and the stack leave an undecided memory out, search prints it with its
label, `memory.list undecided_only` lists it, and a person's pin or edit decides it.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL); the fake embedder and LLM do.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from server.memory.domain import memory_stage

ORG = "test-org"
CAPTURED = ["source:claude-code", "source_role:assistant"]
IDEA = "Run the unit suite with pytest before each commit"
HEDGED = IDEA + " — floated by the assistant; the user said maybe later"


async def _agent(control_plane_url: str, mint_test_token: Any) -> Any:
    from loom import Agent

    ns = f"stage-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    return Agent(org=ORG, namespace=ns, agent="a", base_url=control_plane_url, api_key=token)


async def _call(a: Any, op: str, **body: Any) -> dict[str, Any]:
    out: dict[str, Any] = await a.transport.post(
        f"/v1/{op}", {"org": ORG, "namespace": a.namespace, "agent": "a", **body}
    )
    return out


async def _plant(a: Any, key: str, value: str, tags: list[str], **kw: Any) -> None:
    await _call(
        a, "memory.set", memory_key=key, value=value, memory_type="preference", tags=tags, **kw
    )


async def _search_hit(a: Any, key: str) -> dict[str, Any]:
    """The key's hit, once its embedding is written."""
    for _ in range(40):
        out = await _call(a, "memory.search", query=IDEA, top_k=5, include_tags=True)
        hits = [h for h in out["results"] if h["memory_key"] == key]
        if hits:
            return hits[0]
        await asyncio.sleep(0.25)
    raise AssertionError(f"{key} never reached the search")


def _startup(out: dict[str, Any]) -> str:
    return str(out["sections"].get("memories", ""))


@pytest.mark.asyncio
async def test_every_read_carries_said_by_and_stage(control_plane_url, mint_test_token) -> None:
    async with await _agent(control_plane_url, mint_test_token) as a:
        await _plant(a, "test_run", HEDGED, CAPTURED)
        await _plant(a, "direct", "The server listens on 7777", [])

        got = await _call(a, "memory.get", memory_key="test_run")
        assert (got["said_by"], got["stage"]) == ("assistant", "undecided")
        assert got["kept_tags"] == memory_stage.adopted_tags(got["tags"])
        assert got["value"] == HEDGED  # the stored text: `stage` says how to read it
        direct = await _call(a, "memory.get", memory_key="direct")
        assert (direct.get("said_by", ""), direct.get("stage", "")) == ("", "")

        bulk = (await _call(a, "memory.bulk_get", memory_keys=["test_run"]))["results"]
        assert (bulk["test_run"]["said_by"], bulk["test_run"]["stage"]) == (
            "assistant",
            "undecided",
        )

        listed = await _call(a, "memory.list", limit=10)
        entries = {e["memory_key"]: e for e in listed["entries"]}
        assert (entries["test_run"]["said_by"], entries["test_run"]["stage"]) == (
            "assistant",
            "undecided",
        )
        projected = await _call(a, "memory.list", limit=10, fields=["value"])
        assert {e["memory_key"]: e["stage"] for e in projected["entries"]}["test_run"] == (
            "undecided"
        )

        hit = await _search_hit(a, "test_run")
        assert (hit["said_by"], hit["stage"]) == ("assistant", "undecided")
        assert "stage_undecided" in hit["use_guidance"]["reasons"]

        startup = await _call(a, "context.pack", mode="startup", only_sections=["memories"])
        assert IDEA not in _startup(startup)
        task = await _call(a, "context.pack", mode="task", query=IDEA, only_sections=["memories"])
        memories = _startup(task)
        # a search line prints the stored JSON text after its label
        assert f'(undecided, said=assistant) "{IDEA} \\u2014 floated by' in memories
        assert memories.count("lines marked undecided are not rules") == 1

        stack = await _call(a, "memory.stack")
        assert all(e["memory_key"] != "test_run" for e in stack["entries"])

        # A pin is a person standing behind it: decided, listed at session start and in the
        # stack, the option printed alone.
        await _call(a, "memory.pin", memory_key="test_run", value=HEDGED, tags=got["tags"],
                    memory_type="preference")  # fmt: skip
        pinned = await _call(a, "memory.get", memory_key="test_run")
        assert pinned["stage"] == "decided" and pinned["kept_tags"] == got["kept_tags"]
        startup = _startup(
            await _call(a, "context.pack", mode="startup", only_sections=["memories"])
        )
        assert IDEA in startup and "floated by" not in startup
        stack = await _call(a, "memory.stack")
        assert any(e["memory_key"] == "test_run" for e in stack["entries"])


@pytest.mark.asyncio
async def test_list_undecided_only(control_plane_url, mint_test_token) -> None:
    async with await _agent(control_plane_url, mint_test_token) as a:
        await _plant(a, "test_run", HEDGED, CAPTURED)
        await _plant(a, "pinned_idea", HEDGED, [*CAPTURED, "decision:proposed"], pinned=True)
        await _plant(a, "direct", "The server listens on 7777", [])
        for extra in ({}, {"sort_by": "score"}):
            out = await _call(a, "memory.list", limit=10, undecided_only=True, **extra)
            assert [e["memory_key"] for e in out["entries"]] == ["test_run"], extra
            if not extra:
                assert out["total"] == 1


@pytest.mark.asyncio
async def test_a_write_with_kept_tags_reads_decided(control_plane_url, mint_test_token) -> None:
    async with await _agent(control_plane_url, mint_test_token) as a:
        await _plant(a, "test_run", HEDGED, CAPTURED)
        got = await _call(a, "memory.get", memory_key="test_run")
        await _plant(a, "test_run", IDEA, got["kept_tags"])
        edited = await _call(a, "memory.get", memory_key="test_run")
        assert (edited["said_by"], edited["stage"], edited["kept_tags"]) == ("mixed", "decided", [])
        startup = _startup(
            await _call(a, "context.pack", mode="startup", only_sections=["memories"])
        )
        assert IDEA in startup and "floated by" not in startup


@pytest.mark.asyncio
async def test_pin_with_kept_tags_reads_decided_after_unpin(
    control_plane_url, mint_test_token
) -> None:
    async with await _agent(control_plane_url, mint_test_token) as a:
        await _plant(a, "test_run", HEDGED, CAPTURED)
        got = await _call(a, "memory.get", memory_key="test_run")
        await _call(a, "memory.pin", memory_key="test_run", value=HEDGED, tags=got["kept_tags"],
                    memory_type="preference")  # fmt: skip
        await _call(a, "memory.unpin", memory_key="test_run")
        after = await _call(a, "memory.get", memory_key="test_run")
        assert (after["pinned"], after["stage"]) == (False, "decided")


@pytest.mark.asyncio
async def test_revised_tags_read_decided(control_plane_url, mint_test_token) -> None:
    """The adoption's write: a revision of the idea's row with `adopted_tags` as its tags
    is a second version of the same row, which reads decided."""
    async with await _agent(control_plane_url, mint_test_token) as a:
        tags = [*CAPTURED, "decision:proposed"]
        await _plant(a, "test_run", HEDGED, tags)
        idea = await _call(a, "memory.get", memory_key="test_run")
        assert idea["stage"] == "undecided"
        await _call(
            a,
            "memory.update_by_id",
            memory_id=idea["memory_id"],
            value=IDEA,
            tags=memory_stage.adopted_tags(tags, ["user"]),
        )
        history = await _call(a, "memory.history", memory_key="test_run")
        got = await _call(a, "memory.get", memory_key="test_run")
        assert len(history["rows"]) == 2 and got["memory_id"] == idea["memory_id"]
        assert (got["value"], got["said_by"], got["stage"]) == (IDEA, "mixed", "decided")
