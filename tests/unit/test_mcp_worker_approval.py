from contextlib import asynccontextmanager
from dataclasses import replace
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from server.auth.answer_tokens import ANSWER_JTI_PREFIX
from server.auth.jwt import AuthInfo
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    SessionProtectionRequiredError,
    ValidationError,
)
from server.knowledge.app import mcp_worker_approval as approval
from server.knowledge.app.mcp_worker_approval import (
    ApprovalChange,
    WorkerApprovalStale,
    WorkerSetupRefused,
    WorkerSetupUnavailable,
    _can_approve,
    apply_worker_approval,
)
from server.knowledge.app.mcp_worker_routes import WorkerProfile, WorkerRoutes
from server.knowledge.store.pg_mcp_worker_approvals import (
    LIVE,
    REFRESH,
    SNAPSHOT,
    ApprovalKey,
    WorkerApproval,
)
from server.operations.base import Role
from server.settings import settings

_SCOPE = ApprovalKey("org", "team", UUID(int=3), "b" * 64)
_CHANGE = ApprovalChange(_SCOPE, 4, LIVE, False)


def _routes(*, modes=frozenset({"live", "snapshot"}), team_access=False) -> WorkerRoutes:
    profile = WorkerProfile(_SCOPE.org, _SCOPE.profile_digest, modes, team_access)
    return WorkerRoutes(
        MappingProxyType({}),
        MappingProxyType({(_SCOPE.worker_id, _SCOPE.org, _SCOPE.profile_digest): profile}),
        MappingProxyType({}),
    )


def test_cannot_approve_another_scope_or_unprovisioned_mode_or_team_access() -> None:
    routes = _routes()
    assert _can_approve(_CHANGE, routes)
    assert _can_approve(replace(_CHANGE, modes=LIVE | SNAPSHOT), routes)
    assert not _can_approve(replace(_CHANGE, modes=LIVE | REFRESH), routes)
    assert not _can_approve(replace(_CHANGE, team_access=True), routes)
    assert _can_approve(replace(_CHANGE, team_access=True), _routes(team_access=True))
    for key in (
        replace(_SCOPE, org="other"),
        replace(_SCOPE, profile_digest="a" * 64),
        replace(_SCOPE, worker_id=UUID(int=4)),
    ):
        assert not _can_approve(replace(_CHANGE, key=key), routes)


def test_removing_an_approval_does_not_require_provisioning() -> None:
    empty = WorkerRoutes(MappingProxyType({}), MappingProxyType({}), MappingProxyType({}))
    assert _can_approve(replace(_CHANGE, modes=0), empty)
    assert not _can_approve(replace(_CHANGE, modes=0, team_access=True), empty)
    # Nothing to remove: refused here, so a store refusal is only ever a stale generation.
    assert not _can_approve(replace(_CHANGE, modes=0, expected_generation=0), empty)


@pytest.mark.asyncio
async def test_unprotected_request_cannot_look_up_erasure_state() -> None:
    erasing = AsyncMock()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(approval, "namespace_erasing", erasing)
        with pytest.raises(WorkerSetupRefused):
            await apply_worker_approval(_CHANGE, routes=_routes())
    erasing.assert_not_awaited()


