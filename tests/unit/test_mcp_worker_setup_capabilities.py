"""A collection member reads what the server behind their own worker account supports:
the caller check comes first, only the caller's own account is read, and every refusal is
one closed status with no word."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, get_args
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.operation_privacy import PRIVATE_STATUSES
from server.core.ratelimit import op_class_for
from server.identity.domain.read_scope import NARROW_REFUSED_OPS
from server.knowledge.api.models_worker_setup import (
    WorkerCapabilitiesInput,
    WorkerCapabilitiesOutput,
)
from server.knowledge.app import mcp_worker_approval as approval
from server.knowledge.app import mcp_worker_setup_capabilities as capabilities
from server.knowledge.app import mcp_worker_setup_source as setup_source
from server.knowledge.app.mcp_worker_read import (
    WorkerAccountScope,
    WorkerCapabilities,
    WorkerReadRefused,
)
from server.knowledge.app.mcp_worker_routes import WorkerRoutes
from server.knowledge.domain.mcp_worker_source import WorkerFailure
from server.knowledge.store.pg_mcp_worker_approvals import LIVE, SNAPSHOT, WorkerApproval
from server.knowledge.store.pg_mcp_worker_enrollment import AccountState
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

_WORKER = UUID(int=3)
_OWN = UUID(int=4)  # alice's account
_OTHER = UUID(int=5)  # bob's account, on the same profile of the same collection
_DIGEST = "b" * 64
_DENIED = WorkerCapabilitiesOutput(status="denied")
_WORDS = {
    "listing": "supported",
    "search": "unsupported",
    "revisions": "unsupported",
    "removal_evidence": "unsupported",
    "subscriptions": "supported",
    "list_changes": "unsupported",
    "complete_enumeration": "unknown",
    "document_permissions": "unsupported",
}


def _body(**fields: Any) -> dict[str, Any]:
    body = {
        "org": "org",
        "namespace": "team",
        "worker_id": str(_WORKER),
        "profile_digest": _DIGEST,
        "connection_id": str(_OWN),
    }
    return body | fields


class _Channel:
    """A worker channel that answers the eight words after its account recheck."""

    def __init__(self) -> None:
        self.calls: list[WorkerAccountScope] = []
        self.refusal: WorkerFailure | None = None
        reply = {"status": "ok", "request_id": str(uuid4()), "capabilities": _WORDS}
        self.report = WorkerCapabilities.model_validate_json(json.dumps(reply))
        # Runs while the worker answers, before the recheck.
        self.during: Any = None

    async def capabilities(self, account, *, require_current) -> WorkerCapabilities:
        self.calls.append(account)
        if self.refusal is not None:
            raise WorkerReadRefused(self.refusal)
        if self.during is not None:
            self.during()
        if await require_current() != account:
            raise WorkerReadRefused("denied")
        return self.report


class _Setup:
    """A viewer in a protected session, the routes file, the approval and each person's
    account rows, each faked; the caller check, the account rule and the handler run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.auth: AuthInfo | None = AuthInfo(
            subject="alice",
            org="org",
            namespaces=("team",),
            roles=(Role.VIEWER,),
            is_service_account=False,
            session_id="session",
            agent_principal="agent:assistant",
        )
        self.in_scope = True
        self.protected = True
        self.roles: list[Role] = []
        self.channel = _Channel()
        self.routes: WorkerRoutes | None = Mock(spec=WorkerRoutes)
        self.routes.permits.side_effect = lambda worker, org, digest, mode, team: mode == "live"
        self.routes.get.side_effect = lambda worker: self.channel if worker == _WORKER else None
        self.approval: WorkerApproval | None = WorkerApproval(7, LIVE, False, True)
        # (subject, connection) -> (profile digest, account)
        self.accounts: dict[tuple[str, UUID], tuple[str, AccountState]] = {
            ("alice", _OWN): (_DIGEST, AccountState(9, True, None)),
            ("bob", _OTHER): (_DIGEST, AccountState(2, True, None)),
        }
        self.approval_reads: list[str] = []
        self.account_reads: list[tuple] = []
        self.marked = False

        async def row_in_scope(org: str, namespace: str, role: Role) -> bool:
            self.roles.append(role)
            return self.in_scope

        monkeypatch.setattr(capabilities, "current_auth", lambda: self.auth)
        monkeypatch.setattr(approval, "protected_for", lambda auth: self.protected)
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
        monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
        monkeypatch.setattr(approval.session_admission, "require", AsyncMock())
        monkeypatch.setattr(approval.authz, "row_in_scope", row_in_scope)
        monkeypatch.setattr(
            approval.connected_accounts, "own_subject", AsyncMock(return_value=("org", "alice"))
        )
        for module in (capabilities, setup_source):
            monkeypatch.setattr(module, "current_routes", lambda: self.routes)
        monkeypatch.setattr(setup_source.approvals, "current", self._approval)
        monkeypatch.setattr(setup_source.accounts, "current_reader_account", self._account)

    async def _approval(self, key):
        assert (key.org, key.worker_id, key.profile_digest) == ("org", _WORKER, _DIGEST)
        self.approval_reads.append(key.namespace)
        return self.approval

    async def _account(self, org, namespace, owner, worker, connection):
        self.account_reads.append((org, namespace, owner, worker, connection))
        return self.accounts.get((owner, connection))

    def read_nothing(self) -> bool:
        return not (self.approval_reads or self.account_reads or self.channel.calls)

    async def call(self, **fields: Any) -> WorkerCapabilitiesOutput:
        request = WorkerCapabilitiesInput(**_body(**fields))
        bag = request_work.RequestWork()
        with request_work.bind(bag):
            answer = await capabilities.handle_worker_capabilities(request)
        self.marked = bag.mirror_marked
        return answer


