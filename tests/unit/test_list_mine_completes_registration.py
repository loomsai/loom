"""namespace.list_mine names the namespaces whose registration the caller may complete as
the owner a first write named (`namespace.owners_complete`), whether or not it holds a role
there: a first write grants nothing, so a person who signs in after it holds no grant. The
owner's rows come with the membership read, and one grant read asks who else holds a grant
on all of them."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

import server.identity.app.namespace as ns_mod
import server.identity.app.namespace_membership as membership
from server.auth.jwt import AuthInfo
from server.identity.api.models import NamespaceListMineInput
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.operations.base import Role

ORG = "o"
RAE = "rae@example.com"
_HELD_READ = "SELECT DISTINCT namespace FROM loom.namespace_grants"


def _grant(ns: str, role: str, *, status: str = "active") -> dict[str, Any]:
    return {
        "namespace": ns,
        "role": role,
        "status": status,
        "pending_role": None,
        "pending_since": None,
        "joined_at": datetime(2026, 9, 18),
        "visibility": "private",
        "kind": "memory",
        "title": "",
        "description": "",
        "owner_email": "",
        "tags": [],
        "classification": "standard",
        "is_new": 0,
        "owned": 0,
    }


def _owned(ns: str, *, owner: str = RAE, classification: str = "standard") -> dict[str, Any]:
    """A row of the owned arm: an auto-registered namespace naming `owner`."""
    return {
        **_grant(ns, ""),
        "joined_at": None,
        "description": f"{ns} notes",
        "owner_email": owner,
        "tags": [AUTO_REGISTER_TAG],
        "classification": classification,
        "owned": 1,
    }


class _CH:
    """The membership read answers `grants`, and with its owned arm `owned` too; the read
    of who else holds a grant answers those of `held` it is asked about. Keeps the
    statements."""

    def __init__(
        self,
        grants: list[dict[str, Any]],
        owned: list[dict[str, Any]],
        held: set[str] | Exception | None = None,
    ) -> None:
        self.grants, self.owned, self.held = grants, owned, held or set()
        self.sqls: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sqls.append(sql)
        params = params or {}
        if _HELD_READ in sql:
            if isinstance(self.held, Exception):
                raise self.held
            return [{"namespace": ns} for ns in params["ns"] if ns in self.held]
        if "marker" in params:
            return [dict(r) for r in self.grants + self.owned]
        if "subs" in params:
            return [dict(g) for g in self.grants]
        return []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        return None  # not a service account: nothing inherited


def _auth(subject: str = RAE, **kw: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=kw.pop("namespaces", ()),
        roles=kw.pop("roles", (Role.WRITER,)),
        is_service_account=kw.pop("is_service_account", False),
        **kw,
    )


async def _completes(monkeypatch: pytest.MonkeyPatch, ch: _CH, auth: AuthInfo) -> list[str]:
    import server.auth.aliases as aliases
    import server.auth.context as ctx

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject]

    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    monkeypatch.setattr(ns_mod, "subject_aliases", _aliases)
    monkeypatch.setattr(ctx, "current_auth", lambda: auth)
    monkeypatch.setattr(membership, "get_client", lambda: ch)
    monkeypatch.setattr(ns_mod, "get_client", lambda: ch)
    out = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject=auth.subject)
    )
    return [e.namespace for e in out.completes_registration]


@pytest.mark.asyncio
async def test_a_signed_in_owner_with_no_grant_completes_its_first_writes_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first write grants nothing: the owner's row comes from the owned arm alone."""
    ch = _CH([], [_owned("rae-team")])
    assert await _completes(monkeypatch, ch, _auth()) == ["rae-team"]


