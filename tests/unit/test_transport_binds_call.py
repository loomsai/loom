"""Both transports bind the call's transport around the handler they run, so a handler
reads `call_transport()` as `http` over HTTP, `mcp` over MCP and '' when called
directly.

A defect these fail on: an entry point that dispatches outside its binding (a handler
then records `worker` for a person's confirm, or `http` for an agent's MCP call), or a
binding that outlives its call."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
import server.transport.mcp_call as mcp_call
from server.auth.jwt import AuthInfo
from server.observability.invocation import call_transport
from server.operations.base import Operation, Role
from server.transport import gates
from tests.unit._mcp_request import handle_request

ROOT = Path(__file__).resolve().parents[2]
TOOL = "loom_test_transport_probe"


def _with_calls(path: Path, function: str, binding: str) -> list[ast.With]:
    """The `with invocation.<binding>(...)` blocks inside `function` of `path`."""
    tree = ast.parse(path.read_text())
    found = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == function
    ]
    assert found, f"{function} is gone from {path.name}"
    return [
        w
        for f in found
        for w in ast.walk(f)
        if isinstance(w, ast.With)
        and any(
            isinstance(i.context_expr, ast.Call)
            and isinstance(i.context_expr.func, ast.Attribute)
            and i.context_expr.func.attr == binding
            for i in w.items
        )
    ]


def _awaits(block: ast.With, callee: str) -> bool:
    return any(
        isinstance(n, ast.Await)
        and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Name)
        and n.value.func.id == callee
        for n in ast.walk(block)
    )


def test_both_entry_points_dispatch_inside_their_binding() -> None:
    http = _with_calls(ROOT / "server/transport/http.py", "observed", "http_call")
    assert any(_awaits(w, "endpoint") for w in http), "observed awaits endpoint outside http_call"
    mcp = _with_calls(ROOT / "server/transport/mcp.py", "_gate_and_observe", "mcp_call")
    assert any(_awaits(w, "dispatch") for w in mcp), "tools/call dispatches outside mcp_call"


class _In(BaseModel):
    text: str = ""


class _Out(BaseModel):
    transport: str = ""


async def _seen(_inp: Any) -> _Out:
    return _Out(transport=call_transport())


def test_a_direct_call_has_no_transport() -> None:
    assert asyncio.run(_seen(_In())).transport == ""


@pytest.fixture
def over_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stub op served as TOOL; the role gate and admission admit every caller."""
    import server.code.app.member_writes as member_writes

    op = Operation(
        name="test.transport_probe",
        input_model=_In,
        output_model=_Out,
        handler=_seen,
        idempotent=False,
        required_role=Role.VIEWER,
    )
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", _none)
    monkeypatch.setattr(member_writes, "authorize_op", _none)
    monkeypatch.setattr("server.transport.gates.admitted", _none)
    monkeypatch.setattr(mcp_call, "_admission_refusal", _none)


def test_a_handler_sees_mcp_over_mcp(over_mcp: None) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": TOOL, "arguments": {"text": "x"}},
    }
    answer = asyncio.run(handle_request(payload))
    assert answer is not None and answer["result"]["isError"] is False, answer
    assert answer["result"]["structuredContent"]["transport"] == "mcp"
    assert call_transport() == ""


@pytest.fixture
def over_http(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, list[str]]:
    """memory.unlock served over HTTP with a handler that answers the transport it sees."""
    from server.operations.registry import ALL_OPERATIONS
    from server.settings import settings
    from server.transport import http as http_mod

    base = next(o for o in ALL_OPERATIONS if o.name == "memory.unlock")
    seen: list[str] = []

    async def _handler(_inp: Any) -> Any:
        seen.append(call_transport())
        return base.output_model.model_construct(unlocked=True)

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _admit(_op: Any, _response: Any, call: Any, _payload: Any) -> gates.Target:
        call.identity.update(org="o", namespace="n")  # as `http._authorize` fills them
        return gates.Target(org="o", namespace="n", named_namespace="n", register_namespace="n")

    principal = AuthInfo(
        subject="ada", org="o", namespaces=("n",), roles=(Role.WRITER,), is_service_account=False
    )
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [dataclasses.replace(base, handler=_handler)])
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=principal))
    monkeypatch.setattr(http_mod, "_authorize", _admit)
    monkeypatch.setattr(http_mod, "_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr("server.transport._common.emit_op_audit", _noop)
    monkeypatch.setattr("server.transport._common.emit_budget_violation", _noop)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return TestClient(app), seen


def test_a_handler_sees_http_over_http(over_http: tuple[TestClient, list[str]]) -> None:
    client, seen = over_http
    body = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k", "reason": "t"}
    r = client.post("/v1/memory.unlock", json=body, headers={"Authorization": "Bearer t"})
    assert r.status_code == 200, r.text
    assert seen == ["http"]
    assert call_transport() == ""