class _Admin:
    """An approving administrator with every collaborator of `require_worker_setup_admin`
    faked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.auth = AuthInfo(
            subject="alice",
            org="org",
            namespaces=("team",),
            roles=(Role.ADMIN,),
            is_service_account=False,
            session_id="session",
            agent_principal="agent:assistant",
        )
        self.protected = True
        self.admin = True
        self.subject_org = "org"
        self.conn = Mock()
        self.saved = WorkerApproval(5, LIVE, False, True)
        self.replace_on = AsyncMock(return_value=self.saved)
        self.erasing = AsyncMock(return_value=False)

        self.transactions = 0

        @asynccontextmanager
        async def transaction(key):
            assert key == _SCOPE
            self.transactions += 1
            yield self.conn

        monkeypatch.setattr(approval, "current_auth", lambda: self.auth)
        monkeypatch.setattr(approval, "protected_for", lambda auth: self.protected)
        monkeypatch.setattr(approval, "writer_actor", lambda: "user:alice")
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
        monkeypatch.setattr(approval.session_admission, "require", AsyncMock())
        monkeypatch.setattr(
            approval.authz, "row_in_scope", AsyncMock(side_effect=lambda *a: self.admin)
        )
        monkeypatch.setattr(
            approval.connected_accounts,
            "own_subject",
            AsyncMock(side_effect=lambda auth: (self.subject_org, "alice")),
        )
        monkeypatch.setattr(approval.approvals, "scope_transaction", transaction)
        monkeypatch.setattr(approval.approvals, "replace_on", self.replace_on)
        monkeypatch.setattr(approval, "namespace_erasing", self.erasing)

    async def apply(self, change: ApprovalChange = _CHANGE, *, provisioned=True) -> WorkerApproval:
        routes = _routes() if provisioned else None
        return await apply_worker_approval(change, routes=routes)


@pytest.mark.asyncio
async def test_a_protected_admin_approves_within_the_provision(monkeypatch) -> None:
    admin = _Admin(monkeypatch)
    assert await admin.apply() is admin.saved
    admin.erasing.assert_awaited_once_with(admin.conn, "org", "team")
    admin.replace_on.assert_awaited_once()
    args = admin.replace_on.await_args
    assert args.args == (admin.conn, _SCOPE)
    assert args.kwargs["expected_generation"] == 4 and args.kwargs["modes"] == LIVE
    origin = args.kwargs["origin"]
    assert (origin.agent, origin.session_id, origin.actor) == ("assistant", "session", "user:alice")


@pytest.mark.parametrize(
    "refusal",
    ["impersonated", "answer_token", "unprotected", "not_admin", "another_org", "read_only"],
)
@pytest.mark.asyncio
async def test_each_admin_refusal_writes_nothing(monkeypatch, refusal: str) -> None:
    admin = _Admin(monkeypatch)
    if refusal == "impersonated":
        admin.auth = replace(admin.auth, impersonated_by="operator")
    elif refusal == "answer_token":
        admin.auth = replace(admin.auth, token_id=ANSWER_JTI_PREFIX + "1")
    elif refusal == "unprotected":
        admin.protected = False
    elif refusal == "not_admin":
        admin.admin = False
    elif refusal == "another_org":
        admin.subject_org = "other"
    else:
        admin.auth = replace(admin.auth, write_namespaces=("elsewhere",))
    with pytest.raises(WorkerSetupRefused) as refused:
        await admin.apply()
    assert not isinstance(refused.value, WorkerApprovalStale)
    admin.replace_on.assert_not_awaited()
    admin.erasing.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_collection_being_erased_takes_no_approval(monkeypatch) -> None:
    admin = _Admin(monkeypatch)
    admin.erasing.return_value = True
    with pytest.raises(WorkerSetupRefused):
        await admin.apply()
    admin.erasing.assert_awaited_once()
    admin.replace_on.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_stale_generation_is_refused(monkeypatch) -> None:
    admin = _Admin(monkeypatch)
    admin.replace_on.return_value = None  # another admin changed the approval first
    with pytest.raises(WorkerApprovalStale):
        await admin.apply()
    admin.replace_on.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_unprovisioned_mode_never_takes_the_lock(monkeypatch) -> None:
    admin = _Admin(monkeypatch)
    with pytest.raises(WorkerSetupRefused):
        await admin.apply(replace(_CHANGE, modes=REFRESH))
    assert admin.transactions == 0
    admin.erasing.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_routes_is_unavailable_only_after_the_administrator_check(monkeypatch) -> None:
    admin = _Admin(monkeypatch)
    with pytest.raises(WorkerSetupUnavailable):
        await admin.apply(provisioned=False)
    admin.admin = False
    with pytest.raises(WorkerSetupRefused):
        await admin.apply(provisioned=False)
    assert admin.transactions == 0


@pytest.mark.parametrize(
    "error",
    [
        SessionProtectionRequiredError(),
        AuthInsufficientError("a personal signed-in identity is required"),
        approval.connected_accounts.unavailable(),
        approval.connected_accounts.OwnerUnavailable(),
    ],
    ids=["session_protection", "service_identity", "expired_sign_in", "lost_standing"],
)
@pytest.mark.asyncio
async def test_an_admission_or_identity_refusal_is_a_plain_refusal(monkeypatch, error) -> None:
    admin = _Admin(monkeypatch)
    source = "own_subject" if not isinstance(error, SessionProtectionRequiredError) else "require"
    owner = approval.connected_accounts if source == "own_subject" else approval.session_admission
    monkeypatch.setattr(owner, source, AsyncMock(side_effect=error))
    with pytest.raises(WorkerSetupRefused) as refused:
        await approval.require_worker_setup_admin(admin.auth, "org", "team")
    assert type(refused.value) is WorkerSetupRefused


@pytest.mark.asyncio
async def test_another_validation_error_is_not_answered_as_a_refusal(monkeypatch) -> None:
    admin = _Admin(monkeypatch)
    error = ValidationError("something else", code="SOMETHING_ELSE")
    monkeypatch.setattr(approval.connected_accounts, "own_subject", AsyncMock(side_effect=error))
    with pytest.raises(ValidationError):
        await approval.require_worker_setup_admin(admin.auth, "org", "team")


@pytest.mark.asyncio
async def test_an_unreadable_protection_proof_is_not_answered_as_a_refusal(monkeypatch) -> None:
    """Fails when worker setup answers a protection proof that was not read as its plain
    refusal, which a caller does not resend."""
    admin = _Admin(monkeypatch)
    error = BackendUnavailableError(
        "Session protection state could not be confirmed; retry shortly",
        operation="session_protection",
        retry_after_s=5,
    )
    monkeypatch.setattr(approval.session_admission, "require", AsyncMock(side_effect=error))
    with pytest.raises(BackendUnavailableError) as unread:
        await approval.require_worker_setup_admin(admin.auth, "org", "team")
    assert unread.value is error
