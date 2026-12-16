"""The person behind a credential (`person_behind`) and whether a namespace is the caller's
own (`caller_owns`, `creator_owns`, `namespace_is_own`)."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import own_namespace as own
from server.auth.jwt import AuthInfo
from server.auth.service_accounts import RegistryUnreadable, SACreator
from server.identity.app import namespace as namespace_app
from server.settings import settings

ORG = "acme"
ANA = "ana@example.com"
PERSONAL = "personal-ana"
SSO = "u-ana-0123abcd"


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _auth(subject: str = ANA, *, sa: bool = False, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(), roles=(), is_service_account=sa, **fields
    )


def sign_in(subject: str = ANA) -> AuthInfo:
    return _auth(subject, session_id="sess-1", first_party=True)


def personal_token(creator: str = ANA) -> AuthInfo:
    """`me/personal_tokens.create`: a service account that reads as its creator."""
    return _auth("sa:ana-agent", sa=True, creator=creator, reads_as_creator=True)


def standard_token(creator: str = ANA) -> AuthInfo:
    """A dashboard Standard token: a service account its creator made."""
    return _auth("sa:ana-ci", sa=True, creator=creator)


def child_of_personal_token() -> AuthInfo:
    """A token delegated from a personal token: `reads_as_creator` is never inherited."""
    return _auth("sa:ana-child", sa=True, creator=ANA, parents=("jti-1",))


def root_user_token(subject: str = ANA) -> AuthInfo:
    """`loom mint-token --subject ana@... --user-token`."""
    return _auth(subject)


def default_cli_token(subject: str = ANA) -> AuthInfo:
    """`loom mint-token --subject ana@...`: a service account by default."""
    return _auth(subject, sa=True)


def _registry(monkeypatch: pytest.MonkeyPatch, creator: SACreator | None | Exception) -> list[str]:
    asked: list[str] = []

    async def read(org: str, subject: str, **_: Any) -> SACreator | None:
        asked.append(subject)
        if isinstance(creator, Exception):
            raise creator
        return creator

    monkeypatch.setattr(own, "read_sa_creator", read)
    return asked


@pytest.mark.parametrize(
    ("auth", "person"),
    [
        (None, ""),
        (sign_in(), ANA),
        (personal_token(), ANA),
        (standard_token(), ""),
        (_auth("sa:admin-ci", sa=True, creator="admin@example.com"), ""),  # admin-minted
        (child_of_personal_token(), ""),
        (root_user_token(), ANA),
        (default_cli_token(), ""),
        (_auth(ANA, impersonated_by="admin@example.com"), ""),
        (_auth(ANA, agent_principal="agent-1"), ""),
        (_auth(ANA, read_user_id="end-user-1"), ""),
    ],
)
def test_person_behind_follows_the_reader_rule(auth: AuthInfo | None, person: str) -> None:
    assert own.person_behind(auth) == person


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "owner", "auth", "expected"),
    [
        (ANA, ANA, sign_in(), True),  # self sign-up: named after its owner
        (PERSONAL, ANA, sign_in(), True),
        (PERSONAL, ANA, sign_in("bob@example.com"), False),
        (SSO, ANA, sign_in(), True),
        (SSO, ANA, sign_in("ANA@Example.com"), True),  # owner matched in any case
        ("agent-x", "agent-x", sign_in("agent-x"), True),  # a claimed agent sign-up
        (PERSONAL, ANA, personal_token(), True),
        (PERSONAL, ANA, standard_token(), False),
        (PERSONAL, ANA, child_of_personal_token(), False),
        (PERSONAL, ANA, root_user_token(), True),
        ("team", ANA, sign_in(), False),  # owned, but neither personal nor named after her
        (PERSONAL, "", sign_in(), False),  # no owner on the row
        (PERSONAL, ANA, None, False),
        (PERSONAL, ANA, _auth(""), False),  # a caller with no subject
    ],
)
async def test_caller_owns_for_a_person(
    monkeypatch: pytest.MonkeyPatch, namespace: str, owner: str, auth: Any, expected: bool
) -> None:
    asked = _registry(monkeypatch, None)
    assert await own.caller_owns(ORG, namespace, owner, auth) is expected
    assert asked == []  # a person or a delegated token never reads the registry


@pytest.mark.asyncio
async def test_admin_minted_token_is_not_own_in_the_admins_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch, None)
    admin = "admin@example.com"
    minted = _auth("sa:admin-ci", sa=True, creator=admin)
    assert await own.caller_owns(ORG, "personal-admin", admin, minted) is False


@pytest.mark.asyncio
async def test_default_cli_service_account_token_is_not_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch, None)
    assert await own.caller_owns(ORG, PERSONAL, ANA, default_cli_token()) is False


@pytest.mark.asyncio
async def test_agent_signup_account_owns_its_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _registry(monkeypatch, SACreator(subject="agent-x", inherits=False, kind="agent"))
    agent = _auth("sa:agent-x", sa=True)
    assert await own.caller_owns(ORG, "agent-x", "agent-x", agent) is True
    assert await own.caller_owns(ORG, "other", "agent-x", agent) is False
    # Only the namespace named after its owner can be the account's: no read for the other.
    assert asked == ["sa:agent-x"]


@pytest.mark.asyncio
async def test_undelegated_service_account_is_not_own(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, SACreator(subject=ANA, inherits=True))
    assert await own.caller_owns(ORG, PERSONAL, ANA, _auth("sa:ana-ci", sa=True)) is False


@pytest.mark.asyncio
async def test_registry_unreadable_is_not_own(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, RegistryUnreadable("down"))
    agent = _auth("sa:agent-x", sa=True)
    assert await own.caller_owns(ORG, "agent-x", "agent-x", agent) is False


@pytest.mark.asyncio
async def test_auth_off_owns_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert await own.caller_owns(ORG, "team", "", None) is True


@pytest.mark.asyncio
async def test_creator_owns_a_standard_token_in_its_creators_personal_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch, SACreator(subject=ANA, inherits=True))
    standard = _auth("sa:ana-ci", sa=True)
    assert await own.creator_owns(ORG, PERSONAL, ANA, standard) is True
    # A teammate's token there names another creator.
    _registry(monkeypatch, SACreator(subject="bob@example.com", inherits=True))
    assert await own.creator_owns(ORG, PERSONAL, ANA, standard) is False


@pytest.mark.asyncio
async def test_creator_owns_a_default_cli_token_naming_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _registry(monkeypatch, None)
    assert await own.creator_owns(ORG, PERSONAL, ANA, default_cli_token()) is True
    assert asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["person", "personal_token", "agent", "unreadable", "auth_off", "no_subject"]
)
async def test_creator_owns_is_false(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    auth = _auth("sa:ana-ci", sa=True)
    registry: SACreator | None | Exception = SACreator(subject=ANA, inherits=True)
    if case == "person":
        auth = sign_in()
    elif case == "personal_token":
        auth = personal_token()  # it is own, so `caller_owns` answers
    elif case == "agent":
        registry = SACreator(subject=ANA, inherits=False, kind="agent")
    elif case == "unreadable":
        registry = RegistryUnreadable("down")
    elif case == "auth_off":
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    else:
        auth = _auth("", sa=True)
    _registry(monkeypatch, registry)
    assert await own.creator_owns(ORG, PERSONAL, ANA, auth) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"owner_email": ANA, "active": 1}, True),
        (None, False),  # never registered
        ({"owner_email": ANA, "active": 0}, False),  # soft-deleted
        (RuntimeError("down"), False),
    ],
)
async def test_namespace_is_own_reads_the_directory_row(
    monkeypatch: pytest.MonkeyPatch, row: Any, expected: bool
) -> None:
    async def fetch_row(org: str, namespace: str, **_: Any) -> Any:
        if isinstance(row, Exception):
            raise row
        return row

    monkeypatch.setattr(namespace_app.namespaces_repo, "fetch_row", fetch_row)
    assert await namespace_app.namespace_is_own(ORG, PERSONAL, sign_in()) is expected
