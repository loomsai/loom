"""In an org other than a token's own, a person is admitted through the account that holds their address.

On a cell that requires provisioning a token's names are names of the token's own org.
Another org admits the person only through an account of its own that holds, verified, an
address the person's own account holds verified, with every address of both provisioned;
an account there that only shares the name admits no one. Every entry point that asks
another org answers by that rule: the acted-for check, the op gate's order, the admin
routes' org checks, the listings, the every-org check and the registration of a
platform-admin bot. A sign-in that lands on a linked account carries that account's name
and org, so it is decided the same way. The decision is asked of another org in one
place, which the last case holds.

Another org admits the person only on a token issued after the newest link of their
password accounts in the token's org, and a session ends at its next refresh once its
account no longer names the address it signed in with: the cases under "a token and a
session issued before a link". Those that take `stored` run under each storage authority,
their decision reading the store that authority keeps the accounts and the links in."""

from __future__ import annotations

import ast
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server.auth import (
    authz,
    grant_claims,
    identity_index,
    jit,
    login,
    machines,
    oauth,
    oidc,
    revocation,
    scim,
    scim_people,
    sso_links,
    tenancy,
)
from server.auth.jwt import AuthInfo, mint_token, verify_token
from server.core import cell, ch, leases, pg, ttl_cache
from server.core.paths import REPO_ROOT
from server.identity.app import account_admin
from server.identity.app import admin_account_routes as routes
from server.identity.store import namespaces
from server.insights.app import admin_routes
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.oauth_store_fake import MemoryOAuthStore
from tests.unit.test_admin_listings_keep_to_admitted_orgs import (
    _cell_holds,
    _client,
    _directory,
)
from tests.unit.test_platform_admin_bots import _REFUSED_BY_AN_ORG
from tests.unit.test_platform_admin_bots import made as made
from tests.unit.test_platform_admin_bots import registry as registry
from tests.unit.test_scim_people import People, _OtherStore
from tests.unit.test_scim_people import arm as arm
from tests.unit.test_scim_people import people as people

_PAT = "pat@corp.test"
_QUINN = "quinn@corp.test"
_SECOND = "second@corp.test"

# What `globex` holds under the name `q`, and whether it admits the token of `acme/q`,
# whose account holds the verified address `pat@corp.test`.
_THEIRS = pytest.mark.parametrize(
    ("theirs", "admitted"),
    [(_QUINN, False), (_PAT, True)],
    ids=["another person's address", "the person's address"],
)


@pytest.fixture
def two_orgs(people: People, monkeypatch: pytest.MonkeyPatch) -> People:
    """Auth on, on a cell that requires provisioning and holds `acme` and `globex`, the
    two orgs of the namespace directory."""
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _directory(monkeypatch, "acme", "globex")
    _cell_holds(monkeypatch, "acme", "globex")
    monkeypatch.setattr(cell, "gate_reason", lambda: "")
    monkeypatch.setattr(tenancy, "ensure_held", AsyncMock())
    return people


def _accounts(world: People, theirs: str) -> None:
    world.accounts.append(("acme", "q", _PAT, True))
    world.accounts.append(("globex", "q", theirs, True))
    for address in {_PAT, theirs}:
        world.provision(address)


def _signed_in(name: str = "q") -> str:
    """A person's own first-party session as a platform admin, of the account `acme/<name>`."""
    return mint_token(
        name,
        "acme",
        ["*"],
        ["platform_admin"],
        is_service_account=False,
        session_id="s-1",
        first_party=True,
    )


def _person() -> AuthInfo:
    return verify_token(_signed_in())


@_THEIRS
async def test_the_acted_for_check_decides_another_org_by_the_person(
    two_orgs: People, arm: str, theirs: str, admitted: bool
) -> None:
    _accounts(two_orgs, theirs)
    info = _person()
    assert info.has_role(Role.PLATFORM_ADMIN)
    await authz.check_acted_for(info, "acme")
    if admitted:
        await authz.check_acted_for(info, "globex")
        return
    with pytest.raises(authz.ActedForRefused, match="revoked or deprovisioned"):
        await authz.check_acted_for(info, "globex")


@_THEIRS
async def test_the_op_gate_decides_another_org_by_the_person(
    two_orgs: People, arm: str, theirs: str, admitted: bool
) -> None:
    """The gate's order for a platform-admin op in `globex`: the subject, the cell, the role."""
    _accounts(two_orgs, theirs)
    info = _person()
    if not admitted:
        with pytest.raises(authz.ActedForRefused):
            await tenancy.acted_for_and_held("globex", info)
        assert tenancy.ensure_held.await_count == 0  # type: ignore[attr-defined]
        return
    await tenancy.acted_for_and_held("globex", info)
    await authz.check_authorized(info, Role.PLATFORM_ADMIN, "globex")


