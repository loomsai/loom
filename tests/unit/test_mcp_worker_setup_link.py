"""A collection member links their own enrolled worker account to a team worker source and
unlinks it; a collection administrator unlinks any reader. The caller check comes first
and again after the reads the authority transaction does not fence; the approval and
both accounts are read locked in that transaction, and the link is written there."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError
from server.identity.domain.read_scope import (
    NARROW_REFUSED_OPS,
    WHOLE_NAMESPACE,
    bind_request_read_filters,
)
from server.knowledge.api.models_worker_setup import WorkerLinkInput, WorkerUnlinkInput
from server.knowledge.app import mcp_worker_setup_link as link_module
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused
from server.knowledge.app.mcp_worker_routes import WorkerRoutes
from server.knowledge.domain.mcp_worker_source import WORKER_REGISTRATION
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, WorkerSourceHistory
from server.knowledge.store import pg_mcp_worker_readers as readers
from server.knowledge.store.pg_mcp_worker_approvals import LIVE, SNAPSHOT, WorkerApproval
from server.knowledge.store.pg_mcp_worker_enrollment import AccountState, WriteOrigin
from server.knowledge.store.pg_mcp_worker_readers import ascii_lower
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates

_WORKER = UUID(int=3)
_OWNER_CONNECTION = UUID(int=4)
_BOB_CONNECTION = UUID(int=5)
_SOURCE = UUID(int=8)
_DIGEST = "b" * 64
_REALM = "c" * 64
_CONFIG = {
    "version": 1,
    "worker_id": str(_WORKER),
    "profile_digest": _DIGEST,
    "owner_connection_id": str(_OWNER_CONNECTION),
    "owner_connection_generation": 9,
    "approval_generation": 7,
    "selection_generation": 1,
    "mode": "live",
    "reader_policy": "current_team_access",
}


def _source(**config: Any) -> KnowledgeSource:
    raw = json.dumps({WORKER_REGISTRATION: json.dumps(_CONFIG | config)})
    items = json.dumps([{"id": "doc:one", "type": "resource"}])
    return KnowledgeSource(
        org="org",
        namespace="team",
        name="handbook",
        kind="mcp",
        source_id=str(_SOURCE),
        access=MIRRORED_ACCESS,
        credential_mode="worker",
        owner_subject="alice",
        connection_id=str(_OWNER_CONNECTION),
        worker_history=WorkerSourceHistory("", "mcp", raw, items, ""),
    )


def _auth(subject: str = "bob", role: Role = Role.VIEWER) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org="org",
        namespaces=("team",),
        roles=(role,),
        is_service_account=False,
        session_id="session",
        agent_principal="agent:assistant",
    )


class _Links:
    """`pg_mcp_worker_readers` over a dict, with its compare-and-set rules."""

    def __init__(self) -> None:
        self.rows: dict[tuple, tuple[readers.Link, Any]] = {}
        self.next = 40
        self.writes: list[str] = []

    def _bump(self) -> int:
        self.next += 1
        return self.next

    async def current_on(self, conn, key, *, lock=False):
        assert not lock and (conn.org, conn.namespace) == (key.org, key.namespace)
        found = self.rows.get(key.parameters())
        return None if found is None else found[0]

    async def set_on(self, conn, key, *, expected_link_generation, origin, **fields):
        self.writes.append("set")
        current = self.rows.get(key.parameters())
        if (current is None) != (expected_link_generation == 0) or (
            current is not None
            and (
                current[0].link_generation != expected_link_generation
                # `_REPLACE` never moves a link back to an older selection.
                or current[0].selection_generation > fields["selection_generation"]
            )
        ):
            return None
        link = readers.Link(
            fields["selection_generation"],
            fields["connection_id"],
            fields["connection_generation"],
            self._bump(),
            True,
        )
        self.rows[key.parameters()] = (link, origin)
        return link.link_generation

    async def active_spelled_on(self, conn, org, namespace, source_id, spellings):
        assert (conn.org, conn.namespace) == (org, namespace)
        lowered = {ascii_lower(spelling) for spelling in spellings}
        return {
            key[3]: link
            for key, (link, _) in self.rows.items()
            if key[:3] == (org, namespace, source_id)
            and link.active
            and ascii_lower(key[3]) in lowered
        }

    async def revoke_on(self, conn, key, *, expected_link_generation, origin):
        self.writes.append("revoke")
        current = self.rows.get(key.parameters())
        if current is None or current[0].link_generation != expected_link_generation:
            return False
        self.rows[key.parameters()] = (
            replace(current[0], active=False, link_generation=self._bump()),
            origin,
        )
        return True


class _Team:
    """Two members, the owner alice and the reader bob, each with an account on the source's
    worker and profile; the routes file, the approval, the source row and the owner's
    standing, each faked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", True)
        self.auth: AuthInfo | None = _auth()
        self.subject: str | None = "bob"
        self.admin = False
        self.routes: WorkerRoutes | None = Mock(spec=WorkerRoutes)
        self.routes.permits.side_effect = lambda worker, org, digest, mode, team: True
        self.source: KnowledgeSource | None = _source()
        self.owner_stands = True
        self.approval: WorkerApproval | None = WorkerApproval(7, LIVE, True, True)
        self.accounts: dict[tuple[str, UUID], tuple[str, AccountState]] = {
            ("alice", _OWNER_CONNECTION): (_DIGEST, AccountState(9, True, _REALM)),
            ("bob", _BOB_CONNECTION): (_DIGEST, AccountState(5, True, _REALM)),
        }
        self.links = _Links()
        self.erasing = False
        self.busy = False
        self.events: list[str] = []
        m = link_module
        monkeypatch.setattr(m, "current_auth", lambda: self.auth)
        monkeypatch.setattr(m, "require_worker_member", self._member)
        monkeypatch.setattr(m, "require_worker_setup_admin", self._admin)
        monkeypatch.setattr(m, "current_routes", lambda: self.routes)
        monkeypatch.setattr(m, "get_source", self._get_source)
        monkeypatch.setattr(m.connected_accounts, "worker_owner_standing", self._standing)
        monkeypatch.setattr(m.row_lock, "scope_transaction", self._transaction)
        monkeypatch.setattr(m, "namespace_erasing", self._erasing)
        monkeypatch.setattr(m.approvals, "current_on", self._approval_on)
        monkeypatch.setattr(m.accounts, "reader_account_on", self._account_on)
        monkeypatch.setattr(m.readers, "current_on", self.links.current_on)
        monkeypatch.setattr(m.readers, "set_on", self.links.set_on)
        monkeypatch.setattr(m.readers, "revoke_on", self.links.revoke_on)
        monkeypatch.setattr(m.readers, "active_spelled_on", self.links.active_spelled_on)
        # The directory's people, each by every verified spelling.
        self.people = [
            ["bob", "bob@example.test"],
            ["erin@corp.example", "erin.personal@example.org"],
        ]
        monkeypatch.setattr(m.aliases, "verified_spellings", self._spellings)

    async def _spellings(self, org: str, subject: str) -> list[str]:
        """As `aliases.verified_spellings`: the spelling given first, then the others of
        every account row holding it, matched whatever the ASCII case, one hop only."""
        assert org == "org"
        self.events.append("spellings")
        out = [subject]
        for row in self.people:
            if ascii_lower(subject) in {ascii_lower(spelling) for spelling in row}:
                out += [s for s in row if ascii_lower(s) not in {ascii_lower(o) for o in out}]
        return out

    async def _member(self, auth, org, namespace) -> str:
        assert auth is self.auth and (org, namespace) == ("org", "team")
        self.events.append("member")
        if self.subject is None:
            raise WorkerSetupRefused()
        return self.subject

    async def _admin(self, auth, org, namespace) -> str:
        assert auth is self.auth and (org, namespace) == ("org", "team")
        self.events.append("admin")
        if not self.admin or self.subject is None:
            raise WorkerSetupRefused()
        return self.subject

    async def _get_source(self, org, namespace, name):
        self.events.append("source")
        if (org, namespace, name) != ("org", "team", "handbook"):
            return None
        return self.source

    async def _standing(self, src):
        assert src is self.source
        self.events.append("owner_standing")
        return self.owner_stands

    @asynccontextmanager
    async def _transaction(self, org, namespace):
        self.events.append("transaction")
        yield SimpleNamespace(org=org, namespace=namespace)

    async def _erasing(self, conn, org, namespace) -> bool:
        return self.erasing

    async def _approval_on(self, conn, key, *, lock=False):
        assert lock and (conn.org, conn.namespace) == (key.org, key.namespace)
        assert (key.worker_id, key.profile_digest) == (_WORKER, _DIGEST)
        if self.busy:
            raise WorkerRowBusy()
        self.events.append("approval")
        return self.approval

    async def _account_on(self, conn, org, namespace, subject, worker, connection, *, lock=False):
        assert lock and (conn.org, conn.namespace) == (org, namespace) == ("org", "team")
        self.events.append(f"account:{subject}")
        if worker != _WORKER:
            return None
        return self.accounts.get((subject, connection))

    def link_of(self, subject: str = "bob") -> readers.Link | None:
        found = self.links.rows.get(("org", "team", _SOURCE, subject))
        return None if found is None else found[0]

    async def link(self, **fields: Any):
        body = {
            "org": "org",
            "namespace": "team",
            "name": "handbook",
            "connection_id": str(_BOB_CONNECTION),
        }
        # The request's own auth context, which the written row's actor comes from.
        set_current_auth(self.auth)
        try:
            return await link_module.handle_worker_link(WorkerLinkInput(**(body | fields)))
        finally:
            set_current_auth(None)

    async def unlink(self, **fields: Any):
        body = {"org": "org", "namespace": "team", "name": "handbook"}
        set_current_auth(self.auth)
        try:
            return await link_module.handle_worker_unlink(WorkerUnlinkInput(**(body | fields)))
        finally:
            set_current_auth(None)


