"""A report names its run over both transports: a `run_id` of `-` is refused (422) over
HTTP and MCP alike, whatever run the request's `X-Loom-Run-Id` header labels, and
nothing is written."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.bearer as bearer_mod
from server.auth.jwt import AuthInfo
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ACTIVE = {"org": "o", "namespace": "n", "run_id": "r1", "status": "active", "user_id": "-"}
HEADER = {"X-Loom-Run-Id": "r1"}


def _runs(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """ClickHouse holds the active run `r1` of o/n and no live state for it."""
    ch = RecordingCH(strict=False)
    ch.on(
        "FROM loom.agent_runs FINAL",
        lambda sql, params: [ACTIVE] if params.get("rid") == "r1" else [],
    )
    ch.on("FROM loom.run_state FINAL", [])
    return ch.install(monkeypatch, "server.tasks.app.run_resolve", "server.tasks.app.run_progress")


def _http(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from server.transport import http as http_mod

    token = AuthInfo(
        subject="sa:alice",
        org="o",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("server.transport.gates.admitted", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr("server.knowledge.app.session_admission.require", _noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "identity_provider", "", raising=False)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=token))
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [OPERATIONS_BY_NAME["run.progress"]])
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return TestClient(app, raise_server_exceptions=False)


def _mcp(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    import server.transport.mcp as mcp
    import server.transport.mcp_call as mcp_call

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "n", "agent": "claude-code"}

    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    app = FastAPI()
    mcp.attach(app)
    return TestClient(app)


def test_a_report_over_http_names_its_run_whatever_the_header_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _runs(monkeypatch)
    body = {"org": "o", "namespace": "n", "run_id": "-", "doing": "x"}
    sent = _http(monkeypatch).post(
        "/v1/run.progress", json=body, headers={"Authorization": "Bearer t", **HEADER}
    )
    assert sent.status_code == 422, sent.text
    assert "run_id names no run" in sent.text
    assert ch.inserted("run_state") == []


def test_a_report_over_mcp_names_its_run_whatever_the_header_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _runs(monkeypatch)
    report = {"op": "run.progress", "arguments": {"run_id": "-", "doing": "x"}}
    call = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": report},
    }
    result = _mcp(monkeypatch).post("/mcp", json=call, headers=HEADER).json()["result"]
    assert result.get("isError"), result
    assert "run_id names no run" in str(result)
    assert ch.inserted("run_state") == []
