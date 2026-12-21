"""`POST /v1/admin/token.mint`: an org admin mints inside its own org, and the
token is delegated from the caller's (`server.auth.delegation`): every named
namespace needs the caller's live grant at or above the role asked for there,
org-wide roles are never minted, every mint leaves a `token.minted` audit row,
and the token is saved to the caller's token list under its own `sa:` subject."""

from __future__ import annotations

import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.jwt import mint_token
from server.core.naming import MINT_NAMESPACES_MAX, NO_NAMESPACE_NAMED
from server.identity.app import me_callers, token_grants
from server.memory.domain.trust import actor_for
from server.operations.base import Role
from server.settings import settings
from tests.unit.claims_fake import MemoryClaims

ORG, PRIV = "clickhouse", "code-example-private"


def _bearer(roles: list[str], org: str = ORG, subject: str = "ops@x", ns=("*",)) -> dict:
    tok = mint_token(
        subject=subject,
        org=org,
        namespaces=list(ns),
        roles=roles,
        ttl_seconds=300,
        is_service_account=False,
    )
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_required", True)
    from server.auth import jwt as jwt_mod
    from server.insights.app import admin_routes as admin_mod

    monkeypatch.setattr(jwt_mod, "mint_token", lambda **kw: "jwt-minted")
    rows: list = []

    async def _emit(event_type, **kw):
        rows.append((event_type, kw))
        return "h"

    monkeypatch.setattr(admin_mod.audit, "emit", _emit)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({PRIV}))
    grants: dict = {(ORG, "clickgap-public", "ops@x"): Role.ADMIN}

    async def _grant(org, ns, subject):
        return grants.get((org, ns, subject))

    monkeypatch.setattr(authz, "grant_role_for", _grant)

    async def _role_on(org, ns, subject):
        role = grants.get((org, ns, subject))
        return role.name.lower() if role else None

    monkeypatch.setattr(me_callers, "caller_role_on", _role_on)
    saved: list = []

    class _CH:
        async def query_one(self, sql, params=None):
            if "max(version)" in sql:  # a new token's version, past its name's rows
                return {"v": time.time_ns()}
            return next(
                (
                    {"created_by": r["created_by"], "live": r.get("revoked_at") is None}
                    for r in saved
                    if r["name"] == params["name"]
                ),
                None,
            )

        async def query_all(self, sql, params=None):
            return [{"namespace": "code-repo", "kind": "code"}] if "kind" in sql else []

        async def insert(self, table, rows, **kw):
            assert table == "loom.service_accounts"
            saved.extend(rows)

    restricted: dict = {}

    async def _grant_restricted(org, sa_subject, creator, ns_roles, **_k):
        restricted.update(ns_roles)
        return []

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(token_grants, "grant_restricted_to_token", _grant_restricted)
    app = FastAPI()
    app.include_router(admin_mod.org_admin_router)
    c = TestClient(app)
    c.grants = grants  # type: ignore[attr-defined]
    c.audit_rows = rows  # type: ignore[attr-defined]
    c.saved = saved  # type: ignore[attr-defined]
    c.restricted = restricted  # type: ignore[attr-defined]
    yield c
    nc.reset()


def _mint(client: TestClient, headers, namespaces, roles=None, name=None, saves_to=None):
    # A name is one live token's; each mint here takes a fresh one.
    body = {"name": name or f"t-{uuid.uuid4().hex[:8]}", "org": ORG, "namespaces": namespaces}
    if roles is not None:
        body["roles"] = roles
    if saves_to is not None:
        body["saves_to"] = saves_to
    return client.post("/v1/admin/token.mint", json=body, headers=headers)


def test_a_namespace_the_caller_holds_mints(client) -> None:
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"])
    assert r.status_code == 200 and r.json()["token"] == "jwt-minted"
    assert r.json()["ttl_seconds"] <= 300  # never outlives the caller's token
    assert [e for e, _ in client.audit_rows] == ["token.minted"]


def test_a_namespace_the_caller_holds_no_grant_on_is_refused(client) -> None:
    r = _mint(client, _bearer(["org_admin"]), ["someone-elses"])
    assert r.status_code == 403 and "someone-elses" in r.json()["detail"]["message"]
    assert client.audit_rows == []


def test_restricted_namespace_needs_the_callers_grant_at_the_role(client) -> None:
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public", PRIV])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    client.grants[(ORG, PRIV, "ops@x")] = Role.VIEWER
    assert _mint(client, _bearer(["org_admin"]), [PRIV], roles=["writer"]).status_code == 403
    assert _mint(client, _bearer(["org_admin"]), [PRIV], roles=["viewer"]).status_code == 200