@pytest.fixture
def team(monkeypatch) -> _Team:
    return _Team(monkeypatch)


@pytest.mark.asyncio
async def test_a_member_links_their_own_account_at_the_sources_selection(team) -> None:
    result = await team.link()
    assert result.status == "ok"
    link = team.link_of()
    assert link == readers.Link(1, _BOB_CONNECTION, 5, int(result.link_generation), True)
    _, origin = team.links.rows[("org", "team", _SOURCE, "bob")]
    assert origin == WriteOrigin("assistant", "session", "human:bob", "asserted")
    assert team.events == [
        "member",
        "source",
        "owner_standing",
        "member",
        "transaction",
        "approval",
        "account:alice",
        "account:bob",
    ]
    # The same link again is answered as it stands, so in-flight reads keep their scope.
    again = await team.link()
    assert again.link_generation == result.link_generation and team.links.writes == ["set"]


@pytest.mark.asyncio
async def test_a_reenrolled_account_relinks_over_the_old_link(team) -> None:
    first = await team.link()
    team.accounts[("bob", _BOB_CONNECTION)] = (_DIGEST, AccountState(6, True, _REALM))
    second = await team.link()
    assert second.status == "ok" and int(second.link_generation) > int(first.link_generation)
    assert team.link_of().connection_generation == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gap",
    [
        "not_found",
        "owner_only",
        "stored_mode",
        "paused",
        "own_source",
        "no_team_provision",
        "owner_standing",
        "approval_gone",
        "approval_revoked",
        "approval_without_team",
        "approval_without_live",
        "approval_generation",
        "owner_account_gone",
        "owner_account_generation",
        "owner_without_realm",
        "reader_account_missing",
        "reader_account_inactive",
        "reader_other_profile",
        "reader_other_realm",
        "reader_without_realm",
        "erasing",
    ],
)
async def test_every_gap_in_the_authority_a_read_needs_refuses_the_link(team, gap) -> None:
    owner = team.accounts[("alice", _OWNER_CONNECTION)]
    reader = team.accounts[("bob", _BOB_CONNECTION)]
    changes = {
        "not_found": lambda: setattr(team, "source", None),
        "owner_only": lambda: setattr(team, "source", _source(reader_policy="owner_only")),
        "stored_mode": lambda: setattr(team, "source", _source(mode="snapshot")),
        "paused": lambda: setattr(team, "source", _source(paused=True)),
        "own_source": lambda: setattr(team, "subject", "alice"),
        "no_team_provision": lambda: setattr(
            team.routes.permits, "side_effect", lambda w, o, d, mode, t: not t
        ),
        "owner_standing": lambda: setattr(team, "owner_stands", False),
        "approval_gone": lambda: setattr(team, "approval", None),
        "approval_revoked": lambda: setattr(team, "approval", WorkerApproval(7, LIVE, True, False)),
        "approval_without_team": lambda: setattr(
            team, "approval", WorkerApproval(7, LIVE, False, True)
        ),
        "approval_without_live": lambda: setattr(
            team, "approval", WorkerApproval(7, SNAPSHOT, True, True)
        ),
        "approval_generation": lambda: setattr(
            team, "approval", WorkerApproval(8, LIVE, True, True)
        ),
        "owner_account_gone": lambda: team.accounts.pop(("alice", _OWNER_CONNECTION)),
        "owner_account_generation": lambda: team.accounts.update(
            {("alice", _OWNER_CONNECTION): (_DIGEST, replace(owner[1], generation=10))}
        ),
        "owner_without_realm": lambda: team.accounts.update(
            {
                ("alice", _OWNER_CONNECTION): (_DIGEST, replace(owner[1], resource_space=None)),
                ("bob", _BOB_CONNECTION): (_DIGEST, replace(reader[1], resource_space=None)),
            }
        ),
        "reader_account_missing": lambda: team.accounts.pop(("bob", _BOB_CONNECTION)),
        "reader_account_inactive": lambda: team.accounts.update(
            {("bob", _BOB_CONNECTION): (_DIGEST, replace(reader[1], active=False))}
        ),
        "reader_other_profile": lambda: team.accounts.update(
            {("bob", _BOB_CONNECTION): ("d" * 64, reader[1])}
        ),
        "reader_other_realm": lambda: team.accounts.update(
            {("bob", _BOB_CONNECTION): (_DIGEST, replace(reader[1], resource_space="e" * 64))}
        ),
        "reader_without_realm": lambda: team.accounts.update(
            {("bob", _BOB_CONNECTION): (_DIGEST, replace(reader[1], resource_space=None))}
        ),
        "erasing": lambda: setattr(team, "erasing", True),
    }
    changes[gap]()
    assert (await team.link()).status == "denied"
    assert team.links.writes == [] and team.links.rows == {}


