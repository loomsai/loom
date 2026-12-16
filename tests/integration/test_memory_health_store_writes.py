"""memory.health's `store_writes` over a running server: the totals of the coding
sessions' store-write counts read one namespace's runs by the table's primary key, and
stay in that namespace.

Skips without LOOM_BASE_URL and without an explicit ClickHouse target
(tests/integration/conftest.py). No provider is called."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import httpx
import pytest

from server.memory.store.store_writes import STORE_WRITE_TOTALS_SQL
from tests.integration._resources import unique_org


async def _close(http: httpx.AsyncClient, org: str, ns: str, metadata: dict[str, Any]) -> None:
    """One coding session's run, begun and closed with `metadata`."""
    run_id = f"cc-{uuid.uuid4().hex}"
    for op, body in (
        ("run.begin", {"agent": "claude-code", "goal": "fix CI", "run_id": run_id}),
        ("run.complete", {"run_id": run_id, "status": "completed", "metadata": metadata}),
    ):
        r = await http.post(f"/v1/{op}", json={"org": org, "namespace": ns, **body})
        assert r.status_code == 200, r.text


def test_totals_use_the_primary_key(ch_client: Any) -> None:
    """The plan reads the runs by the primary key's (org, namespace) prefix."""
    params = {"org": "o", "ns": "coding", "since": datetime(2026, 1, 1)}
    plan = [
        str(row[0])
        for row in ch_client.query(
            f"EXPLAIN indexes = 1 {STORE_WRITE_TOTALS_SQL}", parameters=params
        ).result_rows
    ]
    at = next(i for i, line in enumerate(plan) if line.strip() == "PrimaryKey")
    k = at + next(i for i, line in enumerate(plan[at:]) if "Keys:" in line)
    keys = plan[k + 1 :]
    assert [line.strip() for line in keys[:2]] == ["org", "namespace"], "\n".join(plan)


@pytest.mark.asyncio
async def test_totals_stay_in_namespace(control_plane_url: str) -> None:
    """Two counted sessions of one namespace, one with no counts, and a counted session of
    another: the report sums the two, and its share is over the session that measured
    both of its Loom and native saves."""
    org = unique_org("store-totals")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as http:
        both = {"client": "claude-code", "loom": 3, "native": 1, "harness": 0}
        loom_only = {"client": "codex", "loom": 2, "native": None, "harness": None}
        await _close(http, org, "coding", {"store_writes": both})
        await _close(http, org, "coding", {"store_writes": loom_only})
        await _close(http, org, "coding", {"note": "no counts"})
        other = {"client": "claude-code", "loom": 50, "native": 50, "harness": 50}
        await _close(http, org, "elsewhere", {"store_writes": other})
        r = await http.post("/v1/memory.health", json={"org": org, "namespace": "coding"})
        assert r.status_code == 200, r.text
        assert r.json()["store_writes"] == {
            "sessions": 2,
            "loom": 5,
            "native": 1,
            "harness": 0,
            "native_share": 0.25,
        }
