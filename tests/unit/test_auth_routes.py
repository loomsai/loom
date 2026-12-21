"""The token-introspection routes: the JWKS an RS256 verifier reads and
`/v1/whoami`. Characterized on a bare app with only these routes attached."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.auth import keyring, routes
from server.auth.jwt import RevocationUnavailable, mint_token
from server.settings import settings
from tests import end_user_issuer


def _client() -> TestClient:
    app = FastAPI()
    routes.attach(app)
    return TestClient(app)


def _rsa_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def _ec_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def _keyring(monkeypatch: pytest.MonkeyPatch, keys: dict[str, tuple[str, str]]) -> None:
    """kid → (algorithm, public PEM) as the keyring loaded them."""
    loaded = {
        k: keyring.SigningKey(k, alg, "private", pem, datetime.min)
        for k, (alg, pem) in keys.items()
    }
    monkeypatch.setattr(keyring, "_view", keyring._View(loaded=True, keys=loaded))


def test_jwks_is_empty_under_hs256(monkeypatch: pytest.MonkeyPatch) -> None:
    """HS256 keys have no public half, and a gateway's keys are not Loom's to publish."""
    _keyring(monkeypatch, {"h1": ("HS256", "")})
    monkeypatch.setattr(settings, "jwt_public_keys_json", json.dumps({"gw": _rsa_pem()}))
    assert _client().get("/v1/.well-known/jwks.json").json() == {"keys": []}


def test_jwks_lists_one_rsa_key_per_kid_and_skips_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _keyring(
        monkeypatch,
        {
            "k1": ("RS256", _rsa_pem()),
            "k2": ("RS256", _rsa_pem()),
            "ec": ("RS256", _ec_pem()),
            "bad": ("RS256", "not a pem"),
            "h1": ("HS256", ""),
        },
    )
    body = _client().get("/v1/.well-known/jwks.json").json()
    assert [k["kid"] for k in body["keys"]] == ["k1", "k2"]
    for k in body["keys"]:
        assert {k["kty"], k["use"], k["alg"]} == {"RSA", "sig", "RS256"}
        assert k["e"] == "AQAB" and "=" not in k["n"]


def test_whoami_without_a_bearer_is_unauthenticated() -> None:
    assert _client().get("/v1/whoami").json() == {"authenticated": False}
    # A credential Loom cannot read is answered like a bad token: with the reason.
    r = _client().get("/v1/whoami", headers={"Authorization": "Basic x"})
    assert r.status_code == 200 and r.json()["authenticated"] is False and r.json()["reason"]


def test_an_op_call_with_no_token_is_told_the_header_and_where_a_token_comes_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call that sends no token where one is required is answered
    `missing bearer token` alone, with no word of the header or where a token comes from."""
    from server.transport import http as http_mod

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    r = TestClient(app).post("/v1/memory.get", json={"memory_key": "k"})
    assert r.status_code == 401
    assert r.json()["detail"] == {
        "code": "AUTH_INVALID",
        "message": "missing bearer token: send `Authorization: Bearer <token>`; `loom login` "
        "signs a terminal in, and the dashboard's Settings → Tokens makes a token",
        "reason": "missing",
    }