@pytest.mark.asyncio
async def test_a_member_links_only_their_own_account(team) -> None:
    # Alice's account, named by bob, is looked up as bob's: there is none.
    assert (await team.link(connection_id=str(_OWNER_CONNECTION))).status == "denied"
    assert "account:bob" in team.events and team.links.rows == {}


@pytest.mark.asyncio
async def test_the_owner_does_not_link_to_their_own_source(team) -> None:
    # Alice reads her source as its owner; a reader link of hers would be a second path.
    team.subject, team.auth = "alice", _auth("alice")
    assert (await team.link(connection_id=str(_OWNER_CONNECTION))).status == "denied"
    assert team.links.rows == {}


@pytest.mark.asyncio
async def test_a_refused_caller_learns_nothing_and_nothing_is_read(team, monkeypatch) -> None:
    team.subject = None
    team.routes = None
    monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", False)
    assert (await team.link()).status == "denied"
    assert (await team.unlink()).status == "denied"
    assert team.events == ["member", "member"]
    team.auth = None
    assert (await team.link()).status == "denied"
    assert (await team.unlink()).status == "denied"


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["setting", "routes"])
async def test_a_member_learns_the_deployment_serves_no_team_reads(team, monkeypatch, gap) -> None:
    if gap == "setting":
        monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", False)
    else:
        team.routes = None
    assert (await team.link()).status == "unavailable"
    assert team.events == ["member"]


