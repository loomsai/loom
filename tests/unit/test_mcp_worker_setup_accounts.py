"""A collection member lists the profiles it approves, with their own account on each."""

from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from server.auth.jwt import AuthInfo
from server.knowledge.api.models_worker_setup import WorkerAccountsInput
from server.knowledge.app import mcp_worker_approval as approval
from server.knowledge.app import mcp_worker_setup_accounts as setup
from server.knowledge.app.mcp_worker_routes import WorkerProfile, open_worker_routes
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.test_mcp_worker_routes import _route

_LIVE = frozenset({"live"})


def _auth() -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org="org",
        namespaces=("team",),
        roles=(Role.VIEWER,),
        is_service_account=False,
        session_id="session",
        agent_principal="agent:assistant",
    )


class _Caller:
    """`require_worker_member`'s collaborators, faked; `in_scope` answers each role check."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.roles: list[Role] = []
        self.in_scope = [True]
        self.protected = True

        async def row_in_scope(org, namespace, role):
            self.roles.append(role)
            return self.in_scope.pop(0) if len(self.in_scope) > 1 else self.in_scope[0]

        monkeypatch.setattr(setup, "current_auth", _auth)
        monkeypatch.setattr(approval, "protected_for", lambda auth: self.protected)
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
        monkeypatch.setattr(approval.session_admission, "require", AsyncMock())
        monkeypatch.setattr(approval.authz, "row_in_scope", row_in_scope)
        monkeypatch.setattr(
            approval.connected_accounts, "own_subject", AsyncMock(return_value=("org", "alice"))
        )


class _Store:
    """`member_page` over approval and account rows, as its statement reads them."""

    def __init__(self, approved: dict, accounts: list) -> None:
        self.approved = approved
        # (subject, worker, digest, connection_id, generation, active), oldest write first
        self.accounts = accounts
        self.calls: list[tuple] = []

    async def member_page(self, org, namespace, subject, *, after, limit):
        self.calls.append((org, namespace, subject, after, limit))
        found = {}
        for worker, digest in sorted(self.approved):
            row = self.approved[(worker, digest)]
            if not row.active or (after is not None and (worker, digest) <= after):
                continue
            own = [a for a in self.accounts if a[:3] == (subject, worker, digest)]
            own.sort(key=lambda a: a[5])  # stable: the linked one written last, else the last
            account = approvals.MemberAccount(*own[-1][3:]) if own else None
            found[(worker, digest)] = approvals.MemberApproval(row.modes, row.team_access, account)
        return dict(list(found.items())[:limit])


def _routes(*profiles: tuple[UUID, str, frozenset, bool]):
    base = _route()
    return tuple(
        replace(base, worker_id=worker, profiles=(WorkerProfile("org", digest, modes, team),))
        for worker, digest, modes, team in profiles
    )


def _install(monkeypatch, store: _Store, directory) -> None:
    monkeypatch.setattr(setup.approvals, "member_page", AsyncMock(side_effect=store.member_page))
    monkeypatch.setattr(setup, "current_routes", lambda: directory)


_ONE, _TWO, _THREE, _FOUR = (UUID(int=n) for n in (1, 2, 3, 4))
_A = approvals.WorkerApproval


def test_the_op_is_a_read_only_viewer_op() -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.worker_accounts"]
    assert op.required_role == Role.VIEWER and op.idempotent and not op.audit
    assert op.maturity == "experimental" and op.read_only


@pytest.mark.asyncio
async def test_a_member_sees_only_approved_provisioned_profiles_with_their_own_account(
    monkeypatch,
) -> None:
    caller = _Caller(monkeypatch)
    team_live = frozenset({"live", "snapshot"})
    routes = _routes(
        (_ONE, "a" * 64, team_live, True),  # approved, with alice's account
        (_TWO, "b" * 64, _LIVE, False),  # never approved
        (_THREE, "c" * 64, _LIVE, False),  # approved only for a mode no longer provisioned
    )
    store = _Store(
        {
            (_ONE, "a" * 64): _A(2**53 + 1, approvals.LIVE | approvals.REFRESH, True, True),
            (_THREE, "c" * 64): _A(4, approvals.SNAPSHOT, False, True),
            (_FOUR, "d" * 64): _A(5, approvals.LIVE, False, True),  # removed from the provision
        },
        [
            ("alice", _ONE, "a" * 64, UUID(int=10), 3, False),
            ("alice", _ONE, "a" * 64, UUID(int=11), 2**53 + 3, True),
            ("bob", _ONE, "a" * 64, UUID(int=12), 9, True),
            ("bob", _FOUR, "d" * 64, UUID(int=13), 9, True),
        ],
    )
    async with open_worker_routes(routes) as directory:
        _install(monkeypatch, store, directory)
        page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "ok" and page.next_page is None
    (profile,) = page.profiles
    assert (profile.worker_id, profile.profile_digest) == (_ONE, "a" * 64)
    assert profile.approved_modes == ["live"] and profile.approved_team_access
    assert not profile.enrollment_configured
    assert profile.account_linked and profile.connection_id == UUID(int=11)
    body = page.model_dump_json()
    assert '"connection_generation":"9007199254740995"' in body
    # No approval generation, other subject's account or route detail reaches the member.
    for hidden in ("9007199254740993", str(UUID(int=12)), "worker.example"):
        assert hidden not in body
    assert {call[2] for call in store.calls} == {"alice"}
    assert caller.roles == [Role.VIEWER, Role.VIEWER]


@pytest.mark.asyncio
async def test_without_an_own_account_the_generation_is_zero(monkeypatch) -> None:
    _Caller(monkeypatch)
    store = _Store(
        {(_ONE, "a" * 64): _A(7, approvals.LIVE, True, True)},
        [("bob", _ONE, "a" * 64, UUID(int=12), 9, True)],
    )
    async with open_worker_routes(_routes((_ONE, "a" * 64, _LIVE, False))) as directory:
        _install(monkeypatch, store, directory)
        page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    (profile,) = page.profiles
    assert not profile.account_linked and profile.connection_id is None
    assert profile.connection_generation == "0"
    # The provision allows no team reads, so the approval's team access is not shown.
    assert not profile.approved_team_access


@pytest.mark.asyncio
async def test_a_revoked_own_account_shows_unlinked_with_its_generation(monkeypatch) -> None:
    _Caller(monkeypatch)
    store = _Store(
        {(_ONE, "a" * 64): _A(7, approvals.LIVE, False, True)},
        [("alice", _ONE, "a" * 64, UUID(int=10), 4, False)],
    )
    async with open_worker_routes(_routes((_ONE, "a" * 64, _LIVE, False))) as directory:
        _install(monkeypatch, store, directory)
        page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    (profile,) = page.profiles
    assert not profile.account_linked
    assert (profile.connection_id, profile.connection_generation) == (UUID(int=10), "4")


@pytest.mark.asyncio
async def test_a_revoked_or_unapproved_profile_is_absent(monkeypatch) -> None:
    _Caller(monkeypatch)
    store = _Store({(_ONE, "a" * 64): _A(7, 0, False, False)}, [])
    async with open_worker_routes(_routes((_ONE, "a" * 64, _LIVE, False))) as directory:
        _install(monkeypatch, store, directory)
        page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "ok" and page.profiles == [] and page.next_page is None


@pytest.mark.asyncio
async def test_no_signed_in_caller_is_denied(monkeypatch) -> None:
    monkeypatch.setattr(setup, "current_auth", lambda: None)
    authorize = AsyncMock()
    monkeypatch.setattr(setup, "require_worker_member", authorize)
    page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "denied"
    authorize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["role", "unprotected"])
async def test_a_caller_without_the_viewer_role_or_protection_is_denied_before_any_read(
    monkeypatch, refusal
) -> None:
    caller = _Caller(monkeypatch)
    if refusal == "role":
        caller.in_scope = [False]
    else:
        caller.protected = False
    routes = Mock(side_effect=AssertionError("unauthorized lookup"))
    monkeypatch.setattr(setup, "current_routes", routes)
    page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "denied" and page.profiles == []
    routes.assert_not_called()


@pytest.mark.asyncio
async def test_losing_the_role_during_the_read_answers_denied(monkeypatch) -> None:
    caller = _Caller(monkeypatch)
    caller.in_scope = [True, False]
    store = _Store({(_ONE, "a" * 64): _A(7, approvals.LIVE, False, True)}, [])
    async with open_worker_routes(_routes((_ONE, "a" * 64, _LIVE, False))) as directory:
        _install(monkeypatch, store, directory)
        page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "denied" and page.profiles == []
    assert len(store.calls) == 1


@pytest.mark.asyncio
async def test_another_subject_on_the_recheck_answers_denied(monkeypatch) -> None:
    _Caller(monkeypatch)
    monkeypatch.setattr(setup, "require_worker_member", AsyncMock(side_effect=["alice", "bob"]))
    store = _Store({(_ONE, "a" * 64): _A(7, approvals.LIVE, False, True)}, [])
    async with open_worker_routes(_routes((_ONE, "a" * 64, _LIVE, False))) as directory:
        _install(monkeypatch, store, directory)
        page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "denied" and page.profiles == []


@pytest.mark.asyncio
async def test_without_worker_routes_the_read_is_unavailable(monkeypatch) -> None:
    _Caller(monkeypatch)
    load = AsyncMock()
    monkeypatch.setattr(setup.approvals, "member_page", load)
    monkeypatch.setattr(setup, "current_routes", lambda: None)
    page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "unavailable" and page.profiles == []
    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_runtime_changing_during_the_read_answers_unavailable(monkeypatch) -> None:
    _Caller(monkeypatch)
    store = _Store({(_ONE, "a" * 64): _A(7, approvals.LIVE, False, True)}, [])
    async with open_worker_routes(_routes((_ONE, "a" * 64, _LIVE, False))) as before:
        _install(monkeypatch, store, before)
        served = iter((before, None))
        monkeypatch.setattr(setup, "current_routes", lambda: next(served))
        page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    assert page.status == "unavailable" and page.profiles == []


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3, 50])
async def test_pages_follow_the_cursor_with_a_next_page_exactly_when_more_remain(
    monkeypatch, limit
) -> None:
    _Caller(monkeypatch)
    # 300 active approvals, six pages of the store's 50; the routes file provisions every
    # seventh profile, and one more on snapshot alone, which its live approval misses.
    base = _route()
    digests = [format(n, "064x") for n in range(300)]
    provisioned = [
        WorkerProfile("org", d, frozenset({"snapshot"}) if n == 1 else _LIVE)
        for n, d in enumerate(digests)
        if n % 7 == 0 or n == 1
    ]
    route = replace(base, worker_id=_ONE, profiles=tuple(provisioned))
    approved = {(_ONE, d): _A(n + 1, approvals.LIVE, False, True) for n, d in enumerate(digests)}
    store = _Store(approved, [])
    seen, after = [], None
    async with open_worker_routes((route,)) as directory:
        _install(monkeypatch, store, directory)
        while True:
            page = await setup.handle_worker_accounts(
                WorkerAccountsInput(org="org", namespace="team", limit=limit, after=after)
            )
            assert page.status == "ok" and len(page.profiles) <= limit
            seen.extend((p.worker_id, p.profile_digest) for p in page.profiles)
            after = page.next_page
            if after is None:
                break
            assert len(page.profiles) == limit, "a next page follows only a full one"
            assert (after.worker_id, after.profile_digest) == seen[-1]
    assert seen == [(_ONE, d) for n, d in enumerate(digests) if n % 7 == 0]
    assert {call[4] for call in store.calls} == {50}


@pytest.mark.asyncio
async def test_a_full_last_page_has_no_next_page(monkeypatch) -> None:
    _Caller(monkeypatch)
    store = _Store(
        {
            (_ONE, "a" * 64): _A(7, approvals.LIVE, False, True),
            (_TWO, "b" * 64): _A(8, approvals.LIVE, False, True),
        },
        [],
    )
    routes = _routes((_ONE, "a" * 64, _LIVE, False), (_TWO, "b" * 64, _LIVE, False))
    async with open_worker_routes(routes) as directory:
        _install(monkeypatch, store, directory)
        page = await setup.handle_worker_accounts(
            WorkerAccountsInput(org="org", namespace="team", limit=2)
        )
    assert len(page.profiles) == 2 and page.next_page is None


@pytest.mark.asyncio
@pytest.mark.parametrize("enrolls", [False, True])
async def test_enrollment_configured_is_the_workers_own(monkeypatch, enrolls) -> None:
    _Caller(monkeypatch)
    store = _Store({(_ONE, "a" * 64): _A(7, approvals.LIVE, False, True)}, [])
    directory = Mock()
    directory.profile.side_effect = lambda worker, org, digest: (
        WorkerProfile("org", digest, _LIVE) if (worker, org) == (_ONE, "org") else None
    )
    directory.enrolls.side_effect = lambda worker: enrolls and worker == _ONE
    _install(monkeypatch, store, directory)
    page = await setup.handle_worker_accounts(WorkerAccountsInput(org="org", namespace="team"))
    (profile,) = page.profiles
    assert profile.enrollment_configured is enrolls
    directory.profile.assert_called_with(_ONE, "org", "a" * 64)


def test_a_choice_says_who_authorizes_the_profile_and_where(settings_override) -> None:
    approval = approvals.MemberApproval(approvals.LIVE, False, None)

    def choice(namespace: str, *, person: bool):
        profile = WorkerProfile("org", "a" * 64, _LIVE, False, person)
        return setup._choice((_ONE, "a" * 64), namespace, profile, True, approval)

    settings_override(public_base_url="https://loom.example/")
    person = choice("team docs/a&b", person=True)
    assert person.authorization == "person"
    # The collection's Documents page, with the namespace percent-encoded as one parameter.
    assert person.connect_url == (
        "https://loom.example/library?namespace=team%20docs%2Fa%26b&sources=open"
    )
    operator = choice("team", person=False)
    assert (operator.authorization, operator.connect_url) == ("operator", None)
    # No public address set: a relative address, as `connection.list` answers.
    settings_override(public_base_url="")
    assert choice("team", person=True).connect_url == "/library?namespace=team&sources=open"
