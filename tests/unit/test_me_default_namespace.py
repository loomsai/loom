"""`GET /v1/me/default-namespace`: where a call from the bearer's token that names no
namespace lands, as MCP and the token mint resolve it (`caller_home`)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth.jwt import AuthInfo
from server.identity.app import caller_home, me_routes
from server.operations.base import Role
from tests.unit.test_mcp_default_namespace import (  # noqa: F401 — fixture reuse
    _grants,
    _inputs,
    _member,
    _org_wide_writer,
    _platform_admin,
)

PATH = "/v1/me/default-namespace"


def _token(**over: Any) -> AuthInfo:
    fields: dict[str, Any] = {
        "subject": "fred@example.test",
        "org": "agt",
        "namespaces": ("agt-team", "personal-fred"),
        "roles": (Role.WRITER,),
        "is_service_account": False,
        **over,
    }
    return AuthInfo(**fields)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[AuthInfo, str]]:
    """Each (token, org) the route asks the resolver about; it answers by the token."""
    calls: list[tuple[AuthInfo, str]] = []

    async def resolver(auth: AuthInfo, org: str, *, assistant: bool = False) -> Any:
        calls.append((auth, org))
        if auth.saves_to:
            return auth.saves_to, []
        return "", ["agt-team"]

    monkeypatch.setattr(caller_home, "default_and_readable", resolver)
    return calls


def _client(monkeypatch: pytest.MonkeyPatch, token: AuthInfo | None) -> TestClient:
    async def verified(header: str | None, **_: Any) -> AuthInfo | None:
        return token

    monkeypatch.setattr("server.auth.bearer.verify_bearer_header", verified)
    app = FastAPI()
    me_routes.attach(app)
    return TestClient(app)


def test_it_answers_the_namespace_mcp_fills_in(monkeypatch, asked) -> None:
    token = _token(saves_to="personal-fred")
    r = _client(monkeypatch, token).get(PATH, headers={"Authorization": "Bearer t"})
    assert r.status_code == 200, r.text
    assert r.json() == {"org": "agt", "namespace": "personal-fred", "readable": []}
    assert asked == [(token, "agt")]


def test_a_token_with_no_default_is_told_what_it_may_name(monkeypatch, asked) -> None:
    r = _client(monkeypatch, _token()).get(PATH, headers={"Authorization": "Bearer t"})
    assert r.json() == {"org": "agt", "namespace": "", "readable": ["agt-team"]}


def test_no_bearer_is_refused(monkeypatch, asked) -> None:
    assert _client(monkeypatch, None).get(PATH).status_code == 401
    assert asked == []


def _saves_to_personal() -> AuthInfo:
    from tests.unit.principals import principal

    return principal(
        Role.WRITER,
        org="o",
        namespaces=("team", "personal-fred"),
        subject="fred@example.com",
        service_account=False,
        saves_to="personal-fred",
    )


@pytest.mark.parametrize(
    "make",
    [_member, _org_wide_writer, _platform_admin, _saves_to_personal],
    ids=["member", "org-wide", "platform-admin", "saves-to"],
)
def test_the_route_answers_what_mcp_fills_in_for_each_kind_of_token(
    _inputs: dict[str, Any],  # noqa: F811 — the fixture imported above
    monkeypatch: pytest.MonkeyPatch,
    make: Any,
) -> None:
    """Fails when the route and MCP's defaults (`mcp_identity._caller_defaults`) disagree
    on the org, the namespace or the readable names for a token: both run the one
    resolver with its inputs (grants, saved pick, kinds) read alike."""
    import asyncio

    from server.transport import mcp_identity

    _grants(monkeypatch, {"team": 2, "alice": 2})
    _inputs["kinds"].update({"team": "memory"})
    token = make()
    defaults = asyncio.run(mcp_identity._caller_defaults(token, assistant=False))
    assert defaults is not None
    r = _client(monkeypatch, token).get(PATH, headers={"Authorization": "Bearer t"})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "org": defaults["org"],
        "namespace": defaults["namespace"],
        "readable": defaults.get("readable", []),
    }


def test_an_end_user_token_is_refused_403_by_the_bearer_check(monkeypatch, asked) -> None:
    """Fails when the route serves an end user's token, or refuses it other than 403
    AUTH_INSUFFICIENT, which the CLI takes as "no default" (`take_identity`). The real
    `verify_bearer_header` runs: only the signature check below it is replaced."""
    end_user = _token(
        subject="user:u-1",
        namespaces=(),
        roles=(Role.VIEWER,),
        impersonated_by="chat-app",
        read_scope="own_user",
        read_user_id="u-1",
    )

    async def verified(token: str, **_: Any) -> AuthInfo:
        return end_user

    monkeypatch.setattr("server.auth.bearer.verify_bearer", verified)
    app = FastAPI()
    me_routes.attach(app)
    r = TestClient(app).get(PATH, headers={"Authorization": "Bearer t"})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert asked == []