@pytest.mark.asyncio
async def test_a_caller_who_loses_standing_during_the_reads_is_refused(team, monkeypatch) -> None:
    calls = 0

    async def member(auth, org, namespace) -> str:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise WorkerSetupRefused()
        return "bob"

    monkeypatch.setattr(link_module, "require_worker_member", member)
    assert (await team.link()).status == "denied"
    assert "transaction" not in team.events and team.links.rows == {}


@pytest.mark.asyncio
async def test_a_busy_row_or_a_lost_race_answers_overloaded(team, monkeypatch) -> None:
    team.busy = True
    assert (await team.link()).status == "overloaded"
    team.busy = False
    # Another link of bob's lands between the read and the write.
    original = team.links.current_on

    async def stale(conn, key, *, lock=False):
        current = await original(conn, key, lock=lock)
        team.links.rows[key.parameters()] = (
            readers.Link(1, _BOB_CONNECTION, 4, 99, False),
            None,
        )
        return current

    monkeypatch.setattr(link_module.readers, "current_on", stale)
    assert (await team.link()).status == "overloaded"


@pytest.mark.asyncio
async def test_an_unlink_that_loses_a_race_answers_overloaded(team, monkeypatch) -> None:
    await team.link()
    original = team.links.active_spelled_on

    async def stale(conn, org, namespace, source_id, spellings):
        # Bob links again between the unlink's read and its write.
        current = await original(conn, org, namespace, source_id, spellings)
        key = (org, namespace, source_id, "bob")
        row, rest = team.links.rows[key]
        team.links.rows[key] = (replace(row, link_generation=row.link_generation + 1), rest)
        return current

    monkeypatch.setattr(link_module.readers, "active_spelled_on", stale)
    assert (await team.unlink()).status == "overloaded"
    assert team.link_of().active


