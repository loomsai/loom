"""Real JWT and shared authorization rules for an exact retained source approval."""

from __future__ import annotations

import dataclasses
import json
import time
from typing import Any

import jwt
import pytest

from server.auth import authz
from server.auth import source_registration as registration
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo, verify_token
from server.core.secrets_at_rest import seal, unseal
from server.operations.base import Role
from server.settings import settings
from tests.unit.principals import acting_as
from tests.unit.test_connected_source_authority import world as world
from tests.unit.test_crawl_signing_authority import _SECOND
from tests.unit.test_crawl_signing_authority import key_view as key_view

pytestmark = [pytest.mark.asyncio, pytest.mark.claim_cap]
_SCOPE = registration.Scope("team", "shared-space", "crawl-source", "crawl-generation", "f" * 64)


def _token(**changes: Any) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": "person@example.com",
            "org": "team",
            "namespaces": ["shared-space"],
            "roles": ["org_admin"],
            "sa": False,
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "iat": now - 10,
            "exp": now + 3600,
            "jti": "registration-token",
            **changes,
        },
        _SECOND,
        algorithm="HS256",
        headers={"kid": "signer"},
    )


async def _approval(state: Any, **changes: Any):
    state.grant = Role.ADMIN
    raw = _token(**changes)
    auth = verify_token(raw)
    with acting_as(auth):
        registrant, encoded = await registration.capture(auth, _SCOPE)
    return auth, registrant, encoded, raw


async def test_retained_metadata_is_exact_scoped_and_never_becomes_a_request_principal(
    world: Any,
    key_view: list[str],
) -> None:
    state, _http = world
    auth, registrant, encoded, raw = await _approval(state)
    approval = registration.load(encoded, _SCOPE, registrant=registrant)
    before = current_auth()
    await approval.validate()
    assert current_auth() is before
    assert registrant == "person" and not isinstance(approval.claims, AuthInfo)
    assert approval.claims.roles == auth.roles and approval.claims.expires_at == auth.expires_at
    plain = unseal(registration.PURPOSE, encoded)
    assert raw not in plain and _SECOND not in plain
    assert json.loads(plain)["scope"] == dataclasses.asdict(_SCOPE)
    with pytest.raises(PermissionError, match="invalid auth principal"):
        await authz.check_authorized(approval.claims, Role.ADMIN, "team", "shared-space")


async def test_an_org_admin_token_of_every_org_approves_no_source(
    world: Any,
    key_view: list[str],
) -> None:
    """An org admin administers its own org: a token of `*` that holds org_admin is the
    org admin of no org (`authz.org_admin_of`), though its claim admits it to the
    namespace."""
    state, _http = world
    with pytest.raises(registration.Refused):
        await _approval(state, org="*")


async def test_a_stored_approval_an_org_admin_of_every_org_sealed_is_refused(
    world: Any,
    key_view: list[str],
) -> None:
    """A source a token of `*` holding org_admin registered on a build that admitted it
    stays stored, but the check of its approval that every crawl turn and every read of its
    indexed copy makes (`Approval.validate`) refuses it: the token is the org admin of no
    org (`authz.org_admin_of`)."""
    state, _http = world
    _auth, registrant, original, _raw = await _approval(state)
    await registration.load(original, _SCOPE, registrant=registrant).validate()
    frame = json.loads(unseal(registration.PURPOSE, original))
    frame["claims"]["org"] = "*"
    encoded = seal(registration.PURPOSE, json.dumps(frame))
    approval = registration.load(encoded, _SCOPE, registrant=registrant)
    for fresh in (True, False):
        with pytest.raises(registration.Refused):
            await approval.validate(fresh=fresh)


async def test_a_platform_admins_stored_approval_is_judged_off_the_readers_host(
    world: Any,
    key_view: list[str],
) -> None:
    """A stored approval holds the registrant's claims, so they are judged off any host,
    as the crawl worker judges them: a read of the indexed copy on the org's own host
    passes the approval a platform admin's token of `*` sealed on the deployment's host,
    though that host counts the role as `org_admin` (`AuthInfo.wielded_roles`), of no
    org on a token of `*`."""
    from server.auth import org_host

    state, _http = world
    _auth, registrant, encoded, _raw = await _approval(state, org="*", roles=["platform_admin"])
    approval = registration.load(encoded, _SCOPE, registrant=registrant)
    bound = org_host.bind(_SCOPE.org)
    try:
        for fresh in (True, False):
            await approval.validate(fresh=fresh)
        assert org_host.current() == _SCOPE.org
    finally:
        org_host.unbind(bound)


async def test_a_refused_stored_approval_restores_the_readers_host(
    world: Any,
    key_view: list[str],
) -> None:
    from server.auth import org_host

    state, _http = world
    _auth, registrant, encoded, _raw = await _approval(state, sid="client-session")
    state.grant = Role.WRITER
    bound = org_host.bind(_SCOPE.org)
    try:
        with pytest.raises(PermissionError):
            await registration.load(encoded, _SCOPE, registrant=registrant).validate()
        assert org_host.current() == _SCOPE.org
    finally:
        org_host.unbind(bound)


