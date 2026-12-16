"""The request's repository (`X-Loom-Repo: repo:<10 hex>`) and coding-agent client
(`X-Loom-Client`), parsed and published by both transports for the serving paths that
leave out what the repository's instruction file already carries, and its line of work
(`X-Loom-Lineage`, `X-Loom-Branch`), which the automatic surfaces serve scoped rows on."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.bearer as bearer_mod
from server.auth.jwt import AuthInfo
from server.memory.domain.request_repo import (
    current_request_branch,
    current_request_client,
    current_request_lineage,
    current_request_repo,
    parse_request_client,
    parse_request_lineage,
    parse_request_repo,
    set_request_branch,
    set_request_repo,
    without_request_repo,
)
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

HEADERS = {
    "X-Loom-Repo": "repo:0123456789",
    "X-Loom-Client": "Codex",
    "X-Loom-Lineage": "Session-ABC",
    "X-Loom-Branch": "Feat/X",
}


PUBLISHED = ("0123456789", "codex", "session-abc", "feat/x")
NONE = ("", "", "", "")


def _published() -> tuple[str, ...]:
    return (
        current_request_repo(),
        current_request_client(),
        current_request_lineage(),
        current_request_branch(),
    )


def test_parse_accepts_repo_tag() -> None:
    assert parse_request_repo("repo:0123456789") == "0123456789"
    assert parse_request_repo("  repo:abcdef0123 ") == "abcdef0123"


@pytest.mark.parametrize(
    "value",
    [None, "", "repo:XYZ", "repo:012345678", "repo:0123456789a", "0123456789", "repo:ABCDEF0123"],
)
def test_parse_rejects_malformed(value: object) -> None:
    assert parse_request_repo(value) == ""


def test_client_header_parsed() -> None:
    assert parse_request_client("claude-code") == "claude-code"
    assert parse_request_client(" Codex ") == "codex"
    for other in (None, "", "cursor", "claude"):
        assert parse_request_client(other) == ""


def test_lineage_header_parse() -> None:
    assert parse_request_lineage(" Session-ABC ") == "session-abc"
    assert parse_request_lineage("cc:6f1c0c1e.1") == "cc:6f1c0c1e.1"
    assert parse_request_lineage("a" * 128) == "a" * 128
    for other in (None, "", "-", "-abc", "a" * 129, "has space", "slash/no", "ümlaut"):
        assert parse_request_lineage(other) == ""


def test_branch_header_parse() -> None:
    for raw, branch in [(" Feat/X ", "feat/x"), ("release-1.2+fix", "release-1.2+fix")]:
        set_request_branch(raw)
        assert current_request_branch() == branch
    for other in (None, "", "a" * 201, "feat x", "feat~1", "ветка"):
        set_request_branch(other)
        assert current_request_branch() == ""


async def test_without_request_repo_names_none_inside_and_restores_after() -> None:
    set_request_repo("repo:0123456789")
    with without_request_repo():
        assert current_request_repo() == ""
    assert current_request_repo() == "0123456789"


def test_http_publishes_the_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """An op served over HTTP reads the request's repository, client, lineage and branch in
    its handler."""
    from server.transport import http as http_mod

    seen: list[tuple[str, ...]] = []

    async def handler(inp: Any) -> Any:
        seen.append(_published())
        raise RuntimeError("the probe answers nothing")

    op = dataclasses.replace(OPERATIONS_BY_NAME["memory.get"], handler=handler)
    token = AuthInfo(
        subject="sa:alice",
        org="o",
        namespaces=("alice",),
        roles=(Role.VIEWER,),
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
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    client = TestClient(app, raise_server_exceptions=False)
    body = {"org": "o", "namespace": "alice", "agent": "a", "memory_key": "k"}

    malformed = {
        "X-Loom-Repo": "repo:XYZ",
        "X-Loom-Client": "cursor",
        "X-Loom-Lineage": "has space",
        "X-Loom-Branch": "feat x",
    }
    for headers in (HEADERS, malformed, {}):
        client.post("/v1/memory.get", json=body, headers={"Authorization": "Bearer t", **headers})
    assert seen == [PUBLISHED, NONE, NONE]


async def test_mcp_publishes_the_headers() -> None:
    """The MCP transport reads the headers where it reads the bearer, before any
    `tools/call` of the request runs."""
    from server.transport.mcp_auth import _verify_bearer

    request = SimpleNamespace(headers={k.lower(): v for k, v in HEADERS.items()})
    assert await _verify_bearer(request) is None  # no bearer: nothing to verify
    assert _published() == PUBLISHED
    await _verify_bearer(SimpleNamespace(headers={}))
    assert _published() == NONE