@pytest.mark.asyncio
async def test_a_reader_unlinks_themselves_and_reads_stop(team) -> None:
    linked = await team.link()
    team.events.clear()
    assert (await team.unlink()).status == "ok"
    link = team.link_of()
    assert link is not None and not link.active
    assert link.link_generation > int(linked.link_generation)
    # The caller check runs again after the source read; one's own link needs neither the
    # directory nor the administrator check.
    assert team.events == ["member", "source", "member", "transaction"]
    # Unlinking again, or with no link at all, answers ok and writes nothing.
    assert (await team.unlink()).status == "ok"
    assert team.links.writes == ["set", "revoke"]
    # A link after the unlink makes it active again.
    assert (await team.link()).status == "ok" and team.link_of().active


@pytest.mark.asyncio
async def test_an_administrator_unlinks_any_reader_and_a_member_cannot(team) -> None:
    await team.link()
    # Carol, a member but not an administrator, cannot unlink bob.
    team.subject, team.auth = "carol", _auth("carol")
    assert (await team.unlink(reader="bob")).status == "denied"
    assert team.link_of().active and team.links.writes == ["set"]
    # An administrator can, without touching the approval.
    team.subject, team.auth, team.admin = "dana", _auth("dana", Role.ADMIN), True
    team.events.clear()
    assert (await team.unlink(reader="bob")).status == "ok"
    assert not team.link_of().active
    assert team.events == [
        "member",
        "spellings",
        "admin",
        "source",
        "member",
        "spellings",
        "admin",
        "transaction",
    ]
    assert "approval" not in team.events
    # The unlinking administrator is the row's last writer.
    _, origin = team.links.rows[("org", "team", _SOURCE, "bob")]
    assert origin == WriteOrigin("assistant", "session", "human:dana", "asserted")


@pytest.mark.asyncio
async def test_a_capital_beyond_ascii_names_another_reader(team) -> None:
    # The directory folds ASCII letters only, so "Élodie" is not "élodie".
    team.subject, team.auth = "élodie@example.test", _auth("élodie@example.test")
    assert (await team.unlink(reader="Élodie@Example.test")).status == "denied"
    assert "admin" in team.events and team.links.writes == []


