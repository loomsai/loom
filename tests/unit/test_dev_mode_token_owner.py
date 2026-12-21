"""With auth off (single-user included), every route that saves a token and the
token list that shows and revokes it agree on who the caller is: a valid bearer
names its owner, and an absent bearer selects the deliberate dev identity.
An invalid supplied credential is refused before anything is minted or saved."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth.jwt import mint_token
from server.core import naming, principals
from server.operations.base import Role
from server.settings import settings
from tests.unit.claims_fake import MemoryClaims
from tests.unit.revocation_fakes import revocation_read


class _Store:
    """`loom.service_accounts` as ReplacingMergeTree FINAL reads it: the last row per name."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.revocations: list[dict[str, Any]] = []  # loom.revoked_tokens
        self.writes: list[str] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.writes.append(table)
        if table == "loom.revoked_tokens":
            self.revocations.extend(rows)
        if table == "loom.service_accounts":
            for r in rows:
                self.rows[(r["org"], r["name"])] = {"revoked_at": None, "revoked_by": "", **r}

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        if "loom.revoked_tokens" in sql:
            return revocation_read(self.revocations, sql, params)
        if "max(version)" in sql:  # a new token's version, past its name's rows
            return {"v": time.time_ns()}
        row = self.rows.get((params["org"], params["name"]))
        if row is None or ("revoked_at IS NULL" in sql and row["revoked_at"] is not None):
            return None
        return row

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        return [
            r
            for (org, _name), r in self.rows.items()
            if org == params["org"] and r["created_by"].lower() in params["subs"]
        ]


