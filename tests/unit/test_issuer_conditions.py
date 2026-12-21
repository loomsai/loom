"""An end-user issuer's required claim conditions: the limits org.issuers.set holds them to
before anything is written, a platform issuer's (`jwt_end_user_issuers_json`) refusing a
token signed for another application, the checks that run before them, the refusal's
`reason` on HTTP and MCP, its count, and the audit row naming the claims alone.

An org's own issuer's conditions, stored and enforced, are in test_org_issuers.py."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from server.auth import bearer, revocation
from server.auth.jwt import TokenError, verify_token
from server.core import claim_conditions, pg
from server.identity.api.models_org_issuers import OrgIssuersSetInput
from server.observability import metrics
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import EndUserIssuer, settings
from tests import end_user_issuer

_PRIVATE, _PUBLIC = end_user_issuer.new_key()
ISSUER = "https://chat.acme.example"
# A value no refusal, log line or audit row may echo.
_MARKER = "zq-app-7f3e"


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform end-user issuer, whose tokens must carry `azp: app-1`."""
    setting = end_user_issuer.issuers_setting(_PUBLIC, required_claims={"azp": "app-1"})
    monkeypatch.setattr(settings, "jwt_end_user_issuers_json", setting)


def _token(**claims: Any) -> str:
    return end_user_issuer.mint("acme", "u-1", private_pem=_PRIVATE, **claims)


def _refusal(token: str) -> TokenError:
    with pytest.raises(TokenError) as refused:
        verify_token(token)
    return refused.value


# The limits, checked before the handler.


@pytest.mark.parametrize(
    "conditions",
    [
        {f"c{n}": "v" for n in range(17)},
        {"azp": "*"},
        {"azp": _MARKER * 30},
        {"azp": ""},
        {"azp": _MARKER + "\n"},
        {"a claim": _MARKER},
    ],
)
def test_conditions_outside_their_limits_are_refused_naming_no_value(
    conditions: dict[str, str],
) -> None:
    with pytest.raises(ValidationError) as refused:
        OrgIssuersSetInput(org="acme", issuer=ISSUER, required_claims=conditions)
    assert refused.value.errors()[0]["loc"][0] == "required_claims"
    assert _MARKER not in json.dumps(refused.value.errors(include_input=False), default=str)


def test_sixteen_conditions_and_a_prefix_are_taken() -> None:
    doc = " ".join(str(OrgIssuersSetInput.__doc__).split())
    assert f"`required_claims`, at most {claim_conditions.MAX_CONDITIONS}," in doc
    sixteen = {f"c{n}": "app*" for n in range(16)}
    assert OrgIssuersSetInput(org="acme", issuer=ISSUER, required_claims=sixteen).required_claims
    assert OrgIssuersSetInput(org="acme", issuer=ISSUER).required_claims is None


