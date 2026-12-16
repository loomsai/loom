"""A call the Python SDK makes inside a `run_scope` is filed under the run in the op
ledger, also when the op's input has no `run_id` field.

`memory.promote` is such an op: the server drops a body `run_id` its input does not
declare and reads the call's run from `X-Loom-Run-Id` alone, which the SDK sends on
every call inside the scope.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loom import Agent

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org


async def test_a_promote_inside_a_run_scope_is_ledgered_under_the_run(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when the SDK labels only its recall reads: the promote's ledger row then
    names no run, and a report built from the ledger misses the call. The promote made
    after the scope closed is the control: it names no run."""
    org, ns = unique_org("sdk-run-header"), "ns"
    token = mint_test_token(org=org, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=org, namespace=ns, agent="promoter", base_url=control_plane_url, api_key=token
    ) as agent:
        for key in ("deploy_window", "release_owner"):
            await agent.memory.set(key, f"the value stored under {key}")
        async with agent.run_scope(goal="share the deploy window") as run:
            inside = await agent.call_with_meta("memory.promote", memory_key="deploy_window")
        outside = await agent.call_with_meta("memory.promote", memory_key="release_owner")
    assert run.run_id
    assert inside.data["shared_memory_key"] == "deploy_window"
    assert outside.data["shared_memory_key"] == "release_owner"

    async def ledgered() -> dict[str, str]:
        rows = ch_client.query(
            "SELECT request_id, run_id FROM loom.agent_events"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND operation = 'memory.promote'",
            parameters={"org": org, "ns": ns},
        ).result_rows
        found = {str(request_id): str(run_id) for request_id, run_id in rows}
        return found if len(found) == 2 else {}

    assert await eventually(ledgered, description="both promotes in the op ledger") == {
        inside.request_id: run.run_id,
        outside.request_id: "",
    }