@pytest.fixture(params=["auth-off", "single-user"])
def client(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from server.auth import authz, revocation
    from server.identity.app import me_callers, me_service_accounts, token_grants
    from server.insights.app import admin_routes

    if request.param == "single-user":
        # Single-user retains its deliberate identity when no bearer is supplied.
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "identity_provider", "single-user")
    else:
        monkeypatch.setattr(settings, "auth_required", False)
    assert not settings.auth_actually_required()

    store = _Store()
    monkeypatch.setattr("server.core.ch.get_client", lambda: store)

    async def _aliases(org: str, subject: str) -> list[str]:
        # alice signs in as `alice` or under her email: one person.
        if subject in ("alice", "alice@acme.dev"):
            return ["alice", "alice@acme.dev"]
        return [subject]

    async def _none(*a: Any, **k: Any) -> Any:
        return None

    async def _writer(*a: Any, **k: Any) -> Role:
        return Role.WRITER

    async def _zero(*a: Any, **k: Any) -> int:
        return 0

    async def _no_grants(*a: Any, **k: Any) -> list[str]:
        return []

    import server.core.grant_cache as grant_cache
    from server.auth import delegation
    from server.identity.app import caller_defaults, namespace_classification

    # alice's live grants, the same to the grant cache and to the default's ranking.
    alice = ["personal-alice", "team-x"]

    async def _grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks=dict.fromkeys(alice, 2) if subject == "alice" else {})

    async def _ranked(org: str, subs: list[str], **_: Any) -> list[dict[str, str]]:
        return [{"namespace": ns, "role": "writer"} for ns in alice] if "alice" in subs else []

    async def _active(*_a: Any, **_k: Any) -> bool:
        return True

    async def _none_restricted(org: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(delegation, "creator_account_active", _active)
    monkeypatch.setattr(namespace_classification, "restricted_set", _none_restricted)
    monkeypatch.setattr(grant_cache, "_read", _grant_map)

    async def _no_pick(*_a: Any, **_k: Any) -> str:
        return ""

    monkeypatch.setattr(caller_defaults, "ranked_grants", _ranked)
    monkeypatch.setattr(caller_defaults, "saved_default", _no_pick)
    monkeypatch.setattr(authz, "grant_role_for", _writer)
    monkeypatch.setattr(me_callers, "subject_aliases_of", _aliases)
    monkeypatch.setattr(me_callers, "caller_admin_of", _none)
    monkeypatch.setattr(revocation, "refresh", _zero)
    monkeypatch.setattr(token_grants, "grant_restricted_to_token", _no_grants)
    monkeypatch.setattr(token_grants, "revoke_token_grants", _zero)

    app = FastAPI()
    app.state.token_store = store
    app.include_router(admin_routes.org_admin_router)
    app.include_router(me_service_accounts.router)
    return TestClient(app)


def _alice() -> dict[str, str]:
    token = mint_token(
        subject="alice", org="acme", namespaces=["home"], roles=["writer"], ttl_seconds=300
    )
    return {"Authorization": f"Bearer {token}"}


def _alice_session() -> dict[str, str]:
    """alice's first-party sign-in session, which `personal_tokens.create` asks for."""
    token = mint_token(
        subject="alice",
        org="acme",
        namespaces=["home"],
        roles=["writer"],
        ttl_seconds=300,
        is_service_account=False,
        session_id="s1",
        first_party=True,
    )
    return {"Authorization": f"Bearer {token}"}


AUTH_HEADERS = [
    pytest.param({}, id="absent"),
    pytest.param({"Authorization": "Bearer not-a-jwt"}, id="bad-bearer"),
    pytest.param({"Authorization": "Basic eA=="}, id="basic"),
]


def _refused_without_writes(
    client: TestClient,
    headers: dict[str, str],
    path: str,
    body: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth.delegation import Delegated

    def _no_mint(*args: Any, **kwargs: Any) -> str:
        pytest.fail("an invalid supplied credential reached token minting")

    monkeypatch.setattr(Delegated, "mint", _no_mint)
    response = client.post(path, json=body, headers=headers)
    assert response.status_code == 401, response.text
    assert response.json()["detail"]["code"] == "AUTH_INVALID"
    store = client.app.state.token_store
    assert store.writes == []
    assert store.rows == {} and store.revocations == []


def _listed(client: TestClient, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    r = client.get("/v1/me/service_accounts", headers=headers)
    assert r.status_code == 200, r.text
    return {row["name"]: row for row in r.json()["rows"]}


def _revoke_and_check(client: TestClient, headers: dict[str, str], name: str) -> None:
    r = client.post("/v1/me/service_accounts.revoke", json={"name": name}, headers=headers)
    assert r.status_code == 200, r.text
    assert _listed(client, headers)[name]["revoked_at"] is not None


def _token_mint(client: TestClient, headers: dict[str, str], org: str) -> None:
    body = {"name": "ci-bot", "org": org, "namespaces": ["home"], "roles": ["viewer"]}
    r = client.post("/v1/admin/token.mint", json=body, headers=headers)
    assert r.status_code == 200, r.text


def _mint_default_token(client: TestClient, headers: dict[str, str]) -> str:
    r = client.post("/v1/me/service_accounts.create", json={}, headers=headers)
    assert r.status_code == 200, r.text
    [name] = _listed(client, headers)
    assert name == r.json()["name"] and name.startswith("token-")
    return name


@pytest.mark.parametrize("headers", AUTH_HEADERS)
def test_a_token_minted_by_token_mint_is_listed_and_revoked(
    client: TestClient, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    if headers:
        _refused_without_writes(
            client,
            headers,
            "/v1/admin/token.mint",
            {
                "name": "ci-bot",
                "org": settings.self_signup_org,
                "namespaces": ["home"],
                "roles": ["viewer"],
            },
            monkeypatch,
        )
        return
    _token_mint(client, headers, settings.self_signup_org)
    assert _listed(client, headers)["ci-bot"]["created_by"] == "you"
    _revoke_and_check(client, headers, "ci-bot")


@pytest.mark.parametrize("headers", AUTH_HEADERS)
def test_the_single_user_mints_on_the_namespace_it_administers(
    client: TestClient, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Tokens page's default, the default namespace first and then `*`: the
    single user holds the bootstrap's admin grant there, as `you` in
    `self_signup_org`, and that grant is the one the mint reads."""
    from server.auth import authz

    org = settings.self_signup_org
    ns = settings.default_namespace
    body = {"name": "laptop", "namespaces": [ns, "*"], "ttl_days": 90}
    if headers:
        _refused_without_writes(
            client, headers, "/v1/me/service_accounts.create", body, monkeypatch
        )
        return

    async def _bootstrap_grant(o: str, n: str, subject: str) -> Role | None:
        return Role.ADMIN if (o, n, subject) == (org, ns, "you") else None

    monkeypatch.setattr(authz, "grant_role_for", _bootstrap_grant)
    r = client.post("/v1/me/service_accounts.create", json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["org"] == org
    assert r.json()["namespaces"] == [ns, "*"]
    assert _listed(client, headers)["laptop"]["created_by"] == "you"


def test_a_token_the_old_owner_made_is_listed_and_revoked_by_name(client: TestClient) -> None:
    """A token saved under the previous auth-off owner, `dev` in `default`, is off
    the Tokens list and reached by naming that subject and org."""
    old = {"subject": "dev", "org": "default"}
    r = client.post("/v1/me/service_accounts.create", json={"name": "old", **old})
    assert r.status_code == 200, r.text
    assert "old" not in _listed(client, {})
    rows = client.get("/v1/me/service_accounts", params=old).json()["rows"]
    assert [(row["name"], row["created_by"]) for row in rows] == [("old", "dev")]
    r = client.post("/v1/me/service_accounts.revoke", json={"name": "old", **old})
    assert r.status_code == 200, r.text
    rows = client.get("/v1/me/service_accounts", params=old).json()["rows"]
    assert rows[0]["revoked_at"] is not None


@pytest.mark.parametrize(
    ("subject", "reason"),
    [
        ("-", principals.SENTINEL_SUBJECT),
        ("everyone", principals.RESERVED_SUBJECT),
        ("group:eng", principals.RESERVED_SUBJECT),
        (" dev ", principals.BLANK_SUBJECT),
    ],
    ids=["sentinel", "everyone", "group", "padded"],
)
def test_with_auth_off_the_mint_refuses_an_owner_the_subject_rule_refuses(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, subject: str, reason: str
) -> None:
    """Fails when `service_accounts.create` signs or saves a token for a request `subject`
    no token carries, or when the list and revoke routes do not reach a row saved under
    such an owner: the mint answers 422 with the subject rule's reason and saves nothing."""
    from server.auth.delegation import Delegated

    def _no_mint(*args: Any, **kwargs: Any) -> str:
        pytest.fail("a refused owner reached token minting")

    store = client.app.state.token_store
    owner = {"subject": subject, "org": "default"}
    with monkeypatch.context() as unsigned:
        unsigned.setattr(Delegated, "mint", _no_mint)
        r = client.post("/v1/me/service_accounts.create", json={"name": "ci", **owner})
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "VALIDATION_FAILED", "message": reason}
    assert store.writes == [] and store.rows == {}
    # The name is not taken: a named owner mints under it.
    named = {"name": "ci", "subject": "dev", "org": "default"}
    r = client.post("/v1/me/service_accounts.create", json=named)
    assert r.status_code == 200, r.text
    # A row saved under such an owner is listed and revoked by naming that owner.
    store.rows[("default", "ci")]["created_by"] = subject
    rows = client.get("/v1/me/service_accounts", params=owner).json()["rows"]
    assert [(row["name"], row["created_by"]) for row in rows] == [("ci", subject)]
    r = client.post("/v1/me/service_accounts.revoke", json={"name": "ci", **owner})
    assert r.status_code == 200, r.text
    rows = client.get("/v1/me/service_accounts", params=owner).json()["rows"]
    assert rows[0]["revoked_at"] is not None


@pytest.mark.parametrize("headers", AUTH_HEADERS)
def test_a_token_made_without_a_name_is_listed_and_revoked(
    client: TestClient, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    if headers:
        _refused_without_writes(client, headers, "/v1/me/service_accounts.create", {}, monkeypatch)
        return
    _revoke_and_check(client, headers, _mint_default_token(client, headers))


def test_a_wildcard_token_names_the_default_namespace(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A `*` token with auth off writes to the default namespace, not alice's `home`.
    monkeypatch.setattr(settings, "default_namespace", "shared-dev")
    r = client.post("/v1/me/service_accounts.create", json={}, headers=_alice())
    assert r.status_code == 200, r.text
    assert r.json()["saves_to"] == "shared-dev"


def test_a_wildcard_token_with_auth_off_outside_single_user_names_the_personal_namespace(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only single-user writes to the default namespace; MCP falls back to personal-<sub>.
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "trust-network")
    monkeypatch.setattr(settings, "default_namespace", "shared-dev")
    r = client.post("/v1/me/service_accounts.create", json={}, headers=_alice())
    assert r.status_code == 200, r.text
    assert r.json()["saves_to"] == "personal-alice"


def test_a_wildcard_token_from_a_wildcard_bearer_names_the_personal_namespace(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "default_namespace", "shared-dev")
    token = mint_token(
        subject="alice", org="acme", namespaces=["*"], roles=["writer"], ttl_seconds=300
    )
    headers = {"Authorization": f"Bearer {token}"}
    r = client.post("/v1/me/service_accounts.create", json={}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["saves_to"] == "personal-alice"


def test_a_wildcard_token_names_where_its_unaddressed_calls_land(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Alice's saved pick in the namespace picker is a team she writes: MCP lands there, so the
    # page says so.
    from server.auth import aliases
    from server.identity.app import caller_defaults

    async def _saved(org: str, subject: str, **_: Any) -> str:
        return "team-x" if subject == "alice" else ""

    async def _own(org: str, subject: str, **_: Any) -> list[str]:
        return [subject]

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "trust-network")
    monkeypatch.setattr(caller_defaults, "saved_default", _saved)
    monkeypatch.setattr(aliases, "subject_aliases", _own)
    r = client.post("/v1/me/service_accounts.create", json={}, headers=_alice())
    assert r.status_code == 200, r.text
    assert r.json()["saves_to"] == "team-x"


def test_a_bearers_token_mint_token_is_its_own_and_revoked_by_it(client: TestClient) -> None:
    _token_mint(client, _alice(), "acme")
    assert _listed(client, _alice())["ci-bot"]["created_by"] == "alice"
    assert _listed(client, {}) == {}
    _revoke_and_check(client, _alice(), "ci-bot")


def test_a_bearers_unnamed_token_is_its_own_and_revoked_by_it(client: TestClient) -> None:
    name = _mint_default_token(client, _alice())
    assert _listed(client, _alice())[name]["created_by"] == "alice"
    assert _listed(client, _alice())[name]["yours"] is True
    assert _listed(client, {}) == {}
    _revoke_and_check(client, _alice(), name)


def test_a_token_is_listed_and_revoked_under_another_spelling_of_its_maker(
    client: TestClient,
) -> None:
    name = _mint_default_token(client, _alice())
    email = mint_token(
        subject="alice@acme.dev", org="acme", namespaces=["home"], roles=["writer"], ttl_seconds=300
    )
    as_email = {"Authorization": f"Bearer {email}"}
    assert _listed(client, as_email)[name]["yours"] is True
    _revoke_and_check(client, as_email, name)


def test_a_token_is_its_makers_whatever_the_case_of_the_spelling(client: TestClient) -> None:
    upper = mint_token(
        subject="Alice", org="acme", namespaces=["home"], roles=["writer"], ttl_seconds=300
    )
    name = _mint_default_token(client, {"Authorization": f"Bearer {upper}"})
    assert _listed(client, _alice())[name]["yours"] is True
    _revoke_and_check(client, _alice(), name)


def _create(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    return client.post(
        "/v1/me/service_accounts.create", json={"name": "agent", **body}, headers=headers
    )


def test_a_bearer_names_the_owner_but_does_not_cap_the_token(client: TestClient) -> None:
    # Alice's bearer lives 300 s and holds `home` only; with auth off it names
    # the owner and nothing else. (A per-namespace token never names "*".)
    r = _create(client, _alice(), namespaces=["home", "team"], ttl_days=90)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["org"] == "acme"
    assert out["namespaces"] == ["home", "team"]
    lifetime = datetime.fromisoformat(out["expires_at"]) - datetime.fromisoformat(out["created_at"])
    assert lifetime == timedelta(days=90)
    assert _listed(client, _alice())["agent"]["created_by"] == "alice"


def test_an_unavailable_revocation_list_answers_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import bearer
    from server.auth import jwt as jwt_mod

    def _unavailable(token: str) -> Any:
        raise jwt_mod.RevocationUnavailable("revocation list not loaded")

    monkeypatch.setattr(jwt_mod, "verify_token", _unavailable)
    monkeypatch.setattr(bearer, "authenticate_token", AsyncMock(side_effect=_unavailable))
    r = _create(client, _alice(), namespaces=["home"])
    assert r.status_code == 503, r.text
    assert r.headers["Retry-After"] == "5"
    assert r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"


def test_a_bearer_cannot_mint_into_another_org(client: TestClient) -> None:
    body = {"name": "ci-bot", "org": "default", "namespaces": ["home"], "roles": ["viewer"]}
    r = client.post("/v1/admin/token.mint", json=body, headers=_alice())
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"


def test_the_retired_subject_does_not_name_the_owner(client: TestClient) -> None:
    body = {
        "name": "ci-bot",
        "org": "acme",
        "subject": "bob",
        "namespaces": ["home"],
        "roles": ["viewer"],
    }
    r = client.post("/v1/admin/token.mint", json=body)
    assert r.status_code == 200, r.text
    assert "subject" in r.json()["ignored_args"]
    rows = client.get("/v1/me/service_accounts", params={"org": "acme"}).json()["rows"]
    assert [(row["name"], row["created_by"]) for row in rows] == [("ci-bot", "you")]


def test_with_auth_off_the_token_carries_the_namespaces_and_roles_as_sent(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import jwt as jwt_mod

    claims: dict[str, Any] = {}
    monkeypatch.setattr(jwt_mod, "mint_token", lambda **kw: claims.update(kw) or "jwt")
    namespaces, roles = ["home", "home", "team", "home"], ["viewer", "writer", "viewer"]
    body = {"name": "ci-bot", "org": "acme", "namespaces": namespaces, "roles": roles}
    r = client.post("/v1/admin/token.mint", json=body)
    assert r.status_code == 200, r.text
    # A repeated name included: with auth off nothing is delegated, so nothing folds them.
    assert (claims["namespaces"], claims["roles"]) == (namespaces, roles)
    assert (r.json()["namespaces"], r.json()["roles"]) == (namespaces, roles)


# Each list holds one entry that is a grant role only after trimming or case folding.
OTHER_SPELLINGS = [
    ["Writer"],
    ["WRITER"],
    [" writer "],
    ["writer\t"],
    ["ADMIN"],
    [" viewer "],
    ["admin", " Writer "],
    ["viewer", "WRITER"],
    # U+0131 upper-cases to I and lower-cases to itself.
    ["wr\u0131ter"],
]


def _role_refused_and_nothing_saved(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    roles: list[str],
    namespaces: list[str],
    headers: dict[str, str],
) -> None:
    from server.auth import grant_claims
    from server.auth import jwt as jwt_mod

    claims: dict[str, Any] = {}
    monkeypatch.setattr(jwt_mod, "mint_token", lambda **kw: claims.update(kw) or "jwt")
    # Each name the mint claims, recorded by the stand-in the claim is taken through.
    name_claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", name_claims.take)
    body = {"name": "ci-bot", "org": "acme", "namespaces": namespaces, "roles": roles}
    r = client.post("/v1/admin/token.mint", json=body, headers=headers)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert r.json()["detail"]["message"].startswith("unknown role ")
    store = client.app.state.token_store
    # Refused before the name is claimed.
    assert name_claims.taken == []
    assert claims == {} and store.writes == [] and store.rows == {}
    # The name is not taken: the role as written mints under it, and claims it once.
    r = client.post("/v1/admin/token.mint", json={**body, "roles": ["writer"]}, headers=headers)
    assert r.status_code == 200, r.text
    assert claims["roles"] == ["writer"] and list(store.rows) == [("acme", "ci-bot")]
    assert len(name_claims.taken) == 1


@pytest.mark.parametrize("namespaces", [["home"], ["home", "*"]])
@pytest.mark.parametrize("roles", OTHER_SPELLINGS)
def test_with_auth_off_a_flat_role_in_another_spelling_is_refused_and_nothing_is_saved(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, roles: list[str], namespaces: list[str]
) -> None:
    """A role is `viewer`, `writer` or `admin` as written, for a list and beside `*`."""
    _role_refused_and_nothing_saved(client, monkeypatch, roles, namespaces, {})


@pytest.mark.parametrize("roles", [["WRITER"], [" writer "]])
def test_with_auth_off_a_bearer_does_not_change_how_a_role_is_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, roles: list[str]
) -> None:
    _role_refused_and_nothing_saved(client, monkeypatch, roles, ["home"], _alice())


@pytest.mark.parametrize("role", ["Writer", "WRITER", " writer "])
@pytest.mark.parametrize("per_entry", [False, True], ids=["top-level", "per-entry"])
@pytest.mark.parametrize(
    "route", ["service_accounts-auth-off", "service_accounts-auth-on", "personal_tokens-auth-on"]
)
def test_the_callers_own_mint_routes_refuse_a_role_in_another_spelling(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str, per_entry: bool, role: str
) -> None:
    """The three mint routes read a role name by one rule: as written."""
    path, headers = "/v1/me/service_accounts.create", {}
    if route.endswith("auth-on"):
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "identity_provider", "")
        assert settings.auth_actually_required()
        headers = _alice()
    if route.startswith("personal_tokens"):
        path, headers = "/v1/me/personal_tokens.create", _alice_session()
    body: dict[str, Any] = {"name": "agent", "namespaces": ["home"], "role": role}
    message = "role must be viewer | writer | admin"
    if per_entry:
        body = {"name": "agent", "namespaces": [{"namespace": "home", "role": role}]}
        message = "role for home must be viewer | writer | admin"
    r = client.post(path, json=body, headers=headers)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "VALIDATION_FAILED", "message": message}
    store = client.app.state.token_store
    assert store.writes == [] and store.rows == {}


@pytest.mark.parametrize(
    "route", ["token.mint-auth-off", "service_accounts-auth-off", "personal_tokens-auth-on"]
)
def test_a_mint_route_signs_a_named_subject_for_a_token_named_with_a_hyphen(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Fails when a mint route signs the subject `-`, which stands for no caller, or
    refuses the name `-`: a token's subject is `sa:<name>-<hash>`, which verifies."""
    from server.auth.jwt import verify_token

    path, headers = "/v1/me/service_accounts.create", {}
    body: dict[str, Any] = {"name": "-", "namespaces": ["home"]}
    if route.startswith("token.mint"):
        path, body = "/v1/admin/token.mint", {**body, "org": "acme", "roles": ["viewer"]}
    if route.startswith("personal_tokens"):
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "identity_provider", "")
        assert settings.auth_actually_required()
        path, headers = "/v1/me/personal_tokens.create", _alice_session()
    r = client.post(path, json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "-"
    subject = verify_token(r.json()["token"]).subject
    assert re.fullmatch(r"sa:--[0-9a-f]{6}", subject), subject


CALLER_ROUTES = ["service_accounts-auth-off", "service_accounts-auth-on", "personal_tokens-auth-on"]


def _caller_route(monkeypatch: pytest.MonkeyPatch, route: str) -> tuple[str, dict[str, str]]:
    """The path and the headers of one of the caller's own mint routes, with auth as
    `route` names it."""
    path, headers = "/v1/me/service_accounts.create", {}
    if route.endswith("auth-on"):
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "identity_provider", "")
        assert settings.auth_actually_required()
        headers = _alice()
    if route.startswith("personal_tokens"):
        path, headers = "/v1/me/personal_tokens.create", _alice_session()
    return path, headers


def _refused_and_nothing_saved(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    headers: dict[str, str],
    namespaces: list[Any],
    message: str,
) -> None:
    """A caller route answers 422 with `message` for `namespaces`, signs nothing and
    saves nothing; the name is then free for a list that names its namespace as written."""
    from server.auth.delegation import Delegated

    def _no_mint(*args: Any, **kwargs: Any) -> str:
        pytest.fail("a refused list reached token minting")

    store = client.app.state.token_store
    with monkeypatch.context() as unsigned:
        unsigned.setattr(Delegated, "mint", _no_mint)
        r = client.post(path, json={"name": "agent", "namespaces": namespaces}, headers=headers)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "VALIDATION_FAILED", "message": message}
    assert store.writes == [] and store.rows == {}
    r = client.post(path, json={"name": "agent", "namespaces": ["home"]}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["namespaces"] == ["home"]


@pytest.mark.parametrize(
    "namespaces",
    [
        ["home", ""],
        ["home", "   "],
        [" home "],
        ["home", {"namespace": "", "role": "nope"}],
        ["home", {"namespace": "", "role": "WRITER"}],
        ["home", {"namespace": None, "role": "nope"}],
        ["home", {"role": "nope"}],
        ["home", {"namespace": "-", "role": "viewer"}],
        ["home", "-"],
    ],
    ids=[
        "empty",
        "blank",
        "padded",
        "empty-unknown-role",
        "empty-role-in-another-case",
        "null-unknown-role",
        "missing-unknown-role",
        "sentinel-with-a-role",
        "sentinel",
    ],
)
@pytest.mark.parametrize("route", CALLER_ROUTES)
def test_a_caller_route_refuses_an_entry_that_names_no_namespace_whatever_its_role(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str, namespaces: list[Any]
) -> None:
    """Fails when a caller's mint route signs or saves a token for a list with an entry
    that is empty, blank, padded with white space or `-`, reads that entry's role before
    its name, or repeats the entry in its refusal."""
    path, headers = _caller_route(monkeypatch, route)
    _refused_and_nothing_saved(
        client, monkeypatch, path, headers, namespaces, naming.NO_NAMESPACE_NAMED
    )


@pytest.mark.parametrize(
    "namespaces",
    [["home", 7], ["home", ["a"]], ["home", True], ["home", None], ["home", {"namespace": 7}]],
    ids=["number", "list", "boolean", "null", "object-naming-a-number"],
)
@pytest.mark.parametrize("route", CALLER_ROUTES)
def test_a_caller_route_refuses_an_entry_that_is_neither_a_name_nor_an_object(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str, namespaces: list[Any]
) -> None:
    """Fails when a caller's mint route reads the text of a number, a list, a boolean or
    a null as a namespace name."""
    from server.identity.app import me_service_accounts

    path, headers = _caller_route(monkeypatch, route)
    _refused_and_nothing_saved(
        client, monkeypatch, path, headers, namespaces, me_service_accounts.ENTRY_SHAPE
    )


@pytest.mark.parametrize("route", CALLER_ROUTES)
def test_a_caller_route_refuses_a_list_past_the_maximum_before_any_grant_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Fails when a caller's mint route reads a grant, signs or saves for a `namespaces`
    list of more entries than `MINT_NAMESPACES_MAX`, or refuses a list at the maximum."""
    from server.auth import authz

    real, reads = authz.grant_role_for, []

    async def _counted(org: str, namespace: str, subject: str) -> Role | None:
        reads.append(namespace)
        return await real(org, namespace, subject)

    monkeypatch.setattr(authz, "grant_role_for", _counted)
    path, headers = _caller_route(monkeypatch, route)
    named = [f"team-{index:03d}" for index in range(naming.MINT_NAMESPACES_MAX + 1)]
    store = client.app.state.token_store
    r = client.post(path, json={"name": "agent", "namespaces": named}, headers=headers)
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "code": "VALIDATION_FAILED",
        "message": f"namespaces holds at most {naming.MINT_NAMESPACES_MAX} entries",
    }
    assert reads == [] and store.writes == [] and store.rows == {}
    at_most = named[: naming.MINT_NAMESPACES_MAX]
    r = client.post(path, json={"name": "agent", "namespaces": at_most}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["namespaces"] == at_most
    if route.endswith("auth-on"):
        # One read a name: the stand-in is the function the route reads its grants with.
        assert sorted(reads) == at_most


@pytest.mark.parametrize(
    "named",
    [
        {"namespaces": ["home", ""]},
        {"namespaces": ["home", "  "]},
        {"namespaces": [""]},
        {"namespaces": [" home "]},
        {"namespaces": ["-"]},
        {"ns_roles": {"": "admin"}},
        {"ns_roles": {" ": "admin", "home": "writer"}},
    ],
    ids=["empty", "blank", "only-empty", "padded", "sentinel", "empty-key", "blank-key"],
)
def test_with_auth_off_token_mint_refuses_an_entry_that_names_no_namespace(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, named: dict[str, Any]
) -> None:
    """Fails when `token.mint` with auth off signs or saves a token for an entry of
    `namespaces` or a key of `ns_roles` that is empty, blank, padded with white space
    or `-`, or repeats the entry in its refusal."""
    from server.auth import jwt as jwt_mod

    claims: dict[str, Any] = {}
    monkeypatch.setattr(jwt_mod, "mint_token", lambda **kw: claims.update(kw) or "jwt")
    token = {"name": "ci-bot", "org": "acme"}
    r = client.post("/v1/admin/token.mint", json={**token, **named})
    assert r.status_code == 422, r.text
    # This app answers a refused body in the framework's form, where an error carries
    # its input: the type, the place and the text are what the rule writes.
    assert [(error["type"], error["loc"], error["msg"]) for error in r.json()["detail"]] == [
        ("value_error", ["body"], f"Value error, {naming.NO_NAMESPACE_NAMED}")
    ]
    store = client.app.state.token_store
    assert claims == {} and store.writes == [] and store.rows == {}
    # The name is not taken: a namespace as written mints under it.
    r = client.post("/v1/admin/token.mint", json={**token, "namespaces": ["home"]})
    assert r.status_code == 200, r.text
    assert claims["namespaces"] == ["home"] and list(store.rows) == [("acme", "ci-bot")]


def _identities(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each identity a mint builds from its claims, recorded by a stand-in that answers
    the real method."""
    from server.auth.delegation import Delegated

    real, built = Delegated.as_auth, []

    def as_auth(self: Delegated, subject: str) -> Any:
        built.append(subject)
        return real(self, subject)

    monkeypatch.setattr(Delegated, "as_auth", as_auth)
    return built


@pytest.mark.parametrize("role", ["writer", "viewer"])
@pytest.mark.parametrize(
    "route",
    [
        "token.mint-auth-off",
        "token.mint-auth-off-ns_roles",
        "service_accounts-auth-off",
        "service_accounts-auth-on",
        "personal_tokens-auth-on",
    ],
)
def test_the_saves_to_work_of_a_mint_route_does_not_grow_with_its_namespaces(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str, role: str
) -> None:
    from server.identity.app import namespace_kinds

    # The first mint reads the namespace kinds while the store holds no row, and the
    # second is answered from that read: the store stands in for the token list alone.
    namespace_kinds.reset_cache()
    path, headers = "/v1/me/service_accounts.create", {}
    if route.endswith("auth-on"):
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "identity_provider", "")
        assert settings.auth_actually_required()
        headers = _alice()
    if route.startswith("personal_tokens"):
        path, headers = "/v1/me/personal_tokens.create", _alice_session()
    by_token_mint = route.startswith("token.mint")
    if by_token_mint:
        path = "/v1/admin/token.mint"
    named = [f"team-{i:02d}" for i in range(20)]
    built = _identities(monkeypatch)
    store = client.app.state.token_store

    def identities_of_a_mint(namespaces: list[str]) -> int:
        built.clear()
        body: dict[str, Any] = {"name": f"t-{len(namespaces)}"}
        if route.endswith("ns_roles"):
            # A per-namespace token: the map names the namespaces and the role on each.
            body.update({"org": "acme", "ns_roles": dict.fromkeys(namespaces, role)})
        elif by_token_mint:
            body.update({"org": "acme", "namespaces": namespaces, "roles": [role]})
        else:
            body.update({"namespaces": namespaces, "role": role})
        r = client.post(path, json=body, headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["namespaces"] == namespaces
        # The first namespace the token may write; none for one that only reads.
        saved = store.rows[(r.json()["org"], body["name"])]
        assert saved["saves_to"] == (named[0] if role == "writer" else "")
        return len(built)

    one_namespace = identities_of_a_mint(named[:1])
    # The check's identity and the answer's. Above zero: the stand-in is the method the
    # request builds its identities with.
    assert 0 < one_namespace <= 2
    assert identities_of_a_mint(named) == one_namespace


def test_auth_on_still_delegates_from_the_bearer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    assert settings.auth_actually_required()
    r = _create(client, _alice(), namespaces=["home"], ttl_days=90)
    assert r.status_code == 200, r.text
    out = r.json()
    lifetime = datetime.fromisoformat(out["expires_at"]) - datetime.fromisoformat(out["created_at"])
    assert lifetime <= timedelta(seconds=300)
    body = {"name": "ci-bot", "org": "acme", "namespaces": ["home"], "roles": ["viewer"]}
    assert client.post("/v1/admin/token.mint", json=body, headers=_alice()).status_code == 403
    assert client.post("/v1/admin/token.mint", json=body).status_code == 401