def test_a_mint_onto_a_restricted_namespace_writes_the_access_audit_row(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _grant_restricted(org, sa_subject, creator, ns_roles, **_k):
        return [ns for ns in ns_roles if ns == PRIV]

    monkeypatch.setattr(token_grants, "grant_restricted_to_token", _grant_restricted)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    refused = _mint(client, _bearer(["org_admin"]), [PRIV], roles=["viewer"])
    assert refused.status_code == 403 and client.audit_rows == []  # no grant: no row
    client.grants[(ORG, PRIV, "ops@x")] = Role.VIEWER
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public", PRIV], roles=["viewer"])
    assert r.status_code == 200, r.text
    rows = [kw for e, kw in client.audit_rows if e == "namespace.restricted_access"]
    assert [(kw["namespace"], kw["subject"]["op"]) for kw in rows] == [(PRIV, "admin.token.mint")]
    assert rows[0]["subject"]["granted_to"] == r.json()["subject"]
    assert rows[0]["actor"] == actor_for("ops@x", is_service_account=False)


def test_a_restricted_namespace_beside_star_is_granted_at_the_callers_own_role(client) -> None:
    # An org admin who only views PRIV: the default writer is refused there, and a
    # viewer token's own grant on it is viewer.
    client.grants[(ORG, PRIV, "ops@x")] = Role.VIEWER
    named = ["clickgap-public", "*", PRIV]
    assert _mint(client, _bearer(["org_admin"]), named).status_code == 403
    r = _mint(client, _bearer(["org_admin"]), named, roles=["viewer"])
    assert r.status_code == 200, r.text
    assert client.restricted == {PRIV: "viewer"}


def test_other_org_is_refused_and_a_platform_admin_mints_only_in_its_own(client) -> None:
    assert _mint(client, _bearer(["org_admin"], org="acme"), ["clickgap-public"]).status_code == 403
    # a platform admin passes the gate for any org, but a child never changes org
    assert (
        _mint(client, _bearer(["platform_admin"], org="acme"), ["clickgap-public"]).status_code
        == 403
    )
    assert _mint(client, _bearer(["platform_admin"], org="*"), ["clickgap-public"]).status_code == (
        200
    )


def test_a_namespace_admin_cannot_reach_token_mint(client) -> None:
    assert _mint(client, _bearer(["admin"]), ["clickgap-public"]).status_code == 403


def test_wildcard_from_a_flat_caller_mints_a_dynamic_token(client) -> None:
    # a `*` child reads only where the caller holds a grant, rechecked per request
    assert _mint(client, _bearer(["org_admin"]), ["*"], roles=["viewer"]).status_code == 200


def test_ns_roles_mints_the_scoped_token_and_checks_each_namespace_on_its_own_role(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token that is admin on its own memory namespace and viewer on the
    restricted code namespace: each namespace is checked against its own
    role, not the flat max ("admin"), so the mint goes through."""
    from server.auth import jwt as jwt_mod

    seen: dict = {}

    def _mint_kw(**kw):
        seen.update(kw)
        return "jwt-scoped"

    monkeypatch.setattr(jwt_mod, "mint_token", _mint_kw)
    client.grants[(ORG, PRIV, "ops@x")] = Role.VIEWER
    client.grants[(ORG, "clickgap-private", "ops@x")] = Role.ADMIN
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={
            "name": "clickgap",
            "org": ORG,
            "ns_roles": {"clickgap-private": "admin", PRIV: "viewer"},
            "consumer": "clickgap",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token"] == "jwt-scoped" and body["consumer"] == "clickgap"
    assert body["ns_roles"] == {"clickgap-private": "admin", PRIV: "viewer"}
    assert body["namespaces"] == ["clickgap-private", PRIV]  # derived from the map, in order
    assert seen["ns_roles"] == {"clickgap-private": "admin", PRIV: "viewer"}
    assert seen["consumer"] == "clickgap" and seen["roles"] == []
    assert seen["creator"] == "ops@x" and len(seen["parents"]) == 1
    ((evt, kw),) = client.audit_rows
    assert evt == "token.minted" and kw["subject"]["ns_roles"][PRIV] == "viewer"


def test_ns_roles_asking_more_than_the_callers_grant_is_refused(client) -> None:
    client.grants[(ORG, PRIV, "ops@x")] = Role.VIEWER
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={"name": "clickgap", "org": ORG, "ns_roles": {PRIV: "writer"}},
    )
    assert r.status_code == 403 and "writer" in r.json()["detail"]["message"]


def test_ns_roles_values_are_validated_and_namespaces_are_required_somewhere(client) -> None:
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={"name": "s", "org": ORG, "ns_roles": {"n": "owner"}},
    )
    assert r.status_code == 422
    r = client.post(
        "/v1/admin/token.mint", headers=_bearer(["org_admin"]), json={"name": "s", "org": ORG}
    )
    assert r.status_code == 422


def test_flat_roles_mint_a_flat_token(client, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import jwt as jwt_mod

    seen: dict = {}
    monkeypatch.setattr(jwt_mod, "mint_token", lambda **kw: seen.update(kw) or "jwt-flat")
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={"name": "s", "org": ORG, "namespaces": ["clickgap-public"], "roles": ["writer"]},
    )
    assert r.status_code == 200 and r.json()["ns_roles"] is None and r.json()["consumer"] == ""
    assert seen["ns_roles"] is None and seen["consumer"] is None and seen["roles"] == ["writer"]


def test_org_wide_roles_are_never_minted(client) -> None:
    for caller in (["org_admin"], ["platform_admin"]):
        for roles in (["org_admin"], ["platform_admin"], ["viewer", "org_admin"]):
            r = _mint(client, _bearer(caller), ["clickgap-public"], roles=roles)
            assert r.status_code == 403, (caller, roles)
    assert _mint(
        client, _bearer(["org_admin"]), ["clickgap-public"], roles=["nope"]
    ).status_code == (422)
    assert _mint(
        client, _bearer(["org_admin"]), ["clickgap-public"], roles=["admin"]
    ).status_code == (200)


def test_a_narrow_caller_mints_inside_its_own_claim(client) -> None:
    """A delegated caller (its own token names only team-a) cannot widen to `*`:
    the wildcard becomes its own list, and another namespace is refused."""
    narrow = {
        "Authorization": "Bearer "
        + mint_token(
            subject="ops@x",
            org=ORG,
            namespaces=["clickgap-public"],
            roles=["org_admin"],
            ttl_seconds=300,
            is_service_account=False,
            creator="ops@x",
        )
    }
    client.grants[(ORG, "team-b", "ops@x")] = Role.ADMIN
    r = _mint(client, narrow, ["*"], roles=["viewer"])
    assert r.status_code == 200 and r.json()["namespaces"] == ["clickgap-public"]
    assert _mint(client, narrow, ["team-b"], roles=["viewer"]).status_code == 403


def test_namespaces_beside_ns_roles_are_asked_for_as_viewer(client) -> None:
    client.grants[(ORG, PRIV, "ops@x")] = Role.VIEWER
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={
            "name": "clickgap",
            "org": ORG,
            "namespaces": [PRIV],
            "ns_roles": {"clickgap-public": "admin"},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["ns_roles"] == {PRIV: "viewer", "clickgap-public": "admin"}


def _rank_reads(monkeypatch: pytest.MonkeyPatch) -> list:
    """Each role the mint ranks, recorded by a stand-in that answers the real function."""
    real, ranked = authz.grant_rank, []
    monkeypatch.setattr(authz, "grant_rank", lambda role: ranked.append(role) or real(role))
    return ranked


def _claims(monkeypatch: pytest.MonkeyPatch) -> dict:
    """The claims the mint hands to `mint_token`."""
    from server.auth import jwt as jwt_mod

    seen: dict = {}
    monkeypatch.setattr(jwt_mod, "mint_token", lambda **kw: seen.update(kw) or "jwt")
    return seen


def _name_claims(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each name the mint claims, recorded by the stand-in the claim is taken through."""
    from server.auth import grant_claims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    return claims.taken


def test_the_role_work_of_a_mint_does_not_grow_with_its_namespaces(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.grants[(ORG, "team-b", "ops@x")] = Role.ADMIN
    ranked = _rank_reads(monkeypatch)
    roles = ["viewer", "writer", "viewer"]
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"], roles=roles)
    assert r.status_code == 200, r.text
    one_namespace = len(ranked)
    ranked.clear()
    named = [*["clickgap-public", "team-b"] * 20, "clickgap-public"]
    r = _mint(client, _bearer(["org_admin"]), named, roles=roles)
    assert r.status_code == 200, r.text
    # At most two rankings a role. Above zero: the stand-in is the function the request
    # ranks its roles with.
    assert 0 < one_namespace <= 2 * len(roles)
    assert len(ranked) == one_namespace


def _identities(monkeypatch: pytest.MonkeyPatch) -> list:
    """Each identity a mint builds from its claims, recorded by a stand-in that answers
    the real method."""
    from server.auth.delegation import Delegated

    real, built = Delegated.as_auth, []
    monkeypatch.setattr(
        Delegated, "as_auth", lambda self, subject: built.append(subject) or real(self, subject)
    )
    return built


@pytest.mark.parametrize("role", ["writer", "viewer"])
@pytest.mark.parametrize("scoped", [False, True], ids=["flat", "ns_roles"])
def test_the_saves_to_work_of_a_mint_does_not_grow_with_its_namespaces(
    client, monkeypatch: pytest.MonkeyPatch, scoped: bool, role: str
) -> None:
    from server.identity.app import namespace_kinds

    namespace_kinds.reset_cache()
    named = [f"team-{i:02d}" for i in range(20)]
    client.grants.update({(ORG, ns, "ops@x"): Role.ADMIN for ns in named})
    built = _identities(monkeypatch)

    def identities_of_a_mint(namespaces: list[str]) -> int:
        built.clear()
        body: dict = {"name": f"t-{len(namespaces)}", "org": ORG}
        if scoped:
            body["ns_roles"] = dict.fromkeys(namespaces, role)
        else:
            body.update(namespaces=namespaces, roles=[role])
        r = client.post("/v1/admin/token.mint", json=body, headers=_bearer(["org_admin"]))
        assert r.status_code == 200, r.text
        assert r.json()["namespaces"] == namespaces
        # The first namespace the token may write; none for one that only reads.
        assert r.json()["saves_to"] == (named[0] if role == "writer" else "")
        return len(built)

    one_namespace = identities_of_a_mint(named[:1])
    # The check's identity and the answer's. Above zero: the stand-in is the method the
    # request builds its identities with.
    assert 0 < one_namespace <= 2
    assert identities_of_a_mint(named) == one_namespace


def test_a_scoped_mint_reads_each_namespaces_own_role_and_ranks_no_flat_role(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.grants[(ORG, "team-b", "ops@x")] = Role.ADMIN
    client.grants[(ORG, "team-c", "ops@x")] = Role.ADMIN
    ranked = _rank_reads(monkeypatch)
    claims = _claims(monkeypatch)
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={
            "name": "scoped",
            "org": ORG,
            "namespaces": ["team-b", "clickgap-public", "team-b", "team-c"],
            "ns_roles": {"team-c": "admin"},
            "roles": ["viewer", "writer", "admin"],
        },
    )
    assert r.status_code == 200, r.text
    assert ranked == []
    # A namespace the map leaves out is asked for as viewer. One that `namespaces`
    # repeats, or that the map names too, is listed once, at its first mention.
    minted = {"team-b": "viewer", "clickgap-public": "viewer", "team-c": "admin"}
    for held in (claims, r.json()):
        assert held["ns_roles"] == minted
        assert list(held["ns_roles"]) == held["namespaces"] == list(minted)


def test_a_namespace_named_more_than_once_is_minted_once(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.grants[(ORG, "team-b", "ops@x")] = Role.ADMIN
    claims = _claims(monkeypatch)
    named = ["team-b", "clickgap-public", "team-b"]
    r = _mint(client, _bearer(["org_admin"]), named, roles=["viewer", "writer", "viewer"])
    assert r.status_code == 200, r.text
    ((_evt, kw),) = client.audit_rows
    # Listed once, at its first mention, and a flat token carries one role.
    for held in (claims, r.json(), client.saved[-1], kw["subject"]):
        assert held["namespaces"] == ["team-b", "clickgap-public"]
        assert held["roles"] == ["writer"]
    assert claims["ns_roles"] is None


def test_a_flat_request_with_no_roles_asks_for_viewer(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = _claims(monkeypatch)
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"], roles=[])
    assert r.status_code == 200, r.text
    assert r.json()["roles"] == claims["roles"] == ["viewer"]


def _grant_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each namespace whose grant the mint reads, recorded by a stand-in that answers
    the fixture's grants."""
    real, reads = authz.grant_role_for, []

    async def _read(org, ns, subject):
        reads.append(ns)
        return await real(org, ns, subject)

    monkeypatch.setattr(authz, "grant_role_for", _read)
    return reads


def _refused_body(client, body: dict) -> list[dict]:
    """The failed checks of a mint body that is refused."""
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={"name": "ci-bot", "org": ORG, **body},
    )
    assert r.status_code == 422, r.text
    return r.json()["detail"]


@pytest.mark.parametrize(
    "named",
    [
        {"namespaces": ["clickgap-public", ""]},
        {"namespaces": [" clickgap-public "]},
        {"namespaces": ["clickgap-public", "-"]},
        {"ns_roles": {"": "admin"}},
    ],
    ids=["empty", "padded", "sentinel", "empty-key"],
)
def test_an_entry_that_names_no_namespace_is_refused_before_any_grant_read(
    client, monkeypatch: pytest.MonkeyPatch, named: dict
) -> None:
    """Fails when `token.mint` reads a grant for an entry of `namespaces` or a key of
    `ns_roles` that is empty, padded with white space or `-`, or repeats the entry in
    its refusal: the body is refused with the list of failed checks."""
    reads = _grant_reads(monkeypatch)
    [error] = _refused_body(client, named)
    assert (error["type"], error["loc"]) == ("value_error", ["body"])
    assert error["msg"] == f"Value error, {NO_NAMESPACE_NAMED}"
    assert reads == [] and client.saved == [] and client.audit_rows == []
    # The name is not taken: the namespace as written mints under it, on one grant read.
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"], name="ci-bot")
    assert r.status_code == 200, r.text
    assert reads == ["clickgap-public"]


_TEAMS = [f"team-{index:03d}" for index in range(MINT_NAMESPACES_MAX + 100)]
_OVER = MINT_NAMESPACES_MAX + 1


@pytest.mark.parametrize(
    ("body", "place"),
    [
        ({"namespaces": _TEAMS[:_OVER]}, ["body", "namespaces"]),
        ({"ns_roles": dict.fromkeys(_TEAMS[:_OVER], "viewer")}, ["body", "ns_roles"]),
        # Each within its own maximum, and no name in both.
        (
            {"namespaces": _TEAMS[:300], "ns_roles": dict.fromkeys(_TEAMS[300:], "viewer")},
            ["body"],
        ),
        (
            {"namespaces": _TEAMS[:1], "roles": ["viewer", "writer", "admin", "viewer"]},
            ["body", "roles"],
        ),
    ],
    ids=["namespaces", "ns_roles", "both-together", "roles"],
)
def test_a_mint_past_a_maximum_is_refused_before_any_grant_read(
    client, monkeypatch: pytest.MonkeyPatch, body: dict, place: list
) -> None:
    """Fails when `token.mint` reads a grant, signs or saves for more names than
    `MINT_NAMESPACES_MAX` in `namespaces`, in `ns_roles` or in the two together, or for
    more `roles` entries than there are grant roles: each answers one `too_long`."""
    client.grants.update({(ORG, ns, "ops@x"): Role.ADMIN for ns in _TEAMS})
    reads = _grant_reads(monkeypatch)
    [error] = _refused_body(client, body)
    assert (error["type"], error["loc"]) == ("too_long", place)
    if place == ["body"]:
        assert error["msg"] == (
            f"namespaces and ns_roles should name at most {MINT_NAMESPACES_MAX} namespaces "
            f"together, not {len(_TEAMS)}"
        )
    assert reads == [] and client.saved == [] and client.audit_rows == []


@pytest.mark.parametrize(
    "body",
    [
        {"namespaces": _TEAMS[:MINT_NAMESPACES_MAX]},
        {"ns_roles": dict.fromkeys(_TEAMS[:MINT_NAMESPACES_MAX], "viewer")},
        # 200 names of the list are keys of the map as well: 500 names together.
        {"namespaces": _TEAMS[:300], "ns_roles": dict.fromkeys(_TEAMS[100:500], "viewer")},
    ],
    ids=["namespaces", "ns_roles", "both-together"],
)
def test_a_mint_at_the_maximum_reads_one_grant_a_name(
    client, monkeypatch: pytest.MonkeyPatch, body: dict
) -> None:
    """Fails when `token.mint` refuses `MINT_NAMESPACES_MAX` names, or counts a name
    that `namespaces` and `ns_roles` both hold twice toward the maximum."""
    client.grants.update({(ORG, ns, "ops@x"): Role.ADMIN for ns in _TEAMS})
    reads = _grant_reads(monkeypatch)
    r = client.post(
        "/v1/admin/token.mint",
        headers=_bearer(["org_admin"]),
        json={"name": "ci-bot", "org": ORG, **body},
    )
    assert r.status_code == 200, r.text
    assert r.json()["namespaces"] == _TEAMS[:MINT_NAMESPACES_MAX]
    assert sorted(reads) == _TEAMS[:MINT_NAMESPACES_MAX]


# Each `roles` list with the entry that is a grant role only after trimming or case folding.
OTHER_SPELLINGS = [
    (["Writer"], "Writer"),
    (["WRITER"], "WRITER"),
    ([" writer "], " writer "),
    (["writer\t"], "writer\t"),
    (["ADMIN"], "ADMIN"),
    ([" viewer "], " viewer "),
    (["admin", " Writer "], " Writer "),
    (["viewer", "WRITER"], "WRITER"),
    # The first refused entry decides the answer of a list.
    (["WRITER", "org_admin"], "WRITER"),
    # U+0131 upper-cases to I and lower-cases to itself.
    (["wr\u0131ter"], "wr\u0131ter"),
]


@pytest.mark.parametrize(("roles", "refused"), OTHER_SPELLINGS)
def test_a_flat_role_in_another_spelling_is_refused_and_nothing_is_saved(
    client, monkeypatch: pytest.MonkeyPatch, roles: list[str], refused: str
) -> None:
    """A role is `viewer`, `writer` or `admin` as written: one entry in another case or
    with white space around it refuses the request, whatever else the list holds."""
    claims, claimed = _claims(monkeypatch), _name_claims(monkeypatch)
    headers = _bearer(["org_admin"])
    r = _mint(client, headers, ["clickgap-public"], roles=roles, name="ci-bot")
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "code": "VALIDATION_FAILED",
        "message": f"unknown role {refused!r}: a role must be viewer | writer | admin",
    }
    # Refused before the name is claimed.
    assert claimed == []
    assert claims == {} and client.saved == [] and client.audit_rows == []
    # The name is not taken: the role as written mints under it, and claims it once.
    r = _mint(client, headers, ["clickgap-public"], roles=["writer"], name="ci-bot")
    assert r.status_code == 200, r.text
    assert claims["roles"] == r.json()["roles"] == ["writer"]
    assert len(claimed) == 1


@pytest.mark.parametrize(
    ("entry", "named"),
    [
        # An entry past 64 characters is named by its first 63 and the cut mark.
        pytest.param("w" * 5000, "w" * 63 + "…", id="long"),
        # A line break and a text direction mark are named by their escapes.
        pytest.param("admin\r\n\u202e", "admin\\r\\n\\u202e", id="control-characters"),
        pytest.param("\n" * 5000, "\\n" * 63 + "…", id="long-control-characters"),
    ],
)
def test_the_refusal_names_a_role_in_at_most_64_characters_and_no_raw_control_character(
    client, monkeypatch: pytest.MonkeyPatch, entry: str, named: str
) -> None:
    claims = _claims(monkeypatch)
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"], roles=[entry])
    assert r.status_code == 422, r.text
    message = r.json()["detail"]["message"]
    assert message == f"unknown role '{named}': a role must be viewer | writer | admin"
    assert message.isprintable()
    assert claims == {} and client.saved == [] and client.audit_rows == []


def test_a_refused_role_leaves_no_grant_on_a_restricted_namespace(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal comes before the grant a token gets on a restricted namespace."""
    client.grants[(ORG, PRIV, "ops@x")] = Role.WRITER
    claims = _claims(monkeypatch)
    headers = _bearer(["org_admin"])
    r = _mint(client, headers, [PRIV], roles=["WRITER"], name="ci-bot")
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert client.restricted == {}
    assert claims == {} and client.saved == [] and client.audit_rows == []
    # The role as written mints under the name, and the grant is the one it names.
    r = _mint(client, headers, [PRIV], roles=["writer"], name="ci-bot")
    assert r.status_code == 200, r.text
    assert client.restricted == {PRIV: "writer"}


@pytest.mark.parametrize("roles", [["WRITER"], [" writer "]])
def test_a_role_in_another_spelling_beside_ns_roles_is_refused(
    client, monkeypatch: pytest.MonkeyPatch, roles: list[str]
) -> None:
    """Every entry of `roles` is read, also in a body whose `ns_roles` names the roles."""
    claims = _claims(monkeypatch)
    headers = _bearer(["org_admin"])
    body = {"name": "scoped", "org": ORG, "ns_roles": {"clickgap-public": "admin"}}
    r = client.post("/v1/admin/token.mint", headers=headers, json={**body, "roles": roles})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert claims == {} and client.saved == [] and client.audit_rows == []
    r = client.post("/v1/admin/token.mint", headers=headers, json=body)
    assert r.status_code == 200, r.text
    assert claims["ns_roles"] == {"clickgap-public": "admin"} and claims["roles"] == []


@pytest.mark.parametrize(
    ("roles", "role"),
    [
        ([" org_admin "], "org_admin"),
        (["PLATFORM_ADMIN"], "platform_admin"),
        (["viewer", "Org_Admin"], "org_admin"),
        (["org_admin", "WRITER"], "org_admin"),
        # U+0131 upper-cases to I and lower-cases to itself.
        (["org_adm\u0131n"], "org_admin"),
    ],
)
def test_an_org_wide_role_in_any_spelling_is_never_minted(
    client, monkeypatch: pytest.MonkeyPatch, roles: list[str], role: str
) -> None:
    """The refusal names the role, whatever the spelling of the entry."""
    claims = _claims(monkeypatch)
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"], roles=roles)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert r.json()["detail"]["message"] == f"{role} is never delegated"
    assert claims == {} and client.saved == [] and client.audit_rows == []


def test_the_audit_row_records_what_was_granted_and_the_jti(client) -> None:
    r = _mint(client, _bearer(["org_admin"], ns=("clickgap-public",)), ["*"], roles=["admin"])
    assert r.status_code == 200, r.text
    ((_evt, kw),) = client.audit_rows
    audited = kw["subject"]
    assert audited["jti"] == r.json()["jti"]
    assert audited["namespaces"] == r.json()["namespaces"]
    assert audited["roles"] == r.json()["roles"]
    assert audited["ns_roles"] == r.json()["ns_roles"]


def test_the_token_is_saved_to_the_callers_list_under_its_own_subject(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import jwt as jwt_mod

    seen: dict = {}
    monkeypatch.setattr(jwt_mod, "mint_token", lambda **kw: seen.update(kw) or "jwt")
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"], name="clickgap")
    assert r.status_code == 200, r.text
    ((row,),) = [client.saved]
    assert row["name"] == "clickgap" and row["created_by"] == "ops@x"
    assert row["sa_subject"].startswith("sa:clickgap-") and row["expires_at"] is not None
    assert seen["subject"] == row["sa_subject"] == r.json()["subject"]
    assert r.json()["name"] == "clickgap" and r.json()["ignored_args"] == []
    # Listed, and so revoked, on its own: the name is now taken.
    assert _mint(client, _bearer(["org_admin"]), ["x"], name="clickgap").status_code == 409


def test_a_subject_or_service_account_flag_sent_is_named_and_not_read(client) -> None:
    body = {
        "name": "clickgap",
        "subject": "alice",
        "is_service_account": False,
        "org": ORG,
        "namespaces": ["clickgap-public"],
    }
    r = client.post("/v1/admin/token.mint", json=body, headers=_bearer(["org_admin"]))
    assert r.status_code == 200, r.text
    assert r.json()["ignored_args"] == ["is_service_account", "subject"]
    assert r.json()["subject"].startswith("sa:clickgap-")


def test_a_session_mints_what_was_asked_and_an_expiring_token_never_forever(client) -> None:
    session = {
        "Authorization": "Bearer "
        + mint_token(
            subject="ops@x",
            org=ORG,
            namespaces=["*"],
            roles=["org_admin"],
            ttl_seconds=3600,
            is_service_account=False,
            session_id="s1",
            first_party=True,
        )
    }
    body = {"name": "forever", "org": ORG, "namespaces": ["clickgap-public"], "ttl_seconds": 0}
    r = client.post("/v1/admin/token.mint", json=body, headers=session)
    assert r.status_code == 200 and r.json()["ttl_seconds"] is None
    body["name"] = "default"
    del body["ttl_seconds"]
    r = client.post("/v1/admin/token.mint", json=body, headers=session)
    assert r.json()["ttl_seconds"] == 90 * 86400
    body.update(name="expiring", ttl_seconds=0)
    r = client.post("/v1/admin/token.mint", json=body, headers=_bearer(["org_admin"]))
    assert r.status_code == 403


def test_a_mint_without_a_name_says_which_field_to_send(client) -> None:
    body = {"subject": "alice", "org": ORG, "namespaces": ["clickgap-public"]}
    r = client.post("/v1/admin/token.mint", json=body, headers=_bearer(["org_admin"]))
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "code": "VALIDATION_FAILED",
        "message": "`subject` is retired: pass `name` (the token gets its own `sa:` subject); "
        "`loom mint-token` mints for a given subject",
    }
    del body["subject"]
    r = client.post("/v1/admin/token.mint", json=body, headers=_bearer(["org_admin"]))
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {
        "code": "VALIDATION_FAILED",
        "message": "name must be 1-64 chars",
    }
    assert client.saved == []


def test_a_name_holding_a_nul_is_a_422(client) -> None:
    r = _mint(client, _bearer(["org_admin"]), ["clickgap-public"], name="ci\x00bot")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED"
    assert client.saved == []


def test_a_mint_refused_for_an_unread_code_registry_saves_no_token(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A restricted name of unknown kind before the registry's first read: refused before
    # the token row is written, so a retry under the same name is not taken.
    from server.code.domain.index import repos
    from server.identity.app import namespace_kinds

    async def kinds(org: str, **_k: object) -> dict[str, str]:
        return {}

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr(namespace_kinds, "kind_map", kinds)
    client.grants[(ORG, PRIV, "ops@x")] = Role.VIEWER
    with pytest.raises(repos.RegistryUnread):  # the app's handler answers it 503
        _mint(client, _bearer(["org_admin"]), [PRIV], roles=["viewer"])
    assert client.saved == []


def test_saves_to_is_a_writable_memory_namespace_of_the_list_and_answered(client) -> None:
    from server.core.principals import COLLECTION_PREFIX
    from server.identity.app import namespace_kinds

    namespace_kinds.reset_cache()
    client.grants.update(
        {(ORG, "team", "ops@x"): Role.WRITER, (ORG, "code-repo", "ops@x"): Role.WRITER}
    )
    headers = _bearer(["org_admin"])
    r = _mint(client, headers, ["clickgap-public", "team"], saves_to="team")
    assert r.status_code == 200 and r.json()["saves_to"] == "team"
    assert client.saved[-1]["saves_to"] == "team"
    # Unset: the first writable memory entry; a repository is never a save target.
    r = _mint(client, headers, ["code-repo", "team"])
    assert r.json()["saves_to"] == "team"
    for namespaces, saves_to in ((["code-repo", "team"], "code-repo"), (["team"], "other")):
        r = _mint(client, headers, namespaces, saves_to=saves_to)
        assert r.status_code == 422 and saves_to in r.json()["detail"]["message"]
    # Beside `*`, the name before `*` is the record: no saves_to.
    r = _mint(client, headers, ["team", "*"], saves_to="team")
    assert r.status_code == 422
    # A list token that writes only a collection records no target.
    shared = f"{COLLECTION_PREFIX}shared"
    client.grants[(ORG, shared, "ops@x")] = Role.WRITER
    r = _mint(client, headers, [shared])
    assert r.status_code == 200, r.json()
    assert r.json()["saves_to"] == ""
    # A list token that only reads records no target, and the answer names none.
    r = _mint(client, headers, ["clickgap-public", "team"], roles=["viewer"])
    assert r.status_code == 200, r.json()
    assert r.json()["saves_to"] == ""
    # A `*` token's home is answered only while it may write there; else it follows the
    # pick, which moves, so the answer names none.
    assert _mint(client, headers, ["team", "*"]).json()["saves_to"] == "team"
    assert _mint(client, headers, ["*"]).json()["saves_to"] == ""
    client.grants[(ORG, "docs", "ops@x")] = Role.VIEWER
    r = _mint(client, headers, ["docs", "*"], roles=["viewer"])
    assert r.status_code == 200, r.json()
    assert r.json()["saves_to"] == ""
    # A repository before `*` is never where its calls land.
    assert _mint(client, headers, ["code-repo", "*"]).json()["saves_to"] == ""
    # Nor is a collection: it is shared reading, never a token's home, so the mint refuses it.
    col = f"{COLLECTION_PREFIX}team"
    client.grants[(ORG, col, "ops@x")] = Role.WRITER
    saved = len(client.saved)
    r = _mint(client, headers, [col, "*"])
    assert r.status_code == 422 and "collection" in r.json()["detail"]["message"]
    assert len(client.saved) == saved
    namespace_kinds.reset_cache()
