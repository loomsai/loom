"""`knowledge.catalog` in integration tests: the real operations over HTTP and MCP in this
process, whether a namespace's document sets are still being counted, and the wait for
them.

A namespace's first catalogue read starts the count of its document sets in the
background and answers at once with the `catalog` leg `partial` (`sets_pending`); a read
after the count ends lists the sets. A test that compares two answers of one namespace
waits for the count first, so both read the same sets.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio

from tests.integration import _in_process

SETS_WAIT_S = 60.0  # the count of a test's few documents ends long before


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real operations, gates, handlers and request tail, over HTTP and MCP, on a
    server that requires a token, in this process, beside this process's ClickHouse
    client; every replica runs this build's migrations."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import httpx
    from fastapi import FastAPI

    from server.auth import machines, revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    async with _in_process.stores():
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        mcp_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


async def post(client: Any, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        "/v1/knowledge.catalog",
        json=body,
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )


async def mcp(client: Any, bearer: str, tool: str, arguments: dict[str, Any], query: str) -> Any:
    """The structured answer of one MCP `tools/call`, answered without an error."""
    r = await client.post(
        f"/mcp{query}",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json"},
        timeout=60.0,
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:500]
    result = r.json()["result"]
    assert result["isError"] is False, str(result)[:500]
    return dict(result["structuredContent"])


def sets_pending(answer: dict[str, Any]) -> bool:
    legs = (answer.get("coverage") or {}).get("legs") or []
    return any(leg.get("reason") == "sets_pending" for leg in legs)


async def counted(read: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    """The first answer of `read` (an HTTP response) whose sets were counted. A blocking
    client's call is read through `asyncio.to_thread`, so the wait never blocks the
    loop."""
    stop = time.monotonic() + SETS_WAIT_S
    while True:
        r = await read()
        assert r.status_code == 200, r.text[:500]
        if not sets_pending(r.json()):
            return dict(r.json())
        assert time.monotonic() < stop, "the namespace's sets were never counted"
        await asyncio.sleep(0.2)
