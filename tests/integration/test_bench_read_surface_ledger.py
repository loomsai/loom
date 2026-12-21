"""A replayed Loom call declares its run's ids, and the run's ledger read finds them.

`bench/read_surface.py run` sends each Loom call through `McpDispatcher` with the trial's
prompt id and the call's tool_use id in `params._meta.loom`. The server's request ledger
keeps both, and `ledger_rows` reads the rows back by the run's prompt-id prefix: the join
every arm B proof rests on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from bench import read_surface as rs
from bench.agent_arms import McpDispatcher, McpSession
from bench.goal_records import LedgerRow
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ORG = unique_org("read-surface")


@pytest.mark.asyncio
async def test_declared_prompt_and_tool_call_ids_reach_the_ledger(
    control_plane_url: str, ch_client, mint_test_token
) -> None:
    ns = f"rs-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"], subject="read-surface")
    run_id = f"rs-{uuid.uuid4().hex[:12]}-20261218000000"
    since = datetime.now(UTC) - timedelta(seconds=rs.LEDGER_LOOKBACK_S)
    async with httpx.AsyncClient(timeout=30.0) as client:
        session = McpSession(client, control_plane_url, token, name="read-surface")
        await session.open()
        try:
            for item, call_id in (("rs-c01", "toolu_a"), ("rs-c02", "toolu_b")):
                meta = {"prompt_id": f"{run_id}:{item}:b:1", "benchmark_run_id": run_id}
                dispatcher = McpDispatcher(session, namespace=ns, meta=meta)
                out = await dispatcher.call("loom_search", {"query": "export"}, call_id=call_id)
                assert not out.is_error, out.text
        finally:
            await session.close()

    def read() -> list[LedgerRow]:
        return rs.ledger_rows(ch_client, org=ORG, since=since, run_id=run_id, cap=10)

    async def both() -> list[LedgerRow] | None:
        rows = read()
        return rows if len(rows) >= 2 else None

    rows = await eventually(both, max_wait=10.0, description="two ledger rows")
    assert sorted((r.prompt_id, r.tool_call_id) for r in rows) == [
        (f"{run_id}:rs-c01:b:1", "toolu_a"),
        (f"{run_id}:rs-c02:b:1", "toolu_b"),
    ]
    assert {(r.operation, r.namespace, r.success) for r in rows} == {("search.query", ns, True)}
    assert all(r.ts.endswith("Z") for r in rows)
    # Another run's prefix reads none of them.
    assert rs.ledger_rows(ch_client, org=ORG, since=since, run_id=run_id[:-1], cap=10) == []