@pytest.fixture
def setup(monkeypatch) -> _Setup:
    return _Setup(monkeypatch)


def test_the_op_is_a_viewer_read_that_is_never_replayed() -> None:
    """Fails when the op stops being a read (the replay store would keep its answer), is
    audited, leaves the experimental tier, is reachable by a token bounded below the
    namespace, spends the write bucket, or answers a status the ledger does not keep."""
    op = OPERATIONS_BY_NAME["knowledge.source.worker_capabilities"]
    assert op.required_role == Role.VIEWER and op.maturity == "experimental"
    assert op.idempotent and not op.audit and not op.writes and op.read_only
    # Eight closed words and opaque ids: not text of a private source.
    assert not op.retains_no_payload and not op.session_content
    assert op.name in NARROW_REFUSED_OPS
    assert op_class_for(op.name) == "knowledge.read"
    status = WorkerCapabilitiesOutput.model_fields["status"].annotation
    assert set(get_args(status)) == PRIVATE_STATUSES
    # The request's fields, and the reply budget every read takes.
    assert set(WorkerCapabilitiesInput.model_fields) == {*_body(), "reply_chars"}
    assert list(WorkerCapabilitiesOutput.model_fields) == ["status", *_WORDS]


@pytest.mark.asyncio
async def test_the_eight_words_of_the_callers_own_account_are_answered(setup) -> None:
    answer = await setup.call()
    assert answer.model_dump() == {"status": "ok"} | _WORDS
    # The caller check runs before the call and again after the worker's reply.
    assert setup.roles == [Role.VIEWER] * 2
    assert setup.channel.calls == [
        WorkerAccountScope(_WORKER, "org", "team", "alice", _OWN, 9, _DIGEST, 7)
    ]
    # The account is read by the caller's own subject, before the call and after the reply.
    assert setup.account_reads == [("org", "team", "alice", _WORKER, _OWN)] * 2
    # Eight closed words are not text of a private source.
    assert not setup.marked