@pytest.mark.asyncio
async def test_an_administrator_unlinks_a_reader_named_by_a_verified_alias(team) -> None:
    await team.link()
    team.subject, team.auth, team.admin = "dana", _auth("dana", Role.ADMIN), True
    team.events.clear()
    assert (await team.unlink(reader="bob@example.test")).status == "ok"
    assert not team.link_of().active
    assert team.events.count("spellings") == 2
    # A reader naming themselves by an alias needs no administrator.
    team.subject, team.auth, team.admin = "bob", _auth(), False
    assert (await team.link()).status == "ok"
    assert (await team.unlink(reader="bob@example.test")).status == "ok"
    assert not team.link_of().active


def _erin_linked(team: _Team, subject: str = "erin@corp.example") -> None:
    """Erin, who signs in with an email, linked under it; and a stranger linked too."""
    for reader in (subject, "frank@corp.example"):
        team.links.rows[("org", "team", _SOURCE, reader)] = (
            readers.Link(1, _BOB_CONNECTION, 5, 41, True),
            None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "named",
    ["erin.personal@example.org", "ERIN@Corp.Example", "Erin.Personal@Example.org"],
    ids=["verified-alias", "other-case", "alias-other-case"],
)
async def test_an_email_reader_is_unlinked_by_any_verified_spelling_and_case(team, named) -> None:
    _erin_linked(team)
    team.subject, team.auth, team.admin = "dana", _auth("dana", Role.ADMIN), True
    assert (await team.unlink(reader=named)).status == "ok"
    assert not team.link_of("erin@corp.example").active
    # A stranger's link in the same collection is never matched.
    assert team.link_of("frank@corp.example").active
    assert team.links.writes == ["revoke"]


@pytest.mark.asyncio
async def test_a_link_stored_under_another_case_of_the_readers_subject_is_unlinked(
    team,
) -> None:
    _erin_linked(team, "Erin@Corp.Example")
    team.subject, team.auth, team.admin = "dana", _auth("dana", Role.ADMIN), True
    assert (await team.unlink(reader="erin@corp.example")).status == "ok"
    assert not team.link_of("Erin@Corp.Example").active
    assert team.link_of("frank@corp.example").active


@pytest.mark.asyncio
async def test_a_member_naming_another_reader_by_an_unrelated_spelling_needs_an_admin(
    team,
) -> None:
    _erin_linked(team)
    # Bob names Erin: no spelling of Erin is Bob's, so the administrator check refuses.
    assert (await team.unlink(reader="erin.personal@example.org")).status == "denied"
    assert "admin" in team.events
    assert team.link_of("erin@corp.example").active and team.links.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [None, "shared@example.test"], ids=["self", "shared-email"])
async def test_a_member_never_unlinks_another_account_sharing_a_verified_email(team, named) -> None:
    # Carol and Dave both carry one verified email, so the directory ties them.
    team.people += [["carol", "shared@example.test"], ["dave", "shared@example.test"]]
    for reader in ("Carol", "dave"):
        team.links.rows[("org", "team", _SOURCE, reader)] = (
            readers.Link(1, _BOB_CONNECTION, 5, 41, True),
            None,
        )
    team.subject, team.auth = "carol", _auth("carol")
    assert (await team.unlink(reader=named)).status == "ok"
    # Only the link under Carol's own subject, in any ASCII case, ends.
    assert not team.link_of("Carol").active
    assert team.link_of("dave").active
    assert team.links.writes == ["revoke"]


@pytest.mark.asyncio
async def test_an_administrator_sharing_a_verified_email_unlinks_everyone_it_names(
    team,
) -> None:
    team.people += [["carol", "shared@example.test"], ["dave", "shared@example.test"]]
    for reader in ("carol", "dave"):
        team.links.rows[("org", "team", _SOURCE, reader)] = (
            readers.Link(1, _BOB_CONNECTION, 5, 41, True),
            None,
        )
    team.subject, team.auth, team.admin = "carol", _auth("carol", Role.ADMIN), True
    assert (await team.unlink(reader="shared@example.test")).status == "ok"
    assert not team.link_of("carol").active and not team.link_of("dave").active


