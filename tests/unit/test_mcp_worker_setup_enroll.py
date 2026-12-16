"""A collection member links their own worker account; the caller check comes first."""

import asyncio
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pydantic
import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
from server.knowledge.api.models_worker_setup import WorkerEnrollInput, WorkerEnrollOutput
from server.knowledge.app import mcp_worker_approval as approval
from server.knowledge.app import mcp_worker_setup_enroll as enroll
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_member
from server.knowledge.app.mcp_worker_authority import CurrentConnection
from server.knowledge.app.mcp_worker_enrollment import EnrollmentRefused
from server.knowledge.app.mcp_worker_routes import WorkerProfile, WorkerRoutes
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from server.knowledge.store.pg_mcp_worker_approvals import (
    LIVE,
    SNAPSHOT,
    ApprovalKey,
    WorkerApproval,
)
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates

_WORKER = UUID(int=3)
_CONNECTION = UUID(int=4)
_KEY = ApprovalKey("org", "team", _WORKER, "b" * 64)
_APPROVAL = WorkerApproval(2**53 + 1, LIVE, False, True)


def _input(**fields) -> WorkerEnrollInput:
    body = {
        "org": "org",
        "namespace": "team",
        "worker_id": _WORKER,
        "profile_digest": "b" * 64,
        "connection_id": _CONNECTION,
        "connection_generation": "9007199254740993",
    }
    return WorkerEnrollInput(**(body | fields))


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