@_THEIRS
async def test_the_admin_routes_decide_the_org_they_act_in_by_the_person(
    two_orgs: People, arm: str, theirs: str, admitted: bool
) -> None:
    """`admit_org` for a body's org and `admits_found_row` for the org of a found row."""
    _accounts(two_orgs, theirs)
    info = _person()
    await admin_routes.admit_org(info, "acme", "link an account in")
    assert await admin_routes.admits_found_row(info, "acme")
    assert await admin_routes.admits_found_row(info, "globex") is admitted
    if admitted:
        await admin_routes.admit_org(info, "globex", "link an account in")
        return
    with pytest.raises(HTTPException) as refused:
        await admin_routes.admit_org(info, "globex", "link an account in")
    assert refused.value.status_code == 403
    assert refused.value.detail == {
        "code": "AUTH_INSUFFICIENT",
        "message": "cannot link an account in org 'globex': "
        "the subject this token acts for is refused there",
    }


@_THEIRS
async def test_the_listings_and_the_every_org_check_decide_each_org_by_the_person(
    two_orgs: People, arm: str, theirs: str, admitted: bool
) -> None:
    _accounts(two_orgs, theirs)
    info = _person()
    orgs = await admin_routes.admitted_orgs(info, ["acme", "globex"])
    assert orgs == (["acme", "globex"] if admitted else ["acme"])
    assert await admin_routes.every_org_admits(info) is admitted


@_THEIRS
def test_a_platform_admin_bot_is_registered_only_where_each_org_admits_the_person(
    two_orgs: People,
    arm: str,
    registry: dict[str, Any],
    made: dict[str, list[Any]],
    theirs: str,
    admitted: bool,
) -> None:
    _accounts(two_orgs, theirs)
    body = {"name": "ops-bot", "org": "acme", "namespace_roles": [], "platform_admin": True}
    answer = _client().post(
        "/v1/admin/bots.create",
        json={**body, "generate_key": True},
        headers={"Authorization": f"Bearer {_signed_in()}"},
    )
    if admitted:
        assert answer.status_code == 200, answer.text
        saved = registry["bots"]["ops-bot"]
        assert (saved["platform_admin"], saved["updated_by"]) == (True, "admin:q")
        return
    assert answer.status_code == 403, answer.text
    detail = answer.json()["detail"]
    assert (detail["code"], detail["message"]) == ("AUTH_INSUFFICIENT", _REFUSED_BY_AN_ORG)
    assert registry["bots"] == {} and registry["audits"] == []
    assert made == {"keys": [], "cut": []}


# ---- a sign-in that lands on a linked account ------------------------------------


@dataclass
class Directory(People):
    """`People` over account rows a link rewrites and a sign-in reads: an address is
    verified on a row with no password and on a linked one."""

    rows: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    # (email, org, namespace) -> the second the live link was written
    links: dict[tuple[str, str, str], int] = field(default_factory=dict)
    audits: list[tuple[str, str, str]] = field(default_factory=list)  # (event, org, actor)

    def account(
        self, org: str, name: str, email: str, *, password: bool = False, owner: str = ""
    ) -> None:
        """The account `org/name`, owned by `name` (or `owner`), under `email`."""
        self.rows[(org, name)] = {
            "org": org,
            "namespace": name,
            "owner_email": owner or name,
            "contact_email": email,
            "password_hash": "h" if password else "",
            "active": True,
            "updated_at": datetime(2000, 1, 1),
        }
        self.fold()

    def fold(self) -> None:
        self.accounts[:] = [
            (
                r["org"],
                r["owner_email"],
                r["contact_email"],
                not r["password_hash"]
                or (r["contact_email"], r["org"], r["namespace"]) in self.links,
            )
            for r in self.rows.values()
            if r["active"]
        ]

    def link(self, email: str, org: str, name: str, *, ago: int = 0) -> None:
        """A live link of `org/name` to `email`, written `ago` seconds before now."""
        self.links[(email, org, name)] = int(time.time()) - ago
        self.fold()

    async def query_one(self, sql: str, params: Any = None) -> Any:
        p = params or {}
        if "AS newer" in sql:  # a live link of the owner's password accounts, by its second
            for (email, org, name), linked in self.links.items():
                row = self.rows.get((org, name), {})
                if (
                    org == p["org"]
                    and row.get("active")
                    and row.get("password_hash")
                    and row.get("contact_email") == email
                    and str(row.get("owner_email")).lower() == p["owner"]
                    and linked + p["margin"] > p["issued"]
                ):
                    return {"newer": 1}
            return None
        if "AS held" in sql:  # another account of the org holding the old address verified
            return None
        if "loom.namespaces" in sql and "email" in p:  # an account of any org naming it
            named = [r for r in self.rows.values() if r["contact_email"] == p["email"]]
            return {"org": named[0]["org"], "namespace": named[0]["namespace"]} if named else None
        return await super().query_one(sql, params)

    async def query_all(self, sql: str, params: Any = None) -> Any:
        p = params or {}
        if "loom.namespace_grants" in sql or "SELECT owner_email, contact_email" in sql:
            return []  # no grant under the old address, no other spelling of the owner
        if "ident" in p:  # the accounts a sign-in with the address reaches
            reached = [
                r
                for r in self.rows.values()
                if r["contact_email"] == p["ident"]
                and (
                    not r["password_hash"]
                    or (r["contact_email"], r["org"], r["namespace"]) in self.links
                )
            ]
            return sorted(reached, key=lambda r: (r["org"], r["namespace"]))
        return await super().query_all(sql, params)

    async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any) -> None:
        assert table == "loom.namespaces", table
        for row in rows:
            self.rows[(row["org"], row["namespace"])] = dict(row)
        self.fold()