async def test_a_platform_admins_live_token_is_judged_on_the_org_host(
    world: Any,
    key_view: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A presenter's own token is judged on the host it calls. A platform admin's token of
    the org counts the role as `org_admin` there, for which a registry row is a repository
    with code self-service off too, so a writer grant does not administer it."""
    from server.auth import org_host

    state, _http = world
    state.grant = Role.WRITER

    async def is_repository(_org: str, _namespace: str, *, self_service_off_too: bool) -> bool:
        return self_service_off_too

    monkeypatch.setattr(state, "is_repository", is_repository)
    bound = org_host.bind(_SCOPE.org)
    try:
        auth = verify_token(_token(roles=["platform_admin"]))
        for fresh in (True, False):
            with acting_as(auth), pytest.raises(PermissionError):
                await registration.current_permit(_SCOPE, fresh=fresh)
    finally:
        org_host.unbind(bound)


@pytest.mark.parametrize("field", ["org", "namespace", "source_id"])
async def test_an_approval_copied_from_another_scope_fails_its_scope_check(
    world: Any,
    key_view: list[str],
    field: str,
) -> None:
    state, _http = world
    _auth, _registrant, encoded, _raw = await _approval(state)
    scope = {"org": "team", "namespace": "shared-space", "source_id": "crawl-source"}
    registration.check_scope(encoded, **scope)
    scope[field] = "foreign"
    with pytest.raises(registration.Refused):
        registration.check_scope(encoded, **scope)


@pytest.mark.parametrize("nested", [False, True])
async def test_unknown_retained_claim_restrictions_refuse_instead_of_being_ignored(
    world: Any,
    key_view: list[str],
    nested: bool,
) -> None:
    state, _http = world
    _auth, registrant, original, _raw = await _approval(state)
    frame = json.loads(unseal(registration.PURPOSE, original))
    target = frame["claims"]["signing_authority"] if nested else frame["claims"]
    target["future_restriction"] = {"deny": True}
    encoded = seal(registration.PURPOSE, json.dumps(frame))
    with pytest.raises(registration.Refused):
        registration.load(encoded, _SCOPE, registrant=registrant)


@pytest.mark.parametrize("field", ["namespace", "source_id", "generation", "org", "resource_hash"])
async def test_copied_ciphertext_cannot_approve_another_source_or_generation(
    world: Any,
    key_view: list[str],
    field: str,
) -> None:
    state, _http = world
    _auth, registrant, encoded, _raw = await _approval(state)
    changed = dataclasses.replace(_SCOPE, **{field: "different"})
    with pytest.raises(registration.Refused):
        registration.load(encoded, changed, registrant=registrant)


async def test_namespace_demotion_refuses_retained_named_claim_using_fresh_real_grants(
    world: Any,
    key_view: list[str],
) -> None:
    """A demoted grant caps a retained claim that names the namespace. Only an org admin's
    token its principal does not use itself, such as a third-party client's sign-in
    session, is held to it: its own token administers every standard namespace of its org
    (`authz.org_reach`)."""
    state, _http = world
    _auth, registrant, encoded, _raw = await _approval(state, sid="client-session")
    approval = registration.load(encoded, _SCOPE, registrant=registrant)
    state.grant = Role.WRITER
    with pytest.raises(PermissionError):
        await approval.validate()
    _auth, registrant, encoded, _raw = await _approval(state)
    state.grant = Role.WRITER
    await registration.load(encoded, _SCOPE, registrant=registrant).validate()


async def test_flat_wildcard_org_role_keeps_existing_additive_claim_semantics(
    world: Any,
    key_view: list[str],
) -> None:
    state, _http = world
    _auth, registrant, encoded, _raw = await _approval(state, namespaces=["*"])
    state.grant = Role.WRITER
    await registration.load(encoded, _SCOPE, registrant=registrant).validate()


@pytest.mark.parametrize(
    "change",
    [
        {"roles": ["admin"]},
        {"roles": ["org_admin"], "ns_roles": {"shared-space": "viewer"}},
    ],
)
async def test_registration_requires_both_real_flat_org_role_and_namespace_admin(
    world: Any,
    key_view: list[str],
    change: dict[str, Any],
) -> None:
    state, _http = world
    state.grant = Role.ADMIN
    auth = verify_token(_token(**change))
    with acting_as(auth), pytest.raises(PermissionError):
        await registration.capture(auth, _SCOPE)


@pytest.mark.parametrize("loss", ["signing-key", "token-revocation", "scim", "expiry"])
async def test_registration_rechecks_actual_signing_token_and_person_authority(
    monkeypatch: pytest.MonkeyPatch,
    world: Any,
    key_view: list[str],
    loss: str,
) -> None:
    state, _http = world
    auth, registrant, encoded, _raw = await _approval(state)
    approval = registration.load(encoded, _SCOPE, registrant=registrant)
    if loss == "signing-key":
        key_view.remove(_SECOND)
    elif loss == "token-revocation":
        state.cutoffs["registration-token"] = None
    elif loss == "scim":
        state.scim_ended = True
    else:
        assert auth.expires_at is not None
        monkeypatch.setattr(
            registration, "_now", lambda: auth.expires_at + settings.jwt_leeway_seconds + 1
        )
    with pytest.raises(PermissionError):
        await approval.validate()


async def test_offline_verified_or_changed_presenter_cannot_create_persistent_approval(
    world: Any,
    key_view: list[str],
) -> None:
    state, _http = world
    state.grant = Role.ADMIN
    offline = verify_token(_token(), secret=_SECOND)
    with acting_as(offline), pytest.raises(registration.Refused):
        await registration.capture(offline, _SCOPE)
    auth = verify_token(_token())
    with acting_as(auth), pytest.raises(registration.Refused):
        await registration.capture(dataclasses.replace(auth), _SCOPE)