class _Member:
    """A member, the routes file, the stored approval and the flow, each faked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.auth = _auth()
        self.subjects = ["alice"]
        self.routes: WorkerRoutes | None = Mock(spec=WorkerRoutes)
        self.routes.permits.side_effect = lambda worker, org, digest, mode, team: mode == "live"
        self.route = Mock()
        self.routes.enrollment_route.return_value = self.route
        self.approval: WorkerApproval | None = _APPROVAL
        self.member = AsyncMock(side_effect=self._member)
        self.current = AsyncMock(side_effect=lambda key: self.approval)
        self.linked = CurrentConnection(
            ReaderConnection("alice", _WORKER, _CONNECTION, 2**53 + 1, "b" * 64), True
        )
        self.link = AsyncMock(side_effect=lambda authority, **kw: self.linked)
        self.route_reads = 0
        monkeypatch.setattr(enroll, "current_auth", lambda: self.auth)
        monkeypatch.setattr(enroll, "require_worker_member", self.member)
        monkeypatch.setattr(enroll, "current_routes", self._routes)
        monkeypatch.setattr(enroll.approvals, "current", self.current)
        monkeypatch.setattr(enroll, "link_worker_account", self.link)
        monkeypatch.setattr(approval, "writer_actor", lambda: "user:alice")

    async def _member(self, auth, org, namespace) -> str:
        if not self.subjects:
            raise WorkerSetupRefused()
        return self.subjects.pop(0) if len(self.subjects) > 1 else self.subjects[0]

    def _routes(self) -> WorkerRoutes | None:
        self.route_reads += 1
        return self.routes

    async def enroll(self, **fields) -> WorkerEnrollOutput:
        return await enroll.handle_worker_enroll(_input(**fields))

    @property
    def authority(self):
        return self.link.await_args.args[0]


@pytest.mark.asyncio
async def test_a_member_links_their_own_account_under_the_current_approval(monkeypatch) -> None:
    member = _Member(monkeypatch)
    result = await member.enroll()
    assert result == WorkerEnrollOutput(
        status="ok", connection_id=_CONNECTION, connection_generation="9007199254740993"
    )
    member.member.assert_awaited_once_with(member.auth, "org", "team")
    member.current.assert_awaited_once_with(_KEY)
    member.routes.enrollment_route.assert_called_once_with(
        _WORKER, "org", "team", "b" * 64, 2**53 + 1
    )
    authority = member.authority
    assert authority.route is member.route and authority.org == "org"
    # The owner is the authenticated caller's canonical subject, never a submitted field.
    assert authority.owner == "alice"
    assert authority.origin == enroll.write_origin(member.auth)
    assert authority.origin.actor == "user:alice" and authority.origin.agent == "assistant"
    kwargs = member.link.await_args.kwargs
    assert kwargs["connection_id"] == _CONNECTION and kwargs["generation"] == 2**53 + 1


@pytest.mark.asyncio
async def test_the_deadline_ends_before_the_challenge_can_expire(monkeypatch) -> None:
    # The challenge's issue time is truncated to the second, so its expiry can come up to
    # a second before now + CHALLENGE_SECONDS; the deadline must come first.
    member = _Member(monkeypatch)
    before = asyncio.get_running_loop().time()
    await member.enroll()
    deadline = member.link.await_args.kwargs["deadline"]
    assert deadline <= asyncio.get_running_loop().time() + enroll.CHALLENGE_SECONDS - 1
    assert deadline >= before + enroll.CHALLENGE_SECONDS - 1


def test_no_wire_field_names_the_owner() -> None:
    fields = set(WorkerEnrollInput.model_fields)
    assert fields == {
        "org",
        "namespace",
        "worker_id",
        "profile_digest",
        "connection_id",
        "connection_generation",
    }
    # A submitted owner is not an input; the caller's own subject stays the owner.
    assert not hasattr(_input(owner="mallory", requester="mallory"), "owner")


@pytest.mark.asyncio
async def test_the_owner_comes_from_the_caller_check(monkeypatch) -> None:
    member = _Member(monkeypatch)
    member.subjects = ["canonical-alice"]
    assert (await member.enroll()).status == "ok"
    assert member.authority.owner == "canonical-alice"


@pytest.mark.asyncio
async def test_a_refused_caller_is_denied_before_any_provision_is_read(monkeypatch) -> None:
    member = _Member(monkeypatch)
    member.subjects = []
    for routes in (member.routes, None):
        member.routes = routes
        result = await member.enroll()
        assert result == WorkerEnrollOutput(status="denied")
    assert member.route_reads == 0
    member.current.assert_not_awaited()
    member.link.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_signed_in_caller_is_denied(monkeypatch) -> None:
    member = _Member(monkeypatch)
    member.auth = None
    assert (await member.enroll()).status == "denied"
    member.member.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_worker_routes_a_member_hears_unavailable(monkeypatch) -> None:
    member = _Member(monkeypatch)
    member.routes = None
    assert (await member.enroll()) == WorkerEnrollOutput(status="unavailable")
    member.member.assert_awaited_once()
    member.current.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [None, WorkerApproval(5, 0, False, False), WorkerApproval(5, LIVE, False, False)],
    ids=["none", "revoked", "inactive"],
)
async def test_a_profile_the_collection_does_not_approve_is_unavailable(
    monkeypatch, stored
) -> None:
    member = _Member(monkeypatch)
    member.approval = stored
    assert (await member.enroll()).status == "unavailable"
    member.link.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_approval_the_provision_no_longer_allows_is_unavailable(monkeypatch) -> None:
    member = _Member(monkeypatch)
    member.approval = WorkerApproval(5, SNAPSHOT, False, True)  # the routes allow only live
    assert (await member.enroll()).status == "unavailable"
    member.routes.enrollment_route.assert_not_called()


@pytest.mark.asyncio
async def test_a_worker_without_an_enrollment_key_is_unavailable(monkeypatch) -> None:
    member = _Member(monkeypatch)
    member.routes.enrollment_route.return_value = None
    assert (await member.enroll()).status == "unavailable"
    member.link.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["denied", "overloaded", "timeout", "unavailable"])
async def test_a_refused_enrollment_answers_its_reason_only(monkeypatch, reason) -> None:
    member = _Member(monkeypatch)
    member.link.side_effect = EnrollmentRefused(reason)
    assert (await member.enroll()) == WorkerEnrollOutput(status=reason)


def test_a_generation_past_the_bigint_range_is_invalid() -> None:
    assert _input(connection_generation=str(2**63 - 1)).connection_generation == str(2**63 - 1)
    with pytest.raises(pydantic.ValidationError):
        _input(connection_generation=str(2**63))


@pytest.mark.parametrize("generation", ["0", "-1", "01", "1.0", " 1", "1" * 20, 5])
def test_a_connection_generation_is_positive_decimal_text(generation) -> None:
    with pytest.raises(ValueError):
        _input(connection_generation=generation)


@pytest.mark.asyncio
async def test_the_unlocked_recheck_reads_the_caller_and_provision_again(monkeypatch) -> None:
    member = _Member(monkeypatch)
    await member.enroll()
    check = member.authority.current_generation
    assert await check(None) == _APPROVAL.generation
    # A caller who lost the collection, or whose canonical subject changed, links nothing.
    member.subjects = ["someone-else"]
    assert await check(None) is None
    member.subjects = []
    assert await check(None) is None
    member.subjects = ["alice"]
    member.routes = Mock(spec=WorkerRoutes)  # the runtime restarted with other routes
    assert await check(None) is None


@pytest.mark.asyncio
async def test_a_transaction_check_is_fenced_on_its_own_connection(monkeypatch) -> None:
    member = _Member(monkeypatch)
    await member.enroll()
    check = member.authority.current_generation
    conn = object()
    erasing = AsyncMock(return_value=False)
    locked = AsyncMock(return_value=_APPROVAL)
    monkeypatch.setattr(enroll, "namespace_erasing", erasing)
    monkeypatch.setattr(enroll.approvals, "current_on", locked)
    calls = member.member.await_count
    assert await check(conn) == _APPROVAL.generation
    erasing.assert_awaited_once_with(conn, "org", "team")
    locked.assert_awaited_once_with(conn, _KEY, lock=True)
    # No pooled caller read runs while the transaction holds its connection.
    assert member.member.await_count == calls
    erasing.return_value = True
    assert await check(conn) is None
    erasing.return_value = False
    locked.side_effect = WorkerRowBusy()
    assert await check(conn) is None
    locked.side_effect = None
    locked.return_value = WorkerApproval(_APPROVAL.generation, LIVE, False, False)
    assert await check(conn) is None


def test_an_approval_serves_enrollment_only_with_a_provisioned_mode() -> None:
    profile = WorkerProfile("org", "b" * 64, frozenset({"live"}))
    routes = WorkerRoutes(
        MappingProxyType({}),
        MappingProxyType({(_WORKER, "org", "b" * 64): profile}),
        MappingProxyType({}),
    )
    assert enroll._enrollable(_APPROVAL, _KEY, routes) == _APPROVAL.generation
    assert enroll._enrollable(WorkerApproval(5, SNAPSHOT, False, True), _KEY, routes) is None
    other = ApprovalKey("other", "team", _WORKER, "b" * 64)
    assert enroll._enrollable(_APPROVAL, other, routes) is None


class _Caller:
    """`require_worker_member`'s collaborators, faked as for an administrator."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.roles: list[Role] = []

        async def in_scope(org, namespace, role):
            self.roles.append(role)
            return True

        monkeypatch.setattr(approval, "protected_for", lambda auth: True)
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
        monkeypatch.setattr(approval.session_admission, "require", AsyncMock())
        monkeypatch.setattr(approval.authz, "row_in_scope", in_scope)
        monkeypatch.setattr(
            approval.connected_accounts, "own_subject", AsyncMock(return_value=("org", "alice"))
        )


