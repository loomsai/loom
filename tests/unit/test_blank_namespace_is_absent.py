"""A blank or "-" namespace names none, on both transports, before validation.

The gate reads an empty, whitespace or "-" namespace as absent and checks the caller's
role across the org. The handler must read the same: an op that requires a namespace
fails validation naming it, and one where it is optional runs without it, never on the
literal "-", "" or "  " namespace that no claim or grant covers.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.bearer as bearer_mod
import server.transport.mcp_call as mcp_call
import server.transport.mcp_outcome as mcp_outcome
from server.auth.jwt import AuthInfo, TokenError
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

BLANK = ["-", "", "  "]
BODIES = {
    "memory.set": {"agent": "a", "memory_key": "k", "value": "v"},
    "memory.get": {"agent": "a", "memory_key": "k"},
    "memory.search": {"query": "q"},
    "learnings.quality": {},
}
TOKENS = {
    # Claimed to one namespace, with a flat role: it names no other namespace of its org.
    "one-namespace": AuthInfo(
        subject="sa:alice",
        org="o",
        namespaces=("alice",),
        roles=(Role.WRITER,),
        is_service_account=True,
    ),
    # Every org, but claimed to one namespace name in each.
    "org-wide": AuthInfo(
        subject="sa:fleet",
        org="*",
        namespaces=("team-a",),
        roles=(Role.WRITER,),
        is_service_account=True,
    ),
    "platform-admin": AuthInfo(
        subject="sa:ops",
        org="plat",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=True,
    ),
}
# The org each token's call names: its own, or another for a token that may act there.
ORG_OF = {"one-namespace": "o", "org-wide": "acme", "platform-admin": "acme"}


def _verify(token: str, *, secret: str | None = None) -> AuthInfo:
    if token not in TOKENS:
        raise TokenError("bad token")
    return TOKENS[token]


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The ops of BODIES on both transports with the real gate; each handler records
    the namespace it was handed (`ran`) and answers nothing."""
    from server.transport import http as http_mod

    seen: list[tuple[str, Any]] = []

    def _recorder(name: str) -> Any:
        async def _handler(inp: Any) -> Any:
            seen.append((name, inp.namespace))
            raise RuntimeError("the probe answers nothing")

        return _handler

    ops = [
        dataclasses.replace(OPERATIONS_BY_NAME[name], handler=_recorder(name)) for name in BODIES
    ]

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("server.transport.gates.admitted", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr("server.knowledge.app.session_admission.require", _noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "identity_provider", "", raising=False)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    for op in ops:
        tool = f"loom_probe_{op.name.replace('.', '_')}"
        monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, tool, op)
    monkeypatch.setattr(mcp_call, "_emit_mcp_event", lambda *a, **k: None)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return {"http": TestClient(app, raise_server_exceptions=False), "ran": seen}


def _http(probe: dict[str, Any], op_name: str, who: str, namespace: str) -> Any:
    body = {"org": ORG_OF[who], "namespace": namespace, **BODIES[op_name]}
    headers = {"Authorization": f"Bearer {who}"}
    return probe["http"].post(f"/v1/{op_name}", json=body, headers=headers)


@pytest.mark.parametrize("who", list(TOKENS))
@pytest.mark.parametrize("op_name", ["memory.set", "memory.get", "memory.search"])
@pytest.mark.parametrize("namespace", BLANK)
def test_a_required_namespace_sent_blank_or_dash_fails_validation_naming_it(
    probe: dict[str, Any], who: str, op_name: str, namespace: str
) -> None:
    r = _http(probe, op_name, who, namespace)
    assert probe["ran"] == [], f"the handler ran on namespace {probe['ran'][0][1]!r}"
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert [list(e["loc"]) for e in detail["errors"]] == [["namespace"]]


@pytest.mark.parametrize("who", ["one-namespace", "org-wide"])
def test_a_namespace_the_token_does_not_claim_is_refused(probe: dict[str, Any], who: str) -> None:
    """What a blank or "-" namespace must not get around: a claim names the namespaces
    a flat role reaches."""
    r = _http(probe, "memory.set", who, "bob")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert probe["ran"] == []


def test_the_namespace_a_token_claims_still_reaches_its_handler(probe: dict[str, Any]) -> None:
    assert _http(probe, "memory.get", "one-namespace", "alice").status_code == 500  # the probe
    assert probe["ran"] == [("memory.get", "alice")]


@pytest.mark.parametrize("namespace", BLANK)
def test_an_optional_namespace_sent_blank_or_dash_runs_without_one(
    probe: dict[str, Any], namespace: str
) -> None:
    _http(probe, "learnings.quality", "one-namespace", namespace)
    assert probe["ran"] == [("learnings.quality", None)]


@pytest.mark.parametrize("namespace", BLANK)
def test_mcp_with_no_default_to_fill_fails_validation_naming_the_namespace(
    monkeypatch: pytest.MonkeyPatch, probe: dict[str, Any], namespace: str
) -> None:
    """A caller whose claim holds no home gets no default in its own org: a blank or "-"
    namespace stays absent, as over HTTP."""

    async def _no_home(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "", "agent": "a"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_home)
    args = {"org": "o", "namespace": namespace, **BODIES["memory.get"]}
    params = {"name": "loom_probe_memory_get", "arguments": args}
    answer = asyncio.run(mcp_call._call_tool(1, params, auth=TOKENS["one-namespace"]))
    result = answer["result"]
    assert probe["ran"] == [], f"the handler ran on namespace {probe['ran'][0][1]!r}"
    assert result["isError"]
    body = result["structuredContent"]
    assert body["code"] == "VALIDATION_FAILED"
    assert [list(e["loc"]) for e in body["errors"]] == [["namespace"]]