@pytest.mark.asyncio
async def test_one_grant_read_asks_about_every_owned_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the owners are read apart from the membership read, or who else holds a
    grant is asked once per namespace."""
    ch = _CH(
        [_grant("rae-team", "writer")],
        [_owned("rae-team"), _owned("rae-two"), _owned("rae-three")],
        held={"rae-two"},
    )
    assert await _completes(monkeypatch, ch, _auth()) == ["rae-team", "rae-three"]
    assert sum(_HELD_READ in s for s in ch.sqls) == 1
    assert sum(s == membership._MEMBERSHIP_OWNED_SQL for s in ch.sqls) == 1
    # No statement of its own reads the owners: the take-up's grant read is the membership
    # statement without the owned arm.
    membership_reads = {membership._MEMBERSHIP_SQL, membership._MEMBERSHIP_OWNED_SQL}
    assert {s for s in ch.sqls if "owner_email" in s} <= membership_reads


@pytest.mark.asyncio
async def test_a_list_with_no_owned_namespace_reads_no_grants_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([_grant("team", "writer")], [])
    assert await _completes(monkeypatch, ch, _auth()) == []
    assert not any(_HELD_READ in s for s in ch.sqls)


@pytest.mark.asyncio
async def test_a_restricted_namespace_is_never_completed_by_its_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`namespace.register` sends a restricted row to its two-factor admin check first."""
    ch = _CH([], [_owned("vault", classification="restricted")])
    assert await _completes(monkeypatch, ch, _auth()) == []


@pytest.mark.asyncio
async def test_a_row_naming_another_owner_is_not_the_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([], [_owned("ann-team", owner="ann@example.com")])
    assert await _completes(monkeypatch, ch, _auth()) == []


@pytest.mark.asyncio
async def test_a_pending_request_of_the_owners_own_leaves_it_completing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request is no live grant: it holds nobody else's place."""
    ch = _CH([_grant("rae-team", "viewer", status="pending")], [_owned("rae-team")])
    assert await _completes(monkeypatch, ch, _auth()) == ["rae-team"]


@pytest.mark.asyncio
async def test_a_client_token_does_not_complete_its_creators_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owned arm reads the caller's own spellings, so a token that inherits its
    creator's grants finds no row naming its creator; a row naming the creator is still
    not the token's."""
    ch = _CH([], [_owned("rae-team")])
    bot = _auth("sa:rae-bot", is_service_account=True)
    assert await _completes(monkeypatch, ch, bot) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"ns_roles": (("rae-team", "writer"),)},
        {"creator": "sa:rae-cli"},
        {"impersonated_by": "ops@example.com"},
        {"session_id": "client-1"},
        {"write_namespaces": ("rae-two",)},
    ],
    ids=["role-map", "delegated", "acted-for", "third-party-session", "write-claim-elsewhere"],
)
async def test_a_token_narrower_than_its_owner_completes_nothing(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]
) -> None:
    """Only a token its principal uses itself completes a registration, and a write claim
    bounds it as it bounded the first write: a narrower or delegated token of the owner
    reaches no further than its claim."""
    import server.auth.authz as authz

    async def _in_scope(org: str, namespace: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "row_in_scope", _in_scope)
    ch = _CH([], [_owned("rae-team")])
    assert await _completes(monkeypatch, ch, _auth(**claims)) == []
    # The dashboard's own session is the person's.
    first_party = _auth(session_id="dash-1", first_party=True)
    assert await _completes(monkeypatch, _CH([], [_owned("rae-team")]), first_party) == ["rae-team"]


@pytest.mark.asyncio
async def test_an_unread_grant_check_answers_none_and_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import degradations

    degradations.begin()
    ch = _CH([], [_owned("rae-team")], held=RuntimeError("down"))
    assert await _completes(monkeypatch, ch, _auth()) == []
    assert "namespace.list_mine: owners_unread (RuntimeError)" in degradations.current()


@pytest.mark.asyncio
async def test_with_sign_in_off_no_namespace_is_offered_to_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call without a token is offered a namespace to complete, which
    `namespace.get` never offers it: a single-user server's first write already grants its
    one user admin, so the namespace is among the rows."""
    import server.auth.context as ctx

    ch = _CH([], [_owned("coding", owner="you")])
    monkeypatch.setattr(ctx, "current_auth", lambda: None)
    monkeypatch.setattr(membership, "get_client", lambda: ch)
    monkeypatch.setattr(ns_mod, "get_client", lambda: ch)
    out = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="you")
    )
    assert out.completes_registration == []