@pytest.mark.asyncio
async def test_a_member_check_asks_for_the_live_reads_viewer_role(monkeypatch) -> None:
    caller = _Caller(monkeypatch)
    assert await require_worker_member(_auth(), "org", "team") == "alice"
    assert caller.roles == [Role.VIEWER]


@pytest.mark.asyncio
@pytest.mark.parametrize(("org", "namespace"), [("org", "other"), ("other", "team")])
async def test_a_member_check_refuses_a_collection_outside_the_token(
    monkeypatch, org, namespace
) -> None:
    caller = _Caller(monkeypatch)
    with pytest.raises(WorkerSetupRefused):
        await require_worker_member(_auth(), org, namespace)
    assert caller.roles == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write_namespaces", "links"), [((), True), (("team",), True), (("elsewhere",), False)]
)
async def test_a_member_links_only_where_the_token_writes(
    monkeypatch, write_namespaces, links
) -> None:
    # A token without a write scope writes where it reads; one that names a write scope
    # writes nowhere else, so linking an account in another collection is refused.
    _Caller(monkeypatch)
    auth = replace(_auth(), write_namespaces=write_namespaces)
    if links:
        assert await require_worker_member(auth, "org", "team") == "alice"
    else:
        with pytest.raises(WorkerSetupRefused):
            await require_worker_member(auth, "org", "team")


@pytest.mark.asyncio
async def test_the_administrator_check_still_asks_for_the_admin_role(monkeypatch) -> None:
    caller = _Caller(monkeypatch)
    admin = AuthInfo(
        subject="alice",
        org="org",
        namespaces=("team",),
        roles=(Role.ADMIN,),
        is_service_account=False,
        session_id="session",
    )
    assert await approval.require_worker_setup_admin(admin, "org", "team") == "alice"
    assert caller.roles == [Role.ADMIN]


def test_a_token_bounded_below_the_namespace_is_refused() -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.worker_enroll"]
    body = SimpleNamespace(user_id="-", session_id="-")
    try:
        for token in ({"read_user_id": "u1"}, {"read_scope": "own_user"}):
            with pytest.raises(AuthInsufficientError, match="namespace-scoped token"):
                gates.read_scope(op, replace(_auth(), **token), body)
        gates.read_scope(op, _auth(), body)
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)
