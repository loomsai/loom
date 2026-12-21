"""`memory.get` that names no agent serves the key's live row, not another agent's
retired one.

Two agents hold one key. A resolve retires the second agent's row behind a third
memory, which gives the retired row the newest version of the key. A get under no
agent misses its exact identity and reads the key under any agent: it answers the
first agent's live row, field for field as that agent's own read answers it, and so
does a read of the key as it stood at a time field, and a delete under no agent
tombstones that row, the one the get served.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("getserved")


async def _post(client, op: str, body: dict) -> dict:
    return await client.transport.post(f"/v1/{op}", body)


@pytest.mark.asyncio
async def test_a_get_under_no_agent_serves_the_live_row_over_a_newer_retired_one(
    control_plane_url, mint_test_token
) -> None:
    from loom import Agent

    ns = f"getserved-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    scope = {"org": ORG, "namespace": ns}
    async with Agent(
        org=ORG, namespace=ns, agent="agent-1", base_url=control_plane_url, api_key=tok
    ) as a:
        # A threshold the fake embedder's distance for these texts passes (see
        # test_memory_conflicts.py).
        await a.namespaces.register(owner_email="itest@loom", conflict_threshold=0.60)
        await _post(
            a,
            "memory.set",
            {
                **scope,
                "agent": "agent-1",
                "memory_key": "style",
                "value": "The primary region is us-east-1",
                "memory_type": "semantic",
            },
        )
        await _post(
            a,
            "memory.set",
            {
                **scope,
                "agent": "agent-2",
                "memory_key": "style",
                "value": "Always use 2-space indentation",
                "memory_type": "semantic",
            },
        )

        async def searchable():
            hits = await a.memory.search("2-space indentation", memory_type="semantic", top_k=5)
            return hits if any(h.agent == "agent-2" for h in hits) else None

        await eventually(searchable, description="agent-2's row to be searchable")
        winner = await _post(
            a,
            "memory.set",
            {
                **scope,
                "agent": "agent-1",
                "memory_key": "style_v2",
                "value": "Always use 2-space indentation throughout the project",
                "memory_type": "semantic",
            },
        )
        assert winner["conflict_verdict"] == "conflict", winner
        resolved = await _post(
            a,
            "conflicts.resolve",
            {**scope, "memory_id": winner["memory_id"], "decision": "revise"},
        )
        assert resolved["resolved"] is True, resolved

        retired = await _post(a, "memory.get", {**scope, "agent": "agent-2", "memory_key": "style"})
        live = await _post(a, "memory.get", {**scope, "agent": "agent-1", "memory_key": "style"})
        served = await _post(a, "memory.get", {**scope, "memory_key": "style"})
        bulk = await _post(a, "memory.bulk_get", {**scope, "agent": "*", "memory_keys": ["style"]})

        # The retired row is the key's newest version: a read by version alone serves it.
        assert (retired["status"], retired["superseded_by"]) == ("superseded", winner["memory_id"])
        assert int(retired["version"]) > int(live["version"])
        assert (live["agent"], live["status"]) == ("agent-1", "active")
        assert served == live
        # memory.bulk_get under any agent answers the key as memory.get does, but for the
        # conflict verdict it leaves to memory.get.
        in_bulk = bulk["results"]["style"]
        assert in_bulk.pop("conflict_verdict") == ""
        assert in_bulk == {f: v for f, v in live.items() if f in in_bulk}
        assert set(live) - set(in_bulk) <= {"conflict_verdict", "code"}

        # Read at a time field, the key's history answers the same row: at the record
        # time and at the world time, by memory.get and by memory.bulk_get.
        now = datetime.now(UTC).isoformat()
        for field in ("known_as_of", "as_of"):
            at = await _post(a, "memory.get", {**scope, "memory_key": "style", field: now})
            assert (at["agent"], at["value"]) == ("agent-1", live["value"]), (field, at)
            bulk_at = await _post(
                a, "memory.bulk_get", {**scope, "agent": "*", "memory_keys": ["style"], field: now}
            )
            row = bulk_at["results"]["style"]
            assert (row["agent"], row["value"]) == ("agent-1", live["value"]), (field, row)

        # A delete under no agent ('-') removes the row the get served, and leaves the
        # retired row as it was: the key's one row left, which a get then falls back to.
        deleted = await _post(a, "memory.delete", {**scope, "agent": "-", "memory_key": "style"})
        assert deleted["tombstoned"] is True, deleted
        gone = await _post(a, "memory.get_by_id", {"org": ORG, "memory_id": live["memory_id"]})
        left = await _post(a, "memory.get", {**scope, "memory_key": "style"})
        # Read at the record time, the deleted row does not hide the retired one either.
        after = datetime.now(UTC).isoformat()
        left_at = await _post(
            a, "memory.get", {**scope, "memory_key": "style", "known_as_of": after}
        )
    assert gone["found"] is False, gone
    assert left == retired
    assert (left_at["agent"], left_at["value"]) == ("agent-2", retired["value"]), left_at


@pytest.mark.asyncio
async def test_an_expired_row_does_not_hide_another_agents_live_one_at_a_time_field(
    control_plane_url, mint_test_token
) -> None:
    """agent-2's row of `zone` is newer than agent-1's and past its expiry. Fails when a
    read of the key at the record time answers agent-2's expired row, which a read with no
    time field does not serve, instead of agent-1's live one."""
    from loom import Agent

    ns = f"getserved-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    scope = {"org": ORG, "namespace": ns, "memory_key": "zone"}
    async with Agent(
        org=ORG, namespace=ns, agent="agent-1", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.namespaces.register(owner_email="itest@loom")
        live = await _post(
            a, "memory.set", {**scope, "agent": "agent-1", "value": "The primary zone is west"}
        )
        expiring = await _post(
            a,
            "memory.set",
            {**scope, "agent": "agent-2", "value": "The primary zone is east", "ttl_seconds": 1},
        )
        assert int(expiring["version"]) > int(live["version"])
        await asyncio.sleep(2.5)
        served = await _post(a, "memory.get", scope)
        at = await _post(a, "memory.get", {**scope, "known_as_of": datetime.now(UTC).isoformat()})
    assert (served["agent"], served["memory_id"]) == ("agent-1", live["memory_id"]), served
    assert (at["agent"], at["value"]) == ("agent-1", "The primary zone is west"), at
