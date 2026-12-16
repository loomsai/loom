"""Source status follows memory tombstones without changing graph validity."""

from __future__ import annotations

from typing import Any

import pytest
from loom import Agent

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity


async def _write(agent: Agent, key: str, value: str, *, session: str = "first") -> None:
    out = await agent.memory.set(
        key,
        value,
        entities=["report-builder", "session-cache"],
        relations=[("report-builder", "depends_on", "session-cache")],
        session_id=session,
    )
    assert out["status"] == "active" and out["memory_id"]


async def _fact(agent: Agent, keys: set[str]) -> dict[str, Any]:
    async def read():
        out = await agent.transport.post(
            "/v1/facts.list",
            {
                "org": agent.org,
                "namespace": agent.namespace,
                "include_source_status": True,
                "limit": 100,
            },
        )
        rows = out["rows"]
        if len(rows) == 1 and keys <= {s["memory_key"] for s in rows[0]["sources"]}:
            return rows[0]
        return None

    return await eventually(read, description="triple and its source keys")


@pytest.mark.asyncio
@pytest.mark.parametrize("live_neighbor", ["none", "key", "session", "namespace", "org"])
async def test_deleted_source_status_respects_live_rows_and_scope(
    control_plane_url: str, mint_test_token, live_neighbor: str
) -> None:
    identity = minted_identity(mint_test_token, "facts-source-status")
    other = (
        minted_identity(mint_test_token, "facts-source-other")
        if live_neighbor == "org"
        else identity
    )
    key = "note-2" if live_neighbor == "key" else "note-1"
    keys = {"note-1", key} if live_neighbor == "key" else {"note-1"}
    async with (
        Agent(
            org=identity["org"],
            namespace=identity["namespace"],
            agent="writer",
            base_url=control_plane_url,
            api_key=identity["token"],
        ) as first,
        Agent(
            org=other["org"],
            namespace="other" if live_neighbor == "namespace" else other["namespace"],
            agent="writer",
            base_url=control_plane_url,
            api_key=other["token"],
        ) as neighbor,
    ):
        await _write(first, "note-1", "Report-builder depends on session-cache for reports.")
        if live_neighbor != "none":
            await _write(
                neighbor,
                key,
                "Invoice exports read transient keys from a caching layer to assemble output.",
                session="second" if live_neighbor == "session" else "first",
            )
        before = await _fact(first, keys)
        assert {s["status"] for s in before["sources"]} == {"active"}
        assert before["stale"] is False

        assert await first.memory.delete("note-1", session_id="first")
        after = await _fact(first, keys)
        statuses = {s["memory_key"]: s["status"] for s in after["sources"]}
        if live_neighbor == "key":
            assert statuses == {"note-1": "deleted", "note-2": "active"}
        elif live_neighbor == "session":
            assert statuses == {"note-1": "active"}
        else:
            assert statuses == {"note-1": "deleted"}
        assert after["stale"] is (live_neighbor not in {"key", "session"})
