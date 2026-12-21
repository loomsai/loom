"""The MCP URL's `?reply_chars=` caps the connection's replies: a value that is not a whole
number from 1 to 1,000,000 refuses the connection's tool calls and nothing else, and a
valid one is bound for the call it carries."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.settings import settings
from server.transport import mcp as mcp_mod
from server.transport.mcp_config import INVALID_PARAMS
from server.transport.reply_budget import connection_chars


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "mcp_auth_mode", "open")
    monkeypatch.setattr(settings, "oauth_enabled", False)
    app = FastAPI()
    mcp_mod.attach(app)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> list[int | None]:
    """The connection value each dispatched call saw."""
    seen: list[int | None] = []

    async def dispatch(req: dict[str, Any], *_: Any, **__: Any) -> dict[str, Any]:
        seen.append(connection_chars())
        return {"jsonrpc": "2.0", "id": req.get("id"), "result": {}}

    monkeypatch.setattr(mcp_mod, "_dispatch_request", dispatch)
    return seen


def _call(name: str = "loom_memory_get") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": name, "arguments": {"memory_key": "k"}},
    }


@pytest.mark.parametrize("raw", ["0", "abc", "1000001", "-5", "2.5"])
def test_a_malformed_value_refuses_a_tool_call(
    client: TestClient, bound: list[int | None], raw: str
) -> None:
    answer = client.post(f"/mcp?reply_chars={raw}", json=_call()).json()
    assert answer["error"]["code"] == INVALID_PARAMS
    assert "from 1 to 1,000,000" in answer["error"]["message"]
    assert answer["id"] == 7
    assert bound == [], "the call is refused before it is dispatched"


def test_a_malformed_value_leaves_the_listing_alone(client: TestClient) -> None:
    answer = client.post(
        "/mcp?reply_chars=abc", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    ).json()
    assert "error" not in answer
    assert answer["result"]["tools"]


def test_a_valid_value_is_bound_for_its_call(client: TestClient, bound: list[int | None]) -> None:
    assert "error" not in client.post("/mcp?reply_chars=20000", json=_call()).json()
    assert "error" not in client.post("/mcp", json=_call()).json()
    assert bound == [20_000, None]