@pytest.mark.asyncio
async def test_a_link_to_an_older_selection_than_the_stored_one_answers_overloaded(
    team,
) -> None:
    # A link row a later read of the source wrote at a newer selection: the store never
    # moves it back, so the write lands nothing.
    team.links.rows[("org", "team", _SOURCE, "bob")] = (
        readers.Link(2, _BOB_CONNECTION, 5, 41, True),
        None,
    )
    assert (await team.link()).status == "overloaded"
    assert team.link_of() == readers.Link(2, _BOB_CONNECTION, 5, 41, True)


@pytest.mark.asyncio
async def test_unlink_refuses_an_unknown_source_and_works_with_team_reads_off(
    team, monkeypatch
) -> None:
    await team.link()
    monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", False)
    assert (await team.unlink(name="other")).status == "denied"
    assert (await team.unlink()).status == "ok" and not team.link_of().active
    team.routes = None
    assert (await team.unlink()).status == "unavailable"


@pytest.mark.asyncio
async def test_unlink_during_an_erasure_does_not_answer_ok(team) -> None:
    await team.link()
    team.erasing = True
    assert (await team.unlink()).status == "denied"
    assert team.link_of().active


def test_the_ops_are_experimental_viewer_ops_refused_to_narrow_tokens() -> None:
    link = OPERATIONS_BY_NAME["knowledge.source.worker_link"]
    unlink = OPERATIONS_BY_NAME["knowledge.source.worker_unlink"]
    for op in (link, unlink):
        assert (op.required_role, op.audit, op.maturity) == (Role.VIEWER, True, "experimental")
        assert op.name in NARROW_REFUSED_OPS
    assert (link.idempotent, unlink.idempotent) == (False, True)
    body = SimpleNamespace(user_id="-", session_id="-")
    try:
        for token in ({"read_user_id": "u1"}, {"read_scope": "own_user"}):
            with pytest.raises(AuthInsufficientError, match="namespace-scoped token"):
                gates.read_scope(link, replace(_auth(), **token), body)
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)


def test_an_unlink_names_a_reader_or_the_caller() -> None:
    body = {"org": "org", "namespace": "team", "name": "handbook"}
    assert WorkerUnlinkInput(**body).reader is None
    assert WorkerUnlinkInput(**body, reader="Élodie@Example.test").reader == "Élodie@Example.test"
    # Postgres text holds no NUL, so a control character is refused before any read.
    for reader in ("", "bob\x00", "bob\nalice", "bob\x7f"):
        with pytest.raises(ValueError):
            WorkerUnlinkInput(**body, reader=reader)
    with pytest.raises(ValueError):
        WorkerLinkInput(**body, connection_id="not-a-uuid")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("active", "role", "stands"),
    [
        (True, Role.WRITER, True),
        (True, Role.ADMIN, True),
        (True, Role.VIEWER, False),
        (True, None, False),
        (False, Role.WRITER, False),
    ],
)
async def test_a_team_read_needs_the_owners_directory_standing_and_writer_grant(
    monkeypatch, active, role, stands
) -> None:
    from server.knowledge.app import connected_accounts, mcp_worker_pg_directory

    async def standing(org, subject, since) -> None:
        assert (org, subject) == ("org", "alice")
        if not active:
            raise connected_accounts.OwnerUnavailable()

    grants = AsyncMock(return_value=role)
    evicted = Mock()
    monkeypatch.setattr(connected_accounts, "_standing", standing)
    monkeypatch.setattr(connected_accounts.authz, "grant_role_for", grants)
    monkeypatch.setattr(connected_accounts.aliases, "invalidate", evicted)
    assert await connected_accounts.team_owner_standing(_source()) is stands
    assert grants.await_count == (1 if active else 0)
    # Read at every check of a live read, it leaves the alias cache alone.
    evicted.assert_not_called()
    # It is the check the live directory makes of the owner.
    routes = Mock(spec=WorkerRoutes)
    directory = mcp_worker_pg_directory.live_directory(routes)
    assert directory.owner_standing is connected_accounts.team_owner_standing


@pytest.mark.asyncio
async def test_a_reader_naming_themselves_in_another_case_needs_no_administrator(team) -> None:
    await team.link()
    team.events.clear()
    assert (await team.unlink(reader="BOB")).status == "ok"
    assert not team.link_of().active
