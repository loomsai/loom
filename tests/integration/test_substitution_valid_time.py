"""Under `newest_wins`, a templated substitution retires the row it updates only when that
row is not dated after the new one. A new row with an end and no start is dated a second
before its end, so a value planned to start after that end stays, as a conflict to review,
and one planned before it is retired.
"""

from __future__ import annotations

import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("subst-dates")
PLAN_KEY, PLAN_VALUE = (
    "payments_oncall_lead",
    "The on-call lead for the payments team is Priya Raman",
)
NEW_KEY, NEW_VALUE = "payments_team_oncall", "The on-call lead for the payments team is Tomas Berg"
PLAN_START = datetime(2099, 4, 1)
SEMANTIC = {"memory_type": "semantic"}


@pytest.fixture(autouse=True)
async def _ch_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _agent(control_plane_url: str, mint_test_token: Any, namespace: str) -> Any:
    from loom import Agent

    tok = mint_test_token(org=ORG, namespaces=[namespace], roles=["admin"])
    return Agent(org=ORG, namespace=namespace, agent="t", base_url=control_plane_url, api_key=tok)


async def _stored(namespace: str, *ids: str) -> dict[str, dict[str, Any]]:
    """Each id's head as loom.memory holds it: its status and the rows it names."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT toString(memory_id) AS memory_id, status, superseded_by,"
        " arrayMap(x -> toString(x), conflict_with) AS conflict_with"
        " FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND toString(memory_id) IN {ids:Array(String)}",
        params={"org": ORG, "ns": namespace, "ids": list(ids)},
    )
    return {str(r["memory_id"]): dict(r) for r in rows}


@pytest.mark.parametrize(
    ("end", "verdict", "plan_status"),
    [
        (datetime(2099, 3, 1), "conflict", "conflicted"),
        (datetime(2099, 6, 1), "refines", "superseded"),
    ],
)
async def test_a_write_with_an_end_and_no_start_keeps_a_value_planned_after_that_end(
    control_plane_url: str, mint_test_token: Any, end: datetime, verdict: str, plan_status: str
) -> None:
    """The planned value starts after the new row's end in the first case and before it
    in the second. Fails when an end still to come leaves the new row undated, which
    retires the plan in both."""
    ns = f"subst-dates-{uuid.uuid4().hex[:6]}"
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await a.namespaces.register(
            owner_email="itest@loom", conflict_threshold=0.70, default_conflict_policy="newest_wins"
        )
        plan = await a.memory.set(PLAN_KEY, PLAN_VALUE, valid_at=PLAN_START, **SEMANTIC)
        plan_id = str(plan["memory_id"])

        async def indexed() -> bool:
            hits = await a.memory.search(PLAN_VALUE, memory_type="semantic", top_k=5)
            return any(h.memory_key == PLAN_KEY for h in hits)

        await eventually(indexed, description="the plan's embedding is readable")
        out = await a.memory.set(NEW_KEY, NEW_VALUE, valid_to=end, **SEMANTIC)
        assert out["conflict_verdict"] == verdict
        new_id = str(out["memory_id"])
        rows = await _stored(ns, plan_id, new_id)
        plan, new = rows[plan_id], rows[new_id]
        assert plan["status"] == plan_status
        if verdict == "conflict":
            # Both rows stay, each naming the other for review.
            assert new_id in plan["conflict_with"] and plan_id in new["conflict_with"]
        else:
            assert str(plan["superseded_by"]) == new_id and new["status"] == "active"
