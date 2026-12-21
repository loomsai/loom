"""`copy_rule_standing.standing` and `authz.claims_reach`: whether a copy rule's owner
still reaches both namespaces with no token, decided from the directory, the revocation
list and the owner's grants by the law a request takes.

The directory, the alias read, the revocation cutoffs and the provisioning check are
stand-ins; the grant decision is the real `authz.claims_reach` over a recording client
that answers the grant read from the grants a test gives the owner.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.auth import aliases, authz, fail_closed, login, revocation, scim
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthorizationClaims
from server.core.errors import BackendUnavailableError, IdentityIncompleteError
from server.memory.app import copy_rule_standing
from server.memory.app.copy_rule_standing import standing
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG, OWNER, EMAIL, SOURCE, TEAM = "acme", "alice", "alice@example.com", "notes", "team"
# The consent, to the microsecond as a save stores it, and its unix second.
CONSENT, ISSUED = datetime(2031, 5, 7, 12, 0, 0, 250_000), 1935921600


class _Directory:
    def __init__(self, world: Any) -> None:
        self.world = world

    async def is_restricted(self, org: str, namespace: str) -> bool:
        assert org == ORG
        self.world.asked.append(namespace)
        if self.world.directory_down:
            raise ClassificationUnavailable("the restricted set could not be read")
        return namespace in self.world.restricted

    def code_entry(self, org: str, namespace: str) -> None:
        return None

    async def is_repository(self, org: str, namespace: str, **_: bool) -> bool:
        return False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A deployment with sign-in on where `alice`, also known by her verified email,
    holds `grants` (namespace to role, each stored under `granted_as`). `ch.calls` holds
    every statement, `asked` each namespace the directory was asked about, and `claims`
    the claims each provisioning check got."""
    state = SimpleNamespace(
        grants={SOURCE: "viewer", TEAM: "writer"},
        granted_as=OWNER,
        spellings=[OWNER, EMAIL],
        cutoffs={},
        revoked_in=[],
        deactivated=False,
        restricted=set(),
        directory_down=False,
        grants_down=False,
        asked=[],
        claims=[],
        ch=RecordingCH(strict=False),
    )

    def grant_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if state.grants_down:
            raise ConnectionError("the grant read failed")
        held = state.granted_as in params["subs"] and params["ns"] in state.grants
        return [{"role": state.grants[params["ns"]]}] if held else []

    state.ch.on("FROM loom.namespace_grants", grant_rows)
    state.ch.install(monkeypatch)

    async def verified_spellings(org: str, subject: str) -> list[str]:
        assert (org, subject) == (ORG, OWNER)
        return list(state.spellings)

    async def read_aliases(org: str, subject: str, ch: Any) -> list[str]:
        assert (org, subject) == (ORG, OWNER)
        return list(state.spellings)

    async def cutoffs(subjects: list[str], *, org: str = "") -> dict[str, int | None]:
        state.revoked_in.append(org)
        return {s: c for s, c in state.cutoffs.items() if s in subjects}

    async def refuses_auth(auth: AuthorizationClaims, *, org: str | None = None) -> bool:
        state.claims.append(auth)
        return state.deactivated

    async def held(org: str | None, auth: Any) -> None:
        return None

    directory = _Directory(state)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(copy_rule_standing, "directory", lambda: directory)
    monkeypatch.setattr(authz, "directory", lambda: directory)
    monkeypatch.setattr(aliases, "verified_spellings", verified_spellings)
    monkeypatch.setattr(aliases, "read_aliases", read_aliases)
    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    monkeypatch.setattr(scim, "refuses_auth", refuses_auth)
    monkeypatch.setattr("server.auth.tenancy.ensure_held", held)
    # The spellings the gate keeps for a subject start and end empty.
    aliases.invalidate_org(ORG)
    yield state
    aliases.invalidate_org(ORG)


async def answer(**over: Any) -> str:
    args = {"org": ORG, "owner": OWNER, "source": SOURCE, "destination": TEAM, **over}
    return await standing(consented_at=CONSENT, **args)


