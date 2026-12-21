"""Who may set a namespace's recording switch (`conversation.set_logging`): an admin of the
namespace, or a writer in a namespace that is their own. A token whose maker owns the
namespace, but which is not that person, is told it needs a "My coding agent" token; anyone
else, that only an admin may."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import own_namespace
from server.auth.jwt import AuthInfo
from server.auth.service_accounts import SACreator
from server.core.errors import AuthInsufficientError
from server.identity.app import conversation_logging
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.api.models_conversations import ConversationSetLoggingInput
from server.knowledge.app import conversations as handlers
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.principals import acting_as

ORG = "acme"
ANA = "ana@example.com"
PERSONAL = "personal-ana"
TEAM = "team-api"
NOT_ADMIN = f"only an admin of '{TEAM}' can turn its recording on or off"


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _auth(subject: str = ANA, *, sa: bool = False, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(), roles=(), is_service_account=sa, **fields
    )


def sign_in() -> AuthInfo:
    return _auth(session_id="sess-1", first_party=True)


def personal_token() -> AuthInfo:
    """A "My coding agent" token (`me/personal_tokens.create`): it reads as its creator."""
    return _auth("sa:ana-agent", sa=True, creator=ANA, reads_as_creator=True)


def standard_token() -> AuthInfo:
    """A Standard dashboard token Ana made: a service account, its own writer."""
    return _auth("sa:ana-ci", sa=True, creator=ANA)


def default_cli_token() -> AuthInfo:
    """`loom mint-token --subject ana@example.com`: a service account by default."""
    return _auth(sa=True)


class _Namespace:
    """The directory rows the check reads, the admin answer it gets, and what it wrote."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, admin: bool | None = False) -> None:
        self.rows: dict[str, dict[str, Any]] = {
            PERSONAL: {"namespace": PERSONAL, "owner_email": ANA, "active": True},
            TEAM: {"namespace": TEAM, "owner_email": ANA, "active": True},
        }
        self.read: list[str] = []
        self.written: list[tuple[str, bool]] = []
        self.unverified = 0

        async def row_reach(org: str, namespace: str, role: Any) -> bool | None:
            return admin

        async def fetch_row(org: str, namespace: str, **_: Any) -> dict[str, Any] | None:
            self.read.append(namespace)
            return self.rows.get(namespace)

        async def set_logging(org: str, namespace: str, enabled: bool) -> int:
            self.written.append((namespace, enabled))
            return 1_800_000_000_000

        async def standard_creator(org: str, subject: str, **_: Any) -> SACreator:
            return SACreator(subject=ANA, inherits=True)

        def note() -> None:
            self.unverified += 1

        monkeypatch.setattr(conversation_logging, "row_reach", row_reach)
        monkeypatch.setattr(namespaces_repo, "fetch_row", fetch_row)
        monkeypatch.setattr(handlers, "set_conversation_logging", set_logging)
        monkeypatch.setattr(own_namespace, "read_sa_creator", standard_creator)
        monkeypatch.setattr(conversation_logging, "note_answered_unverified", note)

    async def set(self, auth: AuthInfo, namespace: str, enabled: bool = True) -> Any:
        with acting_as(auth):
            return await handlers.handle_conversation_set_logging(
                ConversationSetLoggingInput(org=ORG, namespace=namespace, enabled=enabled)
            )


def test_the_op_admits_a_writer_and_its_handler_decides() -> None:
    assert OPERATIONS_BY_NAME["conversation.set_logging"].required_role.name == "WRITER"


@pytest.mark.asyncio
async def test_an_admin_sets_it_without_a_directory_read(monkeypatch: pytest.MonkeyPatch) -> None:
    ns = _Namespace(monkeypatch, admin=True)
    out = await ns.set(_auth("admin@example.com"), TEAM, enabled=False)
    assert (out.namespace, out.enabled, out.set_at) == (TEAM, False, 1_800_000_000_000)
    assert ns.read == [] and ns.written == [(TEAM, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [sign_in(), personal_token()], ids=["sign-in", "personal-token"])
async def test_a_writer_sets_it_in_their_own_namespace(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo
) -> None:
    ns = _Namespace(monkeypatch)
    for enabled in (True, False):
        out = await ns.set(auth, PERSONAL, enabled)
        assert (out.enabled, out.set_at) == (enabled, 1_800_000_000_000)
    assert ns.written == [(PERSONAL, True), (PERSONAL, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth", [standard_token(), default_cli_token()], ids=["standard", "default-cli"]
)
async def test_a_token_that_is_not_the_owner_is_told_to_use_a_personal_token(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo
) -> None:
    ns = _Namespace(monkeypatch)
    with pytest.raises(AuthInsufficientError) as refused:
        await ns.set(auth, PERSONAL)
    assert str(refused.value).startswith(conversation_logging.TOKEN_IS_NOT_YOU)
    assert ns.written == [] and ns.unverified == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth",
    [sign_in(), personal_token(), standard_token(), _auth("ben@example.com")],
    ids=["owner", "owner-personal-token", "owner-standard-token", "teammate"],
)
async def test_a_shared_namespace_is_its_admins(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo
) -> None:
    """team-api's owner_email is Ana's, but its name is neither personal nor hers: only an
    admin sets its switch, whatever token Ana holds."""
    ns = _Namespace(monkeypatch)
    with pytest.raises(AuthInsufficientError) as refused:
        await ns.set(auth, TEAM)
    assert str(refused.value).startswith(NOT_ADMIN)
    assert ns.written == []


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [None, {"owner_email": ANA, "active": False}])
async def test_an_unregistered_or_deleted_namespace_is_nobodys_own(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None
) -> None:
    ns = _Namespace(monkeypatch)
    if row is None:
        del ns.rows[PERSONAL]
    else:
        ns.rows[PERSONAL] = row
    with pytest.raises(AuthInsufficientError):
        await ns.set(sign_in(), PERSONAL)
    assert ns.written == []


@pytest.mark.asyncio
async def test_an_unread_admin_check_refuses_as_the_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ns = _Namespace(monkeypatch, admin=None)
    with pytest.raises(AuthInsufficientError):
        await ns.set(_auth("ben@example.com"), TEAM)
    assert ns.unverified == 1
    # The owner is still admitted: own does not depend on the admin check.
    await ns.set(sign_in(), PERSONAL)
    assert ns.written == [(PERSONAL, True)]