@pytest.fixture
def directory(two_orgs: People, monkeypatch: pytest.MonkeyPatch) -> Directory:
    """The stores a link and a dashboard sign-in read and write, held in memory."""
    world = Directory()

    @asynccontextmanager
    async def held(*_a: Any, **_k: Any) -> Any:
        yield True

    async def fetch_row(org: str, namespace: str) -> dict[str, Any] | None:
        return world.rows.get((org, namespace))

    async def linked(email: str) -> list[tuple[str, str]]:
        return sorted((org, ns) for address, org, ns in world.links if address == email)

    async def link(email: str, accounts: Any, by: str, **_k: Any) -> None:
        for org, ns in accounts:
            world.link(email, org, ns)

    async def link_live(email: str, accounts: Any, by: str, **_k: Any) -> list[tuple[str, str]]:
        await link(email, accounts, by)
        return list(accounts)

    async def unlink(email: str, accounts: Any, by: str) -> None:
        for org, ns in accounts:
            world.links.pop((email, org, ns), None)
        world.fold()

    async def emit(event: str, **kw: Any) -> str:
        world.audits.append((event, kw["org"], kw["actor"]))
        return ""

    for module in (ch, scim, machines, login, sso_links):
        monkeypatch.setattr(module, "get_client", lambda: world)
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(account_admin, "account_change", held)
    monkeypatch.setattr(leases, "holding", held)
    monkeypatch.setattr(namespaces, "fetch_row", fetch_row)
    monkeypatch.setattr(sso_links, "linked", linked)
    monkeypatch.setattr(sso_links, "link", link)
    monkeypatch.setattr(sso_links, "link_live", link_live)
    monkeypatch.setattr(sso_links, "unlink", unlink)
    monkeypatch.setattr(sso_links, "attest_domain", AsyncMock())
    monkeypatch.setattr(identity_index, "account_added", AsyncMock())
    monkeypatch.setattr(identity_index, "account_gone", AsyncMock())
    monkeypatch.setattr(jit, "finish_unfinished_account", AsyncMock())
    monkeypatch.setattr(revocation, "subjects_revoked", AsyncMock(return_value=[]))
    monkeypatch.setattr(audit, "emit", emit)
    return world


@pytest.fixture
def stored(arm: str, directory: Directory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Directory]:
    """`directory` under the authority `arm` names, each in turn. Under Postgres the
    decision's statements on the registry's and the links' heads are answered from its
    rows, and a ClickHouse statement fails the test."""
    other = _OtherStore("ClickHouse")
    if arm == "postgres":
        monkeypatch.setattr(pg, "fetch", directory.fetch)
        for module in (ch, scim, machines, login, sso_links):
            monkeypatch.setattr(module, "get_client", lambda: other)
    yield directory
    assert other.sent == []
    assert bool(directory.heads) is (arm == "postgres")