def grant_reads(world: Any) -> list[str]:
    """The namespace of each grant read made, in order."""
    return [s.params["ns"] for s in world.ch.statements("FROM loom.namespace_grants")]


async def test_the_claims_carry_no_namespace_no_role_and_the_consent_time(world: Any) -> None:
    assert await answer() == "ok"
    assert world.claims and all(
        claims
        == AuthorizationClaims(
            subject=OWNER,
            org=ORG,
            namespaces=(),
            roles=(),
            is_service_account=False,
            issued_at=ISSUED,
        )
        for claims in world.claims
    )
    assert grant_reads(world) == [SOURCE, TEAM]


async def test_a_grant_under_another_verified_spelling_admits(world: Any) -> None:
    world.granted_as = EMAIL
    assert await answer() == "ok"
    # A spelling the directory no longer ties to the owner holds nothing of hers, though
    # the gate's own read of her spellings was kept a moment ago.
    world.spellings = [OWNER]
    assert await aliases.subject_aliases(ORG, OWNER) == [OWNER, EMAIL]
    assert await answer() == "owner_lost_access"
    # And a spelling tied since that read admits at once.
    world.spellings = [OWNER, EMAIL]
    assert await aliases.subject_aliases(ORG, OWNER) == [OWNER]
    assert await answer() == "ok"


async def test_a_revocation_of_an_unverified_spelling_reaches_the_owner(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revocation is written under every spelling of its subject, an unverified email
    and an email's lower case included (`aliases.spellings`), so the read by the owner's
    verified spellings finds the row of her handle."""

    async def rows(
        org: str, subject: str, ch: Any, *, verified: bool = True, conn: Any = None
    ) -> list[Any]:
        return [] if verified else [{"owner_email": OWNER, "contact_email": "al@example.com"}]

    monkeypatch.setattr(aliases, "_rows", rows)
    world.spellings = [OWNER]
    written = await aliases.spellings(ORG, "Al@Example.com")
    assert written == ["Al@Example.com", "al@example.com", OWNER]
    world.cutoffs = dict.fromkeys(written)
    assert await answer() == "owner_revoked"


@pytest.mark.parametrize("restricted", [SOURCE, TEAM])
async def test_restricted_is_decided_before_any_grant_is_read(world: Any, restricted: str) -> None:
    world.restricted = {restricted}
    world.grants = {}
    assert await answer() == "restricted"
    assert grant_reads(world) == [] and world.claims == []
    assert world.ch.calls == []
    # The same owner on standard namespaces is decided by her grants.
    world.restricted = set()
    assert await answer() == "owner_lost_access"
    assert grant_reads(world) == [SOURCE]


async def test_an_unreadable_directory_is_unverified_not_restricted(world: Any) -> None:
    world.directory_down = True
    assert await answer() == "unverified"
    assert world.asked == [SOURCE] and world.ch.calls == []
    world.directory_down = False
    assert await answer() == "ok"


async def test_a_revocation_after_the_consent_is_owner_revoked(world: Any) -> None:
    for subject in (OWNER, EMAIL):
        for cutoff in (None, ISSUED + 1):
            world.cutoffs = {subject: cutoff}
            assert await answer() == "owner_revoked", (subject, cutoff)
    assert grant_reads(world) == []
    # A cutoff at or before the consent leaves an owner who signed in again since, and a
    # revocation of somebody else is not hers.
    for cutoffs in ({OWNER: ISSUED}, {EMAIL: ISSUED - 3600}, {"bob": None}):
        world.cutoffs = cutoffs
        assert await answer() == "ok", cutoffs


async def test_the_owners_revocations_are_read_in_the_rules_org(world: Any) -> None:
    """The org's own SCIM revocation of the owner counts as her own row there."""
    assert await answer() == "ok"
    assert world.revoked_in == [ORG]


async def test_a_deactivated_owner_is_owner_revoked(world: Any) -> None:
    world.deactivated = True
    assert await answer() == "owner_revoked"
    assert grant_reads(world) == [] and len(world.claims) == 1
    world.deactivated = False
    assert await answer() == "ok"


async def test_an_unread_grant_map_is_unverified_not_lost_access(world: Any) -> None:
    world.grants_down = True
    assert await answer() == "unverified"
    world.grants_down = False
    world.grants = {}
    assert await answer() == "owner_lost_access"


@pytest.mark.parametrize(
    "failure",
    [
        login.SignInUnavailable("the directory could not be read"),
        BackendUnavailableError("the provisioning state could not be read"),
        # A server error the client raises as the driver gave it.
        DatabaseError("Code: 60. Unknown table expression identifier"),
    ],
)
async def test_a_failed_read_is_unverified_and_names_no_cause(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    async def down(*args: Any, **kw: Any) -> Any:
        raise failure

    for module, name in (
        (aliases, "verified_spellings"),
        (revocation, "cutoffs"),
        (authz, "check_acted_for"),
        (authz, "claims_reach"),
    ):
        with monkeypatch.context() as patch, caplog.at_level("WARNING"):
            caplog.clear()
            patch.setattr(module, name, down)
            assert await answer() == "unverified", name
            assert type(failure).__name__ in caplog.text and str(failure) not in caplog.text
    assert await answer() == "ok"


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        ({SOURCE: "viewer", TEAM: "viewer"}, "owner_lost_access"),
        ({SOURCE: "viewer", TEAM: "writer"}, "ok"),
        ({SOURCE: "admin", TEAM: "admin"}, "ok"),
        ({TEAM: "writer"}, "owner_lost_access"),
        ({SOURCE: "viewer"}, "owner_lost_access"),
    ],
)
async def test_viewer_on_the_destination_is_not_enough(
    world: Any, grants: dict[str, str], expected: str
) -> None:
    world.grants = grants
    assert await answer() == expected


