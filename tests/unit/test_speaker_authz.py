"""Which namespaces the org-wide view lets a speaker preview reach: never a restricted
namespace hidden from the caller, nor a collection it may not read. And who reads a speaker
saga (`saga_visible`): an org-wide admin decided by its view alone, or an admin of a scope
namespace whose view reaches every one of them; a view that cannot be told refuses."""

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


async def test_a_read_view_leaves_out_the_repositories_and_an_erasures_view_keeps_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview, a status and a list read; an erasure deletes what the person wrote in a
    repository and reads none of it. An unread registry admits no read by the view."""
    from unittest.mock import AsyncMock

    async def _hidden(org: str) -> list[str]:
        return ["r"]

    async def _readable(auth: AuthInfo, org: str) -> list[str]:
        return []

    repositories = AsyncMock(return_value=["code-closed"])
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(auth_context, "repositories_hidden", repositories)
    monkeypatch.setattr(sharing, "readable", _readable)
    admin = _auth(Role.ORG_ADMIN)
    read = await speaker_authz.org_wide_view(admin, "acme")
    assert read is not None and read.hidden == {"r", "code-closed"}
    erasing = await speaker_authz.org_wide_view(admin, "acme", erasing=True)
    assert erasing is not None and erasing.hidden == {"r"}
    repositories.return_value = ["*"]
    assert await speaker_authz.org_wide_view(admin, "acme") is None
    assert await speaker_authz.org_wide_view(admin, "acme", erasing=True) == erasing
    assert [c.args for c in repositories.await_args_list] == [(admin, "acme")] * 2


# ---- saga_visible: who reads a speaker saga in erasure.status and erasure.list ----


class Grants:
    """The caller's admin namespaces (`row_in_scope`) and the org's view sets, with every
    read counted."""

    def __init__(self, admin_of: set[str], hidden: list[str], readable: list[str]) -> None:
        self.admin_of = admin_of
        self.hidden = hidden
        self.readable = readable
        self.row_reads: list[str] = []
        self.view_reads = 0

    async def row_in_scope(self, org: str, ns: str, role: Role, **_k: Any) -> bool:
        assert role is Role.ADMIN
        self.row_reads.append(ns)
        return ns in self.admin_of

    async def hidden_from(self, org: str) -> list[str]:
        self.view_reads += 1
        return self.hidden

    async def readable_by(self, auth: AuthInfo, org: str) -> list[str]:
        return self.readable


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> Grants:
    g = Grants(set(), [], [])
    monkeypatch.setattr(speaker_authz.authz, "row_in_scope", g.row_in_scope)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", g.hidden_from)
    monkeypatch.setattr(sharing, "readable", g.readable_by)
    return g


def _scoped_admin(*namespaces: str) -> AuthInfo:
    """A namespace admin's token: its authority is its namespaces."""
    return AuthInfo(
        subject="bob",
        org="acme",
        namespaces=namespaces,
        roles=(Role.ADMIN,),
        is_service_account=False,
        ns_roles=tuple((ns, "admin") for ns in namespaces),
    )


async def test_an_org_admin_is_decided_by_its_view_alone(grants: Grants) -> None:
    """Its org role passes `row_in_scope` on every ordinary namespace, so a fall-through
    would serve a scope that names a hidden restricted namespace beside an ordinary one."""
    grants.hidden = ["r"]
    org_admin = _auth(Role.ORG_ADMIN)
    assert not await speaker_authz.saga_visible(org_admin, "acme", ["eng", "r"])
    assert await speaker_authz.saga_visible(org_admin, "acme", ["eng", "ops"])
    assert grants.row_reads == []


async def test_an_org_admin_is_refused_a_collection_it_may_not_read(grants: Grants) -> None:
    grants.readable = [COLLECTION]
    org_admin = _auth(Role.ORG_ADMIN)
    assert not await speaker_authz.saga_visible(org_admin, "acme", ["eng", OTHER_COLLECTION])
    assert await speaker_authz.saga_visible(org_admin, "acme", ["eng", COLLECTION])


async def test_a_platform_admin_reads_every_collection_but_no_hidden_namespace(
    grants: Grants,
) -> None:
    grants.hidden = ["r"]
    platform = _auth(Role.PLATFORM_ADMIN)
    assert await speaker_authz.saga_visible(platform, "acme", [OTHER_COLLECTION])
    assert not await speaker_authz.saga_visible(platform, "acme", ["r"])


async def test_a_caller_who_administers_no_scope_namespace_reads_no_view(grants: Grants) -> None:
    grants.admin_of = {"ops"}
    assert not await speaker_authz.saga_visible(_scoped_admin("ops"), "acme", ["eng", "web"])
    assert grants.row_reads == ["eng", "web"]
    assert grants.view_reads == 0


async def test_a_namespace_admin_needs_its_view_to_reach_every_scope_namespace(
    grants: Grants,
) -> None:
    """The view sets are the caller's whatever its role: an admin of eng is refused a
    scope that also names a namespace hidden from it, or a collection it may not read."""
    grants.admin_of = {"eng"}
    grants.hidden = ["r"]
    grants.readable = [COLLECTION]
    admin = _scoped_admin("eng")
    assert await speaker_authz.saga_visible(admin, "acme", ["eng", "ops"])
    assert not await speaker_authz.saga_visible(admin, "acme", ["eng", "r"])
    assert not await speaker_authz.saga_visible(admin, "acme", ["eng", OTHER_COLLECTION])
    assert await speaker_authz.saga_visible(admin, "acme", ["eng", COLLECTION])


async def test_a_view_that_cannot_be_told_refuses_every_caller(grants: Grants) -> None:
    grants.admin_of = {"eng"}
    grants.hidden = ["*"]
    assert not await speaker_authz.saga_visible(_auth(Role.ORG_ADMIN), "acme", ["eng"])
    assert not await speaker_authz.saga_visible(_scoped_admin("eng"), "acme", ["eng"])


async def test_a_page_of_scopes_reads_the_view_once_and_each_namespace_once(
    grants: Grants,
) -> None:
    """`erasure.suppressions_list` decides its page's erasures together, by the rule
    `saga_visible` applies to one."""
    grants.admin_of = {"eng"}
    grants.hidden = ["r"]
    scopes = [("eng",), ("eng", "ops"), ("eng", "r"), ("ops", "web")]
    visible = await speaker_authz.visible_scopes(_scoped_admin("eng"), "acme", scopes)
    assert visible == {("eng",), ("eng", "ops")}
    assert sorted(grants.row_reads) == ["eng", "ops", "web"]
    assert grants.view_reads == 1


async def test_a_page_no_scope_of_which_is_administered_reads_no_view(grants: Grants) -> None:
    visible = await speaker_authz.visible_scopes(_scoped_admin("ops"), "acme", [("eng",)])
    assert visible == set()
    assert grants.view_reads == 0


async def test_an_unparsable_scope_is_read_by_an_org_admin_only(grants: Grants) -> None:
    grants.admin_of = {"eng"}
    assert await speaker_authz.saga_visible(_auth(Role.ORG_ADMIN), "acme", None)
    assert not await speaker_authz.saga_visible(_scoped_admin("eng"), "acme", None)
    assert grants.row_reads == [] and grants.view_reads == 0
