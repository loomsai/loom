"""Which namespaces the org-wide view lets a speaker preview reach: never a restricted
namespace hidden from the caller, nor a collection it may not read."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import sharing
from server.auth.jwt import AuthInfo
from server.core.principals import COLLECTION_PREFIX
from server.erasure.app import speaker_authz
from server.erasure.app.speaker_authz import OrgWideView, admits_org_wide
from server.operations.base import Role

COLLECTION = f"{COLLECTION_PREFIX}team"
OTHER_COLLECTION = f"{COLLECTION_PREFIX}other"


def _auth(role: Role) -> AuthInfo:
    return AuthInfo(
        subject="alice", org="acme", namespaces=("*",), roles=(role,), is_service_account=False
    )


def test_a_hidden_namespace_is_not_admitted() -> None:
    assert not admits_org_wide("r", OrgWideView(hidden=frozenset({"r"}), readable=frozenset()))


def test_a_collection_is_admitted_only_when_readable() -> None:
    view = OrgWideView(hidden=frozenset(), readable=frozenset({COLLECTION}))
    assert admits_org_wide(COLLECTION, view)
    assert not admits_org_wide(OTHER_COLLECTION, view)


def test_a_platform_admins_view_admits_every_collection() -> None:
    assert admits_org_wide(OTHER_COLLECTION, OrgWideView(hidden=frozenset(), readable=None))


def test_a_plain_namespace_is_admitted() -> None:
    assert admits_org_wide("eng", OrgWideView(hidden=frozenset({"r"}), readable=frozenset()))


async def test_no_view_when_the_restricted_namespaces_cannot_be_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _unknown(org: str) -> list[str]:
        return ["*"]

    async def _never(*a: Any, **k: Any) -> list[str]:
        raise AssertionError("sharing.readable read without a view")

    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _unknown)
    monkeypatch.setattr(sharing, "readable", _never)
    assert await speaker_authz.org_wide_view(_auth(Role.ORG_ADMIN), "acme") is None


async def test_the_view_holds_the_hidden_and_readable_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hidden(org: str) -> list[str]:
        return ["r"]

    async def _readable(auth: AuthInfo, org: str) -> list[str]:
        return [COLLECTION]

    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(sharing, "readable", _readable)
    view = await speaker_authz.org_wide_view(_auth(Role.ORG_ADMIN), "acme")
    assert view == OrgWideView(hidden=frozenset({"r"}), readable=frozenset({COLLECTION}))
    platform = await speaker_authz.org_wide_view(_auth(Role.PLATFORM_ADMIN), "acme")
    assert platform == OrgWideView(hidden=frozenset({"r"}), readable=None)