def test_whoami_with_a_bad_token_is_a_200_with_the_reason() -> None:
    r = _client().get("/v1/whoami", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is False and body["reason"]


def test_whoami_while_revocation_is_unloaded_is_a_retryable_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _unavailable(_token: str) -> None:
        raise RevocationUnavailable("revocation list not loaded")

    monkeypatch.setattr(routes, "authenticate_token", AsyncMock(side_effect=_unavailable))
    r = _client().get("/v1/whoami", headers={"Authorization": "Bearer t"})
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "5"
    assert r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"


def test_whoami_with_a_valid_token_returns_its_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(subject="alice", org="o", namespaces=["n"], roles=["writer"])
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["authenticated"] is True
    assert (body["subject"], body["org"], body["namespaces"]) == ("alice", "o", ["n"])
    assert body["roles"] == ["WRITER"] and body["is_service_account"] is True
    assert body["wielded_roles"] == ["WRITER"] and body["delegated"] is False
    assert body["reads_org"] is False
    assert isinstance(body["iat"], int)
    assert set(body) == _WHOAMI_KEYS
    # No acting-for header: the bearer's own subject, acting for no one.
    assert (body["effective_subject"], body["impersonated_by"]) == ("alice", "")


_WHOAMI_KEYS = {
    "authenticated",
    "subject",
    "org",
    "namespaces",
    "roles",
    "wielded_roles",
    "is_service_account",
    "delegated",
    "reads_org",
    "kid",
    "exp",
    "iat",
    "effective_subject",
    "impersonated_by",
}


class _Counter:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def add(self, _n: int, attributes: dict[str, str]) -> None:
        self.calls.append(attributes)


def _whoami_as(subject: str, acting_for: str) -> dict[str, object]:
    token = mint_token(subject=subject, org="o", namespaces=["n"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": acting_for}
    r = _client().get("/v1/whoami", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_whoami_reports_the_subject_a_trusted_caller_acts_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami ignores the acting-for header a trusted caller sends, or reports
    the acted-for subject's roles in place of the bearer's."""
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    body = _whoami_as("gateway", "x")
    assert (body["effective_subject"], body["impersonated_by"]) == ("x", "gateway")
    assert body["subject"] == "gateway" and body["roles"] == ["VIEWER"]
    assert set(body) == _WHOAMI_KEYS


def test_whoami_from_an_untrusted_bearer_ignores_the_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    body = _whoami_as("sa:bot", "x")
    assert (body["subject"], body["effective_subject"], body["impersonated_by"]) == (
        "sa:bot",
        "sa:bot",
        "",
    )


@pytest.mark.parametrize("acted_for", ["bob", "nobody@example.com"])
def test_whoami_never_checks_the_acted_for_subject(
    monkeypatch: pytest.MonkeyPatch, acted_for: str
) -> None:
    """A subject revoked outright (`bob`) or unknown to Loom is reported as sent: whoami
    runs no acted-for check, which would refuse `bob` however it were called, and the
    answer echoes the name and says nothing of its grants, roles or existence."""
    from server.auth import authz

    async def _refuses(*_a: object, **_k: object) -> None:
        raise AssertionError("whoami checked the acted-for subject")

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(rev, "_revoked_jtis", frozenset({"bob"}))
    monkeypatch.setattr(rev, "_revoked_folded", frozenset({"bob"}))
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    monkeypatch.setattr(authz, "check_acted_for", _refuses)
    body = _whoami_as("gateway", acted_for)
    assert body["effective_subject"] == acted_for
    assert set(body) == _WHOAMI_KEYS


def test_whoami_from_an_end_user_token_names_the_service_that_signed_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An end user runs for the issuer that signed its token, as its ledger rows record:
    `impersonated_by` names that issuer, with or without an acting-for header, which an
    end user's token may not send."""
    private, public = end_user_issuer.new_key()
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(
        settings, "jwt_end_user_issuers_json", end_user_issuer.issuers_setting(public)
    )
    token = end_user_issuer.mint("acme", "u-1", private_pem=private)
    for acting_for in ({}, {"X-Loom-On-Behalf-Of": "x"}):
        headers = {"Authorization": f"Bearer {token}", **acting_for}
        r = _client().get("/v1/whoami", headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["subject"], body["effective_subject"], body["impersonated_by"]) == (
            "user:u-1",
            "user:u-1",
            end_user_issuer.ISSUER,
        )


def test_whoami_refuses_a_subject_no_trusted_caller_may_act_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant principal is refused as the op transports refuse it, and counted."""
    from server.observability import metrics

    counter = _Counter()
    monkeypatch.setattr(metrics, "_auth_refusals", counter)
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    token = mint_token(subject="gateway", org="o", namespaces=["n"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "group:staff"}
    r = _client().get("/v1/whoami", headers=headers)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert [c["loom.transport"] for c in counter.calls] == ["http"]


@pytest.mark.parametrize(
    ("scope", "user", "expected"),
    [
        (None, "pinned", "own_user"),
        ("namespace", "pinned", "own_user"),
        ("own_user", None, "own_user"),
        ("own_session", "pinned", "own_session"),
        ("own_session", None, "own_session"),
    ],
)
def test_whoami_reports_read_requirements_without_the_user_id(
    monkeypatch: pytest.MonkeyPatch, scope: str | None, user: str | None, expected: str
) -> None:
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="alice",
        org="o",
        namespaces=["n"],
        roles=["viewer"],
        read_scope=scope,
        read_user_id=user,
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["read_scope"] == expected
    assert body["read_user_pinned"] is bool(user)
    assert "read_user_id" not in body


@pytest.mark.parametrize(
    ("claims", "wielded"),
    [
        pytest.param({}, ["PLATFORM_ADMIN"], id="own token"),
        pytest.param(
            {"session_id": "s1", "first_party": True}, ["PLATFORM_ADMIN"], id="first-party session"
        ),
        pytest.param({"ns_roles": {"n": "admin"}}, ["WRITER"], id="scoped token"),
        pytest.param(
            {
                "creator": "alice",
                "parents": ["parent-jti"],
                "parent_subjects": ["alice"],
                "parent_iats": [1],
            },
            ["WRITER"],
            id="delegated token",
        ),
        pytest.param({"session_id": "s1"}, ["WRITER"], id="third-party session"),
    ],
)
def test_whoami_lists_the_roles_the_checks_count_beside_the_minted_ones(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, object], wielded: list[str]
) -> None:
    """A `platform_admin` the token does not wield counts as `writer` (`wielded_roles`), the
    role `require_admin` and every other check read; `roles` stays the claim as minted."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="alice",
        org="o",
        namespaces=["n"],
        roles=["platform_admin"],
        is_service_account=False,
        ttl_seconds=3600,
        **claims,  # type: ignore[arg-type]
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["authenticated"] is True, body
    assert body["roles"] == ["PLATFORM_ADMIN"]
    assert body["wielded_roles"] == wielded
    assert body["delegated"] is ("creator" in claims)


def test_whoami_lists_a_scoped_tokens_namespace_roles_and_where_it_saves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token scoped per namespace acts by its `ns_roles`, not its empty `roles`: the answer
    lists them, and the namespace a call that names none saves to."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="ben",
        org="o",
        namespaces=["gated", "notes"],
        roles=[],
        ns_roles={"gated": "admin", "notes": "viewer"},
        saves_to="gated",
        is_service_account=False,
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["roles"] == [] and body["wielded_roles"] == []
    assert body["ns_roles"] == {"gated": "admin", "notes": "viewer"}
    assert body["saves_to"] == "gated"


_DELEGATED = {
    "creator": "alice",
    "parents": ["parent-jti"],
    "parent_subjects": ["alice"],
    "parent_iats": [1],
}


@pytest.mark.parametrize(
    ("org", "namespaces", "roles", "claims", "reads"),
    [
        pytest.param("o", ["personal-alice"], ["org_admin"], {}, True, id="org admin"),
        pytest.param(
            "o",
            ["personal-alice"],
            ["org_admin"],
            {"session_id": "s1", "first_party": True},
            True,
            id="org admin's dashboard session",
        ),
        pytest.param("o", ["n"], ["platform_admin"], {}, True, id="platform admin"),
        pytest.param("o", ["*"], ["admin"], {}, True, id="star claim"),
        pytest.param("o", ["*"], ["viewer"], {}, True, id="star claim viewer"),
        pytest.param("o", ["n"], ["admin"], {}, False, id="named claim"),
        pytest.param("*", ["*"], ["org_admin"], {}, False, id="token of every org"),
        pytest.param("o", ["*"], ["admin"], _DELEGATED, False, id="delegated star claim"),
        pytest.param(
            "o", ["personal-alice"], ["org_admin"], {"session_id": "s1"}, False, id="third party"
        ),
        pytest.param("o", ["*"], ["admin"], {"ns_roles": {"n": "admin"}}, False, id="scoped"),
    ],
)
def test_whoami_says_whether_the_token_reads_past_its_claims(
    monkeypatch: pytest.MonkeyPatch,
    org: str,
    namespaces: list[str],
    roles: list[str],
    claims: dict[str, object],
    reads: bool,
) -> None:
    """`reads_org`: the gate admits the token in its own org past the namespaces its claim
    names (`context.reads_past_claims`), so the dashboard opens a link to one of them."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="alice",
        org=org,
        namespaces=namespaces,
        roles=roles,
        is_service_account=False,
        ttl_seconds=3600,
        **claims,  # type: ignore[arg-type]
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["authenticated"] is True, body
    assert body["reads_org"] is reads


def test_the_app_serves_the_routes() -> None:
    from server.main import app

    paths = app.openapi()["paths"]
    assert set(paths["/v1/.well-known/jwks.json"]) == {"get"}
    assert set(paths["/v1/whoami"]) == {"get"}
