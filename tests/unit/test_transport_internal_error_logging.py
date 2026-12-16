"""Regression: a handler exception that falls into the generic
INTERNAL_ERROR path MUST log the full traceback server-side.

The HTTP response carries only the request id (never ``str(e)``, which
can hold ClickHouse / SQL text), so without a ``log.exception`` in the
generic handler the failure is undiagnosable from the server logs.

The response shape is also locked here.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from server.operations.base import Operation, Role
from server.transport import http as http_mod


class _ProbeInput(BaseModel):
    org: str = "-"
    namespace: str = "-"


class _ProbeOutput(BaseModel):
    ok: bool = True


async def _raises_keyerror(_: _ProbeInput) -> _ProbeOutput:
    # A raw dict subscript on a row missing the column.
    raise KeyError("memory_id")


def _client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    op = Operation(
        name="probe.internal_error",
        input_model=_ProbeInput,
        output_model=_ProbeOutput,
        handler=_raises_keyerror,
        idempotent=False,
        required_role=Role.VIEWER,
    )

    # No CH in unit tests — agent-event emission is out of scope here.
    def _no_emit(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(http_mod, "_emit_event", _no_emit)
    # Force the anonymous path regardless of the local .env.
    monkeypatch.setattr(http_mod.settings, "auth_required", False)
    monkeypatch.setattr(
        type(http_mod.settings),
        "auth_actually_required",
        lambda self: False,
        raising=False,
    )

    app = FastAPI()
    app.add_api_route(op.http_path, http_mod._make_endpoint(op), methods=["POST"])
    return TestClient(app, raise_server_exceptions=False)


def test_internal_error_logs_traceback_and_keeps_response_shape(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="server.transport.http"):
        resp = client.post("/v1/probe.internal_error", json={})

    # 500 + code + a message naming the request id, not the exception.
    assert resp.status_code == 500
    detail = resp.json()["detail"]
    assert detail["code"] == "INTERNAL_ERROR"
    assert detail["request_id"]
    assert detail["message"] == f"internal error; request_id={detail['request_id']}"

    # An ERROR record with the traceback.
    records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "op.internal_error" in r.getMessage()
    ]
    assert records, "generic INTERNAL_ERROR path logged nothing"
    record = records[0]
    assert record.exc_info is not None
    assert "KeyError" in caplog.text
    # The traceback names the raising frame, not just the message.
    assert "_raises_keyerror" in caplog.text