async def test_a_sign_in_on_a_linked_account_is_decided_by_that_accounts_address(
    directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform admin of `acme` links the password account `acme/q` to a provisioned
    address, while `globex` holds the name `q` for another person. The sign-in of that
    address carries `(acme, q)` and `platform_admin`: `acme` admits it, the gate in
    `globex` refuses it, and it is no caller every org admits."""
    robin = "robin@corp.test"
    monkeypatch.setattr(settings, "platform_admins", f"{_PAT},{robin}")
    directory.account("acme", "pat", _PAT)
    directory.account("acme", "q", "old@home.test", password=True)
    directory.account("globex", "q", _QUINN)
    for address in (_PAT, _QUINN, robin):
        directory.provision(address)
    admin = verify_token(_signed_in("pat"))
    link = routes.LinkInput(email=robin, org="acme", namespace="q")
    assert (await routes.sso_link(link, admin))["linked"] == {"org": "acme", "namespace": "q"}
    assert ("acme", "q", robin, True) in directory.accounts

    pending = {"kind": "dashboard", "nonce": "n", "code_verifier": "v", "state": "s"}
    claims = {"email": robin, "email_verified": True}
    response = await oauth.finish_sign_in(pending, robin, claims, "upstream")
    assert response.status_code == 302, response.body
    info = verify_token(response.headers["location"].split("#token=")[1])
    assert (info.subject, info.org) == ("q", "acme")
    assert info.has_role(Role.PLATFORM_ADMIN)
    assert directory.audits == [
        ("auth.sso_linked", "acme", "admin:pat"),
        ("auth.sso_signin", "acme", "q"),
    ]

    assert not await scim.refuses_auth(info)
    assert await admin_routes.admitted_orgs(info, ["acme", "globex"]) == ["acme"]
    with pytest.raises(authz.ActedForRefused):
        await tenancy.acted_for_and_held("globex", info)
    assert await admin_routes.every_org_admits(info) is False


# ---- a token and a session issued before a link ------------------------------------

_HOW = ["the address signed in with", "the login handle", "both addresses", "the provider's group"]


def _confer(monkeypatch: pytest.MonkeyPatch, how: str) -> dict[str, Any]:
    """Confer `platform_admin` on `acme/pat` by `how`; the sign-in in flight that carries it."""
    entries = {_HOW[0]: _PAT, _HOW[1]: "pat", _HOW[2]: f"{_PAT},{_SECOND}"}.get(how, "")
    monkeypatch.setattr(settings, "platform_admins", entries)
    pending = {"kind": "dashboard", "nonce": "n", "code_verifier": "v", "state": "s"}
    if how == _HOW[3]:
        monkeypatch.setattr(settings, "oidc_platform_admin_group", "loom-admins")
        pending["matched_admin_group"] = "loom-admins"
    return pending


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """One clock, standing at a whole second, for the issue time of a token, the time of
    a link and the life of a kept decision. It moves only when a case advances it, so
    every gap between them is exact. It starts half an hour back: a token's signature
    check reads the real time, which finds a token minted on this clock issued and not
    yet expired."""
    held = ManualClock(t=float(int(time.time()) - 1800))
    monkeypatch.setattr(time, "time", held.time)
    for module in (authz, ttl_cache):  # the memo counts a decision's life on this clock
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=held.monotonic))
    return held


def _linked_account(world: Directory, email: str = _PAT) -> None:
    """`acme/pat`, a password account linked to `email` an hour ago, both addresses provisioned."""
    world.account("acme", "pat", email, password=True)
    world.link(email, "acme", "pat", ago=3600)
    for address in (_PAT, _SECOND):
        world.provision(address)


def _globex_holds(world: Directory, email: str) -> None:
    """The account a sign-in of `email` makes in `globex`."""
    with authz.identity_write("globex"):
        world.account("globex", "second", email)


async def _sign_in(pending: dict[str, Any], email: str) -> AuthInfo:
    """The token of a dashboard sign-in of `email`."""
    claims = {"email": email, "email_verified": True}
    response = await oauth.finish_sign_in(dict(pending), email, claims, "upstream")
    assert response.status_code == 302, response.body
    return verify_token(response.headers["location"].split("#token=")[1])


def _password_login(ago: int) -> AuthInfo:
    """A token of `acme/pat` as a password login mints it, `ago` seconds before now: no session."""
    issued = int(time.time()) - ago
    minted = mint_token(
        "pat", "acme", ["*"], ["platform_admin"], is_service_account=False, issued_at=issued
    )
    return verify_token(minted)


async def _in_acme_only(info: AuthInfo) -> None:
    """`acme` admits the token; `globex` refuses it at the gate and it is no caller every
    org admits."""
    assert not await scim.refuses_auth(info)
    assert await admin_routes.admitted_orgs(info, ["acme", "globex"]) == ["acme"]
    assert await admin_routes.every_org_admits(info) is False
    with pytest.raises(authz.ActedForRefused):
        await tenancy.acted_for_and_held("globex", info)


@pytest.mark.parametrize("how", _HOW)
async def test_a_token_issued_before_a_link_acts_in_its_own_org_only(
    directory: Directory, monkeypatch: pytest.MonkeyPatch, clock: ManualClock, how: str
) -> None:
    """A token of `acme/pat` issued before the account is linked to a second provisioned
    address acts in `acme` only once `globex` holds an account for that address. `globex`
    refuses the token of a sign-in in the last second of the link's margin; the token of
    one a second later acts in both orgs where it wields the role."""
    pending = _confer(monkeypatch, how)
    _linked_account(directory)
    earlier = await _sign_in(pending, _PAT)
    assert earlier.has_role(Role.PLATFORM_ADMIN)
    assert await admin_routes.admitted_orgs(earlier, ["acme", "globex"]) == ["acme"]

    clock.advance(600)
    link = routes.LinkInput(email=_SECOND, org="acme", namespace="pat")
    answer = await routes.sso_link(link, earlier)
    assert answer == {
        "linked": {"org": "acme", "namespace": "pat"},
        "was": _PAT,
        "carried_revoked": [],
        "elsewhere": False,
    }
    clock.advance(scim_people.link_margin_seconds() - 1)
    soon = await _sign_in(pending, _SECOND)
    clock.advance(1)
    later = await _sign_in(pending, _SECOND)
    _globex_holds(directory, _SECOND)

    await _in_acme_only(earlier)
    assert await scim.refuses_auth(soon, org="globex")
    assert not await scim.refuses_auth(later, org="globex")
    wields = how != _HOW[0]
    assert later.has_role(Role.PLATFORM_ADMIN) is wields
    both = await admin_routes.admitted_orgs(later, ["acme", "globex"])
    assert both == (["acme", "globex"] if wields else ["acme"])
    assert await admin_routes.every_org_admits(later) is wields


@pytest.fixture
def sessions(directory: Directory, monkeypatch: pytest.MonkeyPatch) -> MemoryOAuthStore:
    """The OAuth store in memory, an identity provider that rotates every refresh, and a
    refresh that keeps the session's roles."""
    store = MemoryOAuthStore()

    async def rotate(grant: Any, refresh: str, provider: Any) -> oidc.Refreshed:
        return oidc.Refreshed("upstream-next", "", "")

    async def revoke(value: str, **_k: Any) -> bool:
        return True

    async def roles(subject: str, org: str, held: list[str]) -> list[str]:
        return held

    monkeypatch.setattr(oauth, "store", store)
    monkeypatch.setattr(oauth, "_ask_identity_provider", rotate)
    monkeypatch.setattr(oidc, "revoke", revoke)
    monkeypatch.setattr(login, "refreshed_roles", roles)
    monkeypatch.setattr(tenancy, "check_registry", AsyncMock())
    return store


async def _session(email: str) -> str:
    """The refresh token of a session of `acme/pat` signed in under `email`."""
    now = int(time.time())
    grant: Any = {
        "client_id": "unit-client",
        "redirect_uri": "",
        "code_challenge": "",
        "subject": "pat",
        "org": "acme",
        "namespaces": ["pat"],
        "roles": ["platform_admin"],
        "exp": now + oauth._REFRESH_TTL,
        "family": "family-1",
        "upstream_refresh": "upstream",
        "verified_email": email,
    }
    return str((await oauth.issue_tokens(grant, "unit-client", since=now))["refresh_token"])


async def _refresh(refresh_token: str) -> dict[str, Any]:
    return await oauth._refresh_token_grant(
        {"client_id": "unit-client", "refresh_token": refresh_token}
    )


async def _refresh_refused(refresh_token: str) -> None:
    """The refresh answers 400 `invalid_grant` for a person provisioning refuses, and a
    second spend of the retired token is refused too."""
    with pytest.raises(oauth.OAuthError) as refused:
        await _refresh(refresh_token)
    assert (refused.value.error, refused.value.status_code) == ("invalid_grant", 400)
    policy = "this person cannot sign in under the cell's provisioning policy"
    assert refused.value.description == policy
    with pytest.raises(oauth.OAuthError) as again:
        await _refresh(refresh_token)
    assert (again.value.error, again.value.status_code) == ("invalid_grant", 400)


async def test_the_earlier_session_is_refused_at_its_refresh_after_a_link_to_another_address(
    directory: Directory, sessions: MemoryOAuthStore
) -> None:
    """A session of `acme/pat` signed in under one address refreshes while the account
    names it. Once the account is linked to another provisioned address, its next
    refresh is refused and its refresh token retired."""
    _linked_account(directory)
    first = await _session(_PAT)
    second = str((await _refresh(first))["refresh_token"])
    await account_admin.link_account(_SECOND, "acme", "pat", by="cli:operator")
    await _refresh_refused(second)


def _linked_by_another_process(world: Directory, email: str, *, ago: int = 0) -> None:
    """The rows a link of `acme/pat` to `email` leaves, written by another process and
    stamped `ago` seconds before they land: no identity write runs here, so this process
    keeps the decisions it holds."""
    del world.links[(world.rows[("acme", "pat")]["contact_email"], "acme", "pat")]
    world.account("acme", "pat", email, password=True)
    world.link(email, "acme", "pat", ago=ago)


async def test_a_refresh_answered_from_a_decision_kept_across_a_link_is_inside_its_margin(
    stored: Directory, sessions: MemoryOAuthStore, clock: ManualClock
) -> None:
    """A process keeps a session's decision for `grant_cache_ttl_seconds` from its read,
    and a link another process writes does not drop it. A refresh answered from the kept
    decision in its last second mints a token: `globex` refuses it, its issue time being
    inside the link's margin. Once the margin is past, `globex` admits a token issued
    then, and the session's next refresh is refused."""
    _linked_account(stored)
    refresh = await _session(_PAT)  # this process keeps the session's decision from here
    _linked_by_another_process(stored, _SECOND)
    _globex_holds(stored, _SECOND)

    kept = settings.grant_cache_ttl_seconds - 1
    clock.advance(kept)
    answer = await _refresh(refresh)
    minted = verify_token(answer["access_token"])
    assert minted.issued_at == int(clock.time())
    assert not await scim.refuses_auth(minted)
    assert await scim.refuses_auth(minted, org="globex")

    clock.advance(scim_people.link_margin_seconds() - kept)
    assert not await scim.refuses_auth(_password_login(ago=0), org="globex")
    await _refresh_refused(str(answer["refresh_token"]))


@pytest.mark.parametrize("ttl", [10.0, 45.0], ids=["the default memo", "a longer memo"])
async def test_a_token_minted_from_a_decision_read_as_a_link_lands_is_inside_the_links_margin(
    stored: Directory,
    sessions: MemoryOAuthStore,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    ttl: float,
) -> None:
    """A link is stamped when its write starts and lands inside the bound of the account
    claim it is written under (`grant_claims.LANDS_WITHIN_S`). A process that reads a
    session's decision as the link lands keeps it for `grant_cache_ttl_seconds`: `globex`
    refuses the token of a refresh answered in the kept decision's last second, and
    admits a token issued once the link is past its margin."""
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", ttl)
    _linked_account(stored)
    written = int(grant_claims.LANDS_WITHIN_S)
    clock.advance(written)  # the link was stamped here, `written` seconds ago
    refresh = await _session(_PAT)  # this process keeps the session's decision from here
    _linked_by_another_process(stored, _SECOND, ago=written)
    _globex_holds(stored, _SECOND)

    kept = int(ttl) - 1
    clock.advance(kept)
    answer = await _refresh(refresh)
    minted = verify_token(answer["access_token"])
    assert minted.issued_at == int(clock.time())
    assert await scim.refuses_auth(minted, org="globex")

    clock.advance(scim_people.link_margin_seconds() - written - kept)
    assert not await scim.refuses_auth(_password_login(ago=0), org="globex")
    await _refresh_refused(str(answer["refresh_token"]))


async def test_the_first_link_of_a_password_account_admits_its_earlier_token_at_home_only(
    directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`acme/pat` is a password account that was never linked, its handle a platform
    admin: no org admits its token. Linked to a provisioned address, the token issued
    before the link acts in `acme`, and in `acme` only once `globex` holds the address."""
    monkeypatch.setattr(settings, "platform_admins", "pat")
    directory.account("acme", "pat", "pat@home.test", password=True)
    directory.provision(_SECOND)
    token = _password_login(ago=600)
    assert await scim.refuses_auth(token)
    assert await admin_routes.admitted_orgs(token, ["acme", "globex"]) == []
    await account_admin.link_account(_SECOND, "acme", "pat", by="cli:operator")
    assert await admin_routes.admitted_orgs(token, ["acme", "globex"]) == ["acme"]
    _globex_holds(directory, _SECOND)
    await _in_acme_only(token)


async def test_tokens_kept_by_an_adopt_act_in_their_own_org_only(
    stored: Directory, clock: ManualClock
) -> None:
    """An adopt that keeps the owners' tokens links `acme/pat` to the address it names.
    The token issued before it acts in `acme` only, `globex` holding the address; a
    token issued once the link is past its margin acts in both."""
    stored.account("acme", "pat", _PAT, password=True)
    stored.account("globex", "second", _PAT)
    stored.provision(_PAT)
    kept = _password_login(ago=600)
    plan = [{"email": _PAT, "org": "acme", "owner": "pat", "namespace": "pat", "skip": ""}]
    assert await account_admin.adopt(plan, by="cli:operator", keep_tokens=True) == 1
    await _in_acme_only(kept)
    clock.advance(scim_people.link_margin_seconds())
    assert not await scim.refuses_auth(_password_login(ago=0), org="globex")


async def test_a_link_counts_in_the_letter_case_its_account_names_the_address_in(
    stored: Directory, clock: ManualClock
) -> None:
    """A link counts by the match that verifies its account: its address is the one the
    account names, letter for letter. `acme/pat` names its address with a capital and is
    linked to that spelling, and `globex` holds the address: `globex` refuses the token
    issued before the link and admits one issued once the link is past its margin."""
    spelled = _PAT.capitalize()
    stored.account("acme", "pat", spelled, password=True)
    stored.link(spelled, "acme", "pat")
    stored.account("globex", "second", _PAT)
    stored.provision(_PAT)
    await _in_acme_only(_password_login(ago=600))
    clock.advance(scim_people.link_margin_seconds())
    assert not await scim.refuses_auth(_password_login(ago=0), org="globex")


async def test_a_link_written_as_a_session_starts_refuses_its_first_token_in_another_org(
    stored: Directory, sessions: MemoryOAuthStore, clock: ManualClock
) -> None:
    """A link written as a session starts, here on the stand-in of the links, is inside
    its margin for the first token of that session, so `globex` refuses it. The session
    refreshes, and `globex` admits a token it is issued once the link is past its
    margin."""
    stored.account("acme", "pat", _PAT, password=True)
    stored.account("globex", "second", _PAT)
    stored.provision(_PAT)
    await sso_links.link_live(_PAT, [("acme", "pat")], "self")
    now = int(time.time())
    grant: Any = {
        "subject": "pat",
        "org": "acme",
        "namespaces": ["pat"],
        "roles": ["platform_admin"],
        "family": "family-1",
        "upstream_refresh": "upstream",
        "verified_email": _PAT,
    }
    issued = await oauth.issue_tokens(grant, "unit-client", since=now)
    first = verify_token(issued["access_token"])
    assert not await scim.refuses_auth(first)
    assert await scim.refuses_auth(first, org="globex")
    clock.advance(scim_people.link_margin_seconds())
    refreshed = verify_token((await _refresh(issued["refresh_token"]))["access_token"])
    assert not await scim.refuses_auth(refreshed, org="globex")


async def test_the_session_of_an_account_gone_inactive_with_its_link_is_refused_at_its_refresh(
    stored: Directory, sessions: MemoryOAuthStore
) -> None:
    """The account is inactive and its link gone, the rows a claim release leaves, written
    here by hand, and its owner keeps another namespace. The session signed in under the
    account's address is refused at its next refresh: no active account of the owner
    names that address."""
    _linked_account(stored)
    stored.account("acme", "notes", "", owner="pat")
    refresh = await _session(_PAT)
    with authz.identity_write("acme"):
        stored.rows[("acme", "pat")]["active"] = False
        del stored.links[(_PAT, "acme", "pat")]
        stored.fold()
    await _refresh_refused(refresh)


async def test_an_unlink_leaves_the_session_refreshing_and_refuses_its_tokens(
    stored: Directory, sessions: MemoryOAuthStore
) -> None:
    """An unlink ends no session: the account still names the address, so the refresh
    answers. The account holds it unverified, so no org admits its tokens."""
    _linked_account(stored)
    stored.account("globex", "second", _PAT)
    token = _password_login(ago=600)
    refresh = await _session(_PAT)
    assert not await scim.refuses_auth(token)
    with authz.identity_write("acme"):
        assert await account_admin.unlink(_PAT, "acme", by="cli:operator") == [("acme", "pat")]
    assert await scim.refuses_auth(token)
    assert await admin_routes.admitted_orgs(token, ["acme", "globex"]) == []
    assert "refresh_token" in await _refresh(refresh)


async def test_a_link_writes_no_revocation(
    directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sso.link` writes the account, the link and one audit row, and revokes nothing."""
    cut = AsyncMock()
    for write in ("cut_off", "record_cutoff", "revoke"):
        monkeypatch.setattr(revocation, write, cut)
    audited: list[tuple[str, str, str, dict[str, Any]]] = []

    async def emit(event: str, **kw: Any) -> str:
        audited.append((event, kw["org"], kw["actor"], kw["subject"]))
        return ""

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(settings, "platform_admins", "pat")
    _linked_account(directory)
    admin = verify_token(_signed_in("pat"))
    link = routes.LinkInput(email=_SECOND, org="acme", namespace="pat")
    assert (await routes.sso_link(link, admin))["was"] == _PAT
    assert cut.await_count == 0
    linked = {
        "email": _SECOND,
        "was": _PAT,
        "by": "admin:pat",
        "subject": "pat",
        "carried_revoked": [],
        "elsewhere": False,
    }
    assert audited == [("auth.sso_linked", "acme", "admin:pat", linked)]


# ---- where the decision is asked --------------------------------------------------

# The functions that ask the decision for a token (`refuses_auth`): authentication, in
# the token's own org, and the one gate that asks the org a call names.
_ASKS_FOR_A_TOKEN = {
    ("server/auth/jwt.py", "authenticate_token"),
    ("server/auth/authz.py", "_check_provisioning"),
}
# The functions that ask it for a subject (`refuses_subject`) outside the decision's own
# modules: each asks the account's own org, with the address the caller verified.
_ASKS_FOR_A_SUBJECT = {
    ("server/auth/oauth.py", "_redirect_with_code"),
    ("server/auth/oauth.py", "_account_for"),
    ("server/auth/oauth.py", "_refused_sign_in"),
    ("server/auth/oauth.py", "issue_tokens"),
    ("server/auth/oauth.py", "_refresh_session"),
    ("server/auth/device.py", "device_approve"),
    ("server/auth/org_claims.py", "_redeem_for_email"),
    ("server/knowledge/app/connected_accounts.py", "_standing"),
}
_BUILDS_A_DECISION = {
    ("server/auth/scim_people.py", "refuses_subject"),
    ("server/cli/cell_scim.py", "_refuses_person"),
}
_OWN_MODULES = ("server/auth/scim.py", "server/auth/scim_people.py")


_ASKED = ("refuses_auth", "refuses_subject", "_Decision")


def _calls() -> dict[str, list[tuple[str, str, ast.Call]]]:
    """Every call of each name of `_ASKED` under `server/`: its file, its outermost
    function, the call."""
    found: dict[str, list[tuple[str, str, ast.Call]]] = {name: [] for name in _ASKED}

    def walk(node: ast.AST, outer: str, file: str) -> None:
        for child in ast.iter_child_nodes(node):
            inside = outer
            if not outer and isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inside = child.name
            if isinstance(child, ast.Call):
                callee = child.func
                called = getattr(callee, "attr", None) or getattr(callee, "id", None)
                if called in found:
                    found[called].append((file, inside, child))
            walk(child, inside, file)

    for path in sorted((REPO_ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if any(name in text for name in _ASKED):  # a file that names none calls none
            walk(ast.parse(text), "", path.relative_to(REPO_ROOT).as_posix())
    return found


def test_another_org_is_asked_about_a_token_in_one_place() -> None:
    """Fails when a new caller asks the decision of another org by a name: a call of
    `refuses_auth` outside authentication and the provisioning gate, a call of
    `refuses_subject` outside the listed own-org callers or one that passes a token's
    org or issue time, a decision built elsewhere, or `refuses_auth` not passing the
    token's org and issue time."""
    calls = _calls()
    assert {(f, fn) for f, fn, _ in calls["refuses_auth"]} == _ASKS_FOR_A_TOKEN
    subject_calls = calls["refuses_subject"]
    outside = [(f, fn, c) for f, fn, c in subject_calls if f not in _OWN_MODULES]
    assert {(f, fn) for f, fn, _ in outside} == _ASKS_FOR_A_SUBJECT
    of_a_token = ("home", "issued_at")
    assert not [(f, fn) for f, fn, c in outside if any(k.arg in of_a_token for k in c.keywords)]
    assert {(f, fn) for f, fn, _ in calls["_Decision"]} == _BUILDS_A_DECISION
    (passed,) = [c for f, fn, c in subject_calls if (f, fn) == (_OWN_MODULES[0], "refuses_auth")]
    given = {k.arg: ast.unparse(k.value) for k in passed.keywords}
    assert (given.get("home"), given.get("issued_at")) == ("auth.org", "auth.issued_at")
