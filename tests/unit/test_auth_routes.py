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
    assert isinstance(body["iat"], int)
    assert set(body) == {
        "authenticated",
        "subject",
        "org",
        "namespaces",
        "roles",
        "wielded_roles",
        "is_service_account",
        "delegated",
        "kid",
        "exp",
        "iat",
    }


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


def test_the_app_serves_the_routes() -> None:
    from server.main import app

    paths = app.openapi()["paths"]
    assert set(paths["/v1/.well-known/jwks.json"]) == {"get"}
    assert set(paths["/v1/whoami"]) == {"get"}
