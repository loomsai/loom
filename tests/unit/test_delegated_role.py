"""`authz.delegated_role` is the highest role `authz._check_delegated` admits a delegated
token at, the role `code.repos`, `tracker.source.list` and `namespace.browse` report for
it."""

from __future__ import annotations

from typing import Any

import pytest

import server.auth.authz as authz
from server.auth.jwt import AuthInfo
from server.core.grant_cache import GrantMap
from server.operations.base import Role, grant_rank

ORG, NS = "acme", "tracker-acme"


def _token(**kw: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": "sa:t",
        "org": ORG,
        "namespaces": ("*",),
        "roles": (Role.WRITER,),
        "is_service_account": True,
        "creator": "ann",
    }
    return AuthInfo(**{**base, **kw})


TOKENS = {
    "a list token naming it at viewer": _token(namespaces=(NS,), roles=(Role.VIEWER,)),
    "a list token naming another": _token(namespaces=("other",)),
    "a * token at writer": _token(),
    "a * admin token whose write claim leaves it out": _token(
        roles=(Role.ADMIN,), write_namespaces=("other",)
    ),
    "an ns_roles token at writer": _token(namespaces=(NS,), ns_roles=((NS, "writer"),)),
    "an ns_roles token naming another": _token(
        namespaces=("other",), ns_roles=(("other", "admin"),)
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [False, True], ids=["tracker", "code"])
@pytest.mark.parametrize("token", list(TOKENS))
@pytest.mark.parametrize("creator", [None, Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_the_listed_role_is_the_highest_the_gate_admits(
    monkeypatch, token: str, creator: Role | None, code: bool
) -> None:
    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "may_be_restricted", _no)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _no)
    monkeypatch.setattr(authz, "_is_code_namespace", lambda _org, _ns: code)
    auth = TOKENS[token]
    admitted: Role | None = None
    for role in (Role.VIEWER, Role.WRITER, Role.ADMIN):
        try:
            await authz._check_delegated(auth, role, ORG, NS, creator)
        except PermissionError:
            continue
        admitted = role
    listed = authz.delegated_role(auth, ORG, NS, creator=creator, own=None, restricted=False)
    assert listed == admitted


RESTRICTED_TOKENS = {
    **TOKENS,
    "a list token naming it at admin": _token(namespaces=(NS,), roles=(Role.ADMIN,)),
    "a list token naming it whose write claim leaves it out": _token(
        namespaces=(NS,), write_namespaces=("other",)
    ),
    "a token of every org naming it": _token(org="*", namespaces=(NS,)),
}


class _Restricted:
    async def is_restricted(self, _org: str, _ns: str) -> bool:
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("serve", [True, False], ids=["served", "restricted serve off"])
@pytest.mark.parametrize("own", [None, Role.VIEWER, Role.WRITER, Role.ADMIN])
@pytest.mark.parametrize("token", list(RESTRICTED_TOKENS))
@pytest.mark.parametrize("creator", [None, Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_on_a_restricted_namespace_the_listed_role_is_the_highest_the_gate_admits(
    monkeypatch, token: str, creator: Role | None, own: Role | None, serve: bool
) -> None:
    """`_check_restricted` beside the creator's grant: a token of the namespace's org naming
    it, whose own role and own direct grant reach the role; none with restricted serving
    off."""
    monkeypatch.setattr(authz.settings, "restricted_serve", serve)

    async def _yes(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "may_be_restricted", _yes)
    monkeypatch.setattr(authz, "directory", _Restricted)
    monkeypatch.setattr(authz, "_repository_read", lambda *_a: False)
    auth = RESTRICTED_TOKENS[token]
    grants = GrantMap(ranks={NS: grant_rank(own.name.lower()) if own else 0})
    admitted: Role | None = None
    for role in (Role.VIEWER, Role.WRITER, Role.ADMIN):
        try:
            await authz._check_delegated(auth, role, ORG, NS, creator, grants)
        except PermissionError:
            continue
        admitted = role
    listed = authz.delegated_role(auth, ORG, NS, creator=creator, own=own, restricted=True)
    assert listed == admitted