@pytest.fixture
def op_endpoint(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """`POST /v1/org.issuers.set` over a store that fails any statement it is sent."""
    from server.transport import http

    async def no_statement(*_: Any, **__: Any) -> Any:
        raise AssertionError("a refused call sends no statement")

    for name in ("fetch", "fetchrow", "execute"):
        monkeypatch.setattr(pg, name, no_statement)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(http, "ALL_OPERATIONS", [OPERATIONS_BY_NAME["org.issuers.set"]])
    monkeypatch.setattr(http, "_emit_event", lambda *a, **kw: None)
    app = FastAPI()
    app.include_router(http.build_router())
    return TestClient(app)


@pytest.mark.parametrize(
    "conditions", [{f"c{n}": "v" for n in range(17)}, {"azp": "*"}, {"azp": _MARKER * 30}]
)
def test_the_op_answers_422_and_writes_nothing(
    op_endpoint: TestClient, conditions: dict[str, str]
) -> None:
    r = op_endpoint.post(
        "/v1/org.issuers.set",
        json={"org": "acme", "issuer": ISSUER, "jwks_url": ISSUER, "required_claims": conditions},
    )
    assert r.status_code == 422, r.text
    assert "required_claims" in r.text and _MARKER not in r.text


# A platform issuer's conditions.


def test_a_platform_issuer_refuses_a_token_issued_to_another_application(
    platform: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="server.auth.jwt")
    assert verify_token(_token(azp="app-1")).org == "acme"
    for refused in (_token(azp=_MARKER), _token(), _token(azp=["x"]), _token(azp={"app-1": 1})):
        e = _refusal(refused)
        assert e.reason == "authorized_party"
        assert "'azp'" in str(e) and _MARKER not in str(e)
    assert "'azp'" in caplog.text and _MARKER not in caplog.text


def test_a_list_claim_meets_a_condition_when_one_element_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setting = end_user_issuer.issuers_setting(
        _PUBLIC, required_claims={"groups": "app-1", "tid": "t-*"}
    )
    monkeypatch.setattr(settings, "jwt_end_user_issuers_json", setting)
    assert verify_token(_token(groups=["x", "app-1"], tid="t-9")).org == "acme"
    assert _refusal(_token(groups=["x"], tid="t-9")).reason == "authorized_party"
    assert _refusal(_token(groups="app-1", tid="u-9")).reason == "authorized_party"


def test_the_conditions_run_after_every_other_check(platform: None) -> None:
    expired = _token(azp=_MARKER, iat=1, exp=2)
    assert _refusal(expired).reason == "expired"
    revocation.revoked_here("jti-revoked")
    assert _refusal(_token(azp=_MARKER, jti="jti-revoked")).reason == "revoked"
    other_org = end_user_issuer.mint("beta", "u-1", private_pem=_PRIVATE, azp=_MARKER)
    assert _refusal(other_org).reason == "invalid"


@pytest.mark.parametrize(
    ("conditions", "refusal"),
    [
        ({"azp": "*"}, "a bare `*`"),
        ({f"c{n}": "v" for n in range(17)}, "at most 16"),
        (["azp"], "map each claim"),
    ],
)
def test_a_bad_platform_setting_refuses_the_boot(conditions: object, refusal: str) -> None:
    spec = {"orgs": ["acme"], "keys": {"k": _PUBLIC}, "required_claims": conditions}
    with pytest.raises(ValueError, match=f"end-user issuer 'iss': .*{refusal}"):
        EndUserIssuer.parse("iss", spec)
    without = EndUserIssuer.parse("iss", {"orgs": ["acme"], "keys": {"k": _PUBLIC}})
    assert without.required_claims == ()


# The refusal on the wire, and its count.


async def test_http_answers_401_with_the_reason(platform: None) -> None:
    with pytest.raises(HTTPException) as refused:
        await bearer.verify_bearer(_token(azp=_MARKER))
    assert refused.value.status_code == 401
    assert refused.value.detail["code"] == "AUTH_INVALID"
    assert refused.value.detail["reason"] == "authorized_party"
    assert _MARKER not in json.dumps(refused.value.detail)
    assert bearer.missing_bearer().detail["reason"] == "missing"


def test_mcp_answers_401_with_the_same_reason(
    platform: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.transport import mcp as mcp_mod

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr(settings, "oauth_enabled", False)
    app = FastAPI()
    mcp_mod.attach(app)
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "loom_search"}}
    with TestClient(app) as c:
        r = c.post("/mcp", json=call, headers={"Authorization": f"Bearer {_token()}"})
        assert r.status_code == 401, r.text
        data = r.json()["error"]["data"]
        assert (data["code"], data["reason"]) == ("AUTH_INVALID", "authorized_party")
        assert 'error_description="authorized_party: ' in r.headers["www-authenticate"]
        # A token that meets them is an end user's, which MCP serves no differently.
        r = c.post("/mcp", json=call, headers={"Authorization": f"Bearer {_token(azp='app-1')}"})
        assert r.status_code == 403, r.text
        r = c.post("/mcp", json=call)
        assert r.status_code == 401 and r.json()["error"]["data"]["reason"] == "missing"


def test_the_refusal_is_counted_under_its_own_reason() -> None:
    assert "authorized_party" in metrics.AUTH_REFUSAL_REASONS
    refused = TokenError("claim 'azp' does not meet a condition", reason="authorized_party")
    assert metrics.auth_refusal_reason(refused) == "authorized_party"


# The audit row.


def test_the_audit_row_names_the_claims_never_their_values() -> None:
    op = OPERATIONS_BY_NAME["org.issuers.set"]
    assert op.audit and op.audit_subject is not None
    named = OrgIssuersSetInput(org="acme", issuer=ISSUER, required_claims={"azp": _MARKER})
    subject = op.audit_subject(named, None)
    assert subject["required_claims"] == ["azp"] and subject["org"] == "acme"
    assert _MARKER not in json.dumps(subject)
    left_out = op.audit_subject(OrgIssuersSetInput(org="acme", issuer=ISSUER), None)
    assert left_out["required_claims"] is None