@pytest.mark.asyncio
async def test_a_caller_without_membership_or_a_declaration_is_denied_before_any_read(
    setup,
) -> None:
    setup.in_scope = False
    assert await setup.call() == _DENIED
    assert setup.roles == [Role.VIEWER]
    setup.in_scope, setup.protected = True, False
    assert await setup.call() == _DENIED
    setup.protected, setup.auth = True, None
    assert await setup.call() == _DENIED
    # Nothing of the deployment, the approval or the account was read.
    assert setup.read_nothing()
    assert not setup.routes.get.called and not setup.routes.permits.called


@pytest.mark.asyncio
async def test_another_persons_connection_reads_as_a_missing_one(setup) -> None:
    theirs = await setup.call(connection_id=str(_OTHER))
    missing = await setup.call(connection_id=str(uuid4()))
    assert theirs == missing == _DENIED
    assert theirs.model_dump_json() == missing.model_dump_json()
    # Both were looked up under the caller's subject, and the worker was never asked.
    assert [read[2] for read in setup.account_reads] == ["alice", "alice"]
    assert not setup.channel.calls


@pytest.mark.asyncio
async def test_an_inactive_account_or_another_profile_is_denied(setup) -> None:
    setup.accounts[("alice", _OWN)] = (_DIGEST, AccountState(9, False, None))
    assert await setup.call() == _DENIED
    setup.accounts[("alice", _OWN)] = ("c" * 64, AccountState(9, True, None))
    assert await setup.call() == _DENIED
    assert not setup.channel.calls


@pytest.mark.asyncio
async def test_without_an_active_approval_the_read_is_unavailable(setup) -> None:
    unavailable = WorkerCapabilitiesOutput(status="unavailable")
    for stored in (
        None,
        WorkerApproval(7, LIVE, False, False),
        WorkerApproval(7, SNAPSHOT, False, True),
    ):
        setup.approval = stored
        assert await setup.call() == unavailable
    # Approved, but the routes file no longer provisions `live` for the profile.
    setup.approval = WorkerApproval(7, LIVE, False, True)
    setup.routes.permits.side_effect = lambda *args: False
    assert await setup.call() == unavailable
    # A worker the routes file does not name, and a deployment with no routes file.
    assert await setup.call(worker_id=str(uuid4())) == unavailable
    setup.routes = None
    assert await setup.call() == unavailable
    assert not setup.channel.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", get_args(WorkerFailure))
async def test_every_key_is_none_unless_ok(setup, failure) -> None:
    setup.channel.refusal = failure
    answer = await setup.call()
    assert answer.model_dump() == {"status": failure} | dict.fromkeys(_WORDS)
    # A refusal of the caller or the account carries no word either.
    setup.channel.refusal = None
    assert (await setup.call(connection_id=str(_OTHER))).model_dump() == {
        "status": "denied"
    } | dict.fromkeys(_WORDS)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", get_args(WorkerFailure))
async def test_each_worker_status_is_answered_as_itself(setup, failure) -> None:
    setup.channel.refusal = failure
    assert await setup.call() == WorkerCapabilitiesOutput(status=failure)
    assert len(setup.channel.calls) == 1


@pytest.mark.asyncio
async def test_losing_membership_during_the_call_answers_denied(setup) -> None:
    def lose_membership() -> None:
        setup.in_scope = False

    setup.channel.during = lose_membership
    assert await setup.call() == _DENIED
    assert len(setup.channel.calls) == 1

    # An account written again while the worker answered is another generation.
    def relink() -> None:
        setup.accounts[("alice", _OWN)] = (_DIGEST, AccountState(10, True, None))

    setup.in_scope, setup.channel.during = True, relink
    assert await setup.call() == _DENIED

    # An approval revoked meanwhile is the collection's refusal, not the caller's.
    def revoke() -> None:
        setup.approval = replace(setup.approval, active=False)

    setup.channel.during = revoke
    assert await setup.call() == WorkerCapabilitiesOutput(status="unavailable")