async def test_sign_in_off_is_unverified(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert await answer() == "unverified"
    # Decided first: nothing is asked of the directory or the store.
    assert world.asked == [] and world.ch.calls == [] and world.claims == []


async def test_claims_reach_answers_true_false_and_none(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = AuthorizationClaims(
        subject=OWNER, org=ORG, namespaces=(), roles=(), is_service_account=False
    )
    assert await authz.claims_reach(owner, ORG, SOURCE) is True
    assert await authz.claims_reach(owner, ORG, TEAM, Role.WRITER) is True
    assert await authz.claims_reach(owner, ORG, SOURCE, Role.WRITER) is False
    assert await authz.claims_reach(owner, ORG, "elsewhere") is False
    assert await authz.claims_reach(owner, "another-org", SOURCE) is False
    # A refusal after a read it needed failed is None, and the next call starts clean.
    world.grants_down = True
    assert await authz.claims_reach(owner, ORG, SOURCE) is None
    world.grants_down = False
    assert await authz.claims_reach(owner, ORG, SOURCE) is True
    assert await authz.claims_reach(owner, ORG, SOURCE, Role.ADMIN) is False

    async def refuse(error: Exception) -> bool | None:
        async def check(*args: Any, **kw: Any) -> None:
            fail_closed.note_unreadable() if isinstance(error, PermissionError) else None
            raise error

        monkeypatch.setattr(authz, "_check_claims", fail_closed.marks_unverified(check))
        return await authz.claims_reach(owner, ORG, SOURCE)

    assert await refuse(PermissionError("refused after an unread grant")) is None
    assert await refuse(IdentityIncompleteError("no namespace named")) is False
    # Any other error is the caller's to handle.
    with pytest.raises(BackendUnavailableError):
        await refuse(BackendUnavailableError("the grants could not be read"))


async def test_one_check_makes_a_fixed_number_of_reads(world: Any) -> None:
    """Stress: the statements of one check do not grow with the owner's grants."""

    async def statements(count: int) -> int:
        world.grants = {f"namespace-{n:03d}": "writer" for n in range(count - 2)}
        world.grants.update({SOURCE: "viewer", TEAM: "writer"})
        world.ch.calls.clear()
        assert await answer() == "ok"
        return len(world.ch.calls)

    few, many = await statements(2), await statements(500)
    assert few == many, (few, many)
    assert grant_reads(world) == [SOURCE, TEAM]
