"""A collection writer previews and registers a live worker source on their own linked
account; the caller check comes first, the registration re-fences every authority the
preview read, and the row it writes serves `knowledge.source.live`."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import anyio
import pydantic
import pytest

from server.auth.jwt import AuthInfo
from server.core import leases, request_work, rmt_carry
from server.core.errors import ErasureRunningError, OverloadedError, ValidationError
from server.erasure.store import ledger
from server.identity.domain.read_scope import NARROW_REFUSED_OPS
from server.knowledge.api.models_worker_setup import (
    WorkerPreviewInput,
    WorkerPreviewOutput,
    WorkerRegisterInput,
)
from server.knowledge.app import mcp_worker_setup_preview as preview
from server.knowledge.app import mcp_worker_setup_register as register
from server.knowledge.app import mcp_worker_setup_source as setup_source
from server.knowledge.app import sources as source_ops
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused
from server.knowledge.app.mcp_worker_authority import (
    CurrentConnection,
    CurrentRead,
    ReaderStanding,
    RequestedResource,
)
from server.knowledge.app.mcp_worker_read import WorkerReadRefused
from server.knowledge.app.mcp_worker_routes import WorkerRoutes
from server.knowledge.domain.mcp_identity import (
    ResourceIdentity,
    resource_uri,
    selection_sha256,
)
from server.knowledge.domain.mcp_worker_setup import (
    MAX_SELECTION_GRANT_AGE_SECONDS,
    MAX_SETUP_RESOURCES,
    ApprovedWorkerAccount,
    SetupCaller,
    SetupDestination,
    SetupIntent,
    SetupState,
    VerifiedSelectionGrant,
    plan_worker_setup,
    proof_seconds,
)
from server.knowledge.domain.mcp_worker_source import (
    ReaderConnection,
    WorkerSourceConfig,
    decode_worker_source,
    encode_worker_source,
)
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    source_id_tag,
)
from server.knowledge.store import sources as source_store
from server.knowledge.store.pg_mcp_worker_approvals import (
    LIVE,
    REFRESH,
    SNAPSHOT,
    WorkerApproval,
)
from server.knowledge.store.pg_mcp_worker_enrollment import AccountState
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

# The registry checks as `knowledge.source.add` runs them, before any fixture stubs them.
_REGISTRY_CHECKS = {
    name: getattr(source_ops, name)
    for name in ("_require_source_namespace", "_require_no_erasure", "_require_free")
}
_WORKER = UUID(int=3)
_CONNECTION = UUID(int=4)
_DIGEST = "b" * 64
_SELECTION = [{"type": "resource", "id": "doc:one"}, {"type": "resource", "id": "doc:two"}]


def _body(**fields: Any) -> dict[str, Any]:
    body = {
        "org": "org",
        "namespace": "team",
        "name": "handbook",
        "worker_id": str(_WORKER),
        "profile_digest": _DIGEST,
        "connection_id": str(_CONNECTION),
        "mode": "live",
        "selection": _SELECTION,
    }
    return body | fields


def _auth() -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org="org",
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=False,
        session_id="session",
        agent_principal="agent:assistant",
    )


class _Channel:
    """A worker that confirms access to every identity after its authority recheck."""

    def __init__(self) -> None:
        self.checked: list[Any] = []
        self.refusal: str | None = None
        # A refusal the worker answers for a check after the first, partway through.
        self.later_refusal: str | None = None

    @asynccontextmanager
    async def selection_proof(self):
        if self.refusal == "overloaded":
            raise WorkerReadRefused("overloaded")

        async def check(scope, *, require_current):
            if await require_current() != scope:
                raise WorkerReadRefused("denied")
            if self.refusal is not None:
                raise WorkerReadRefused(self.refusal)
            if self.later_refusal is not None and self.checked:
                raise WorkerReadRefused(self.later_refusal)
            self.checked.append(scope)

        yield check


class _SharedLock:
    """A reader/writer lock as Postgres's advisory lock: shared holders run together, and
    an exclusive taker waits for them."""

    def __init__(self) -> None:
        self.readers = 0
        self.writer = False
        self.changed = asyncio.Condition()

    @asynccontextmanager
    async def shared(self):
        async with self.changed:
            await self.changed.wait_for(lambda: not self.writer)
            self.readers += 1
        try:
            yield
        finally:
            async with self.changed:
                self.readers -= 1
                self.changed.notify_all()

    @asynccontextmanager
    async def exclusive(self):
        async with self.changed:
            await self.changed.wait_for(lambda: not self.writer and not self.readers)
            self.writer = True
        try:
            yield
        finally:
            async with self.changed:
                self.writer = False
                self.changed.notify_all()


class _Setup:
    """A writer, the routes file, the approval, the linked account and the registry,
    each faked; the proof, the plan, the evidence and the row encoding run for real."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
        self.auth: AuthInfo | None = _auth()
        self.subject: str | None = "alice"
        self.channel = _Channel()
        self.routes: WorkerRoutes | None = Mock(spec=WorkerRoutes)
        self.routes.permits.side_effect = lambda worker, org, digest, mode, team: mode == "live"
        self.routes.get.side_effect = lambda worker: self.channel if worker == _WORKER else None
        self.approval: WorkerApproval | None = WorkerApproval(7, LIVE, False, True)
        self.account: AccountState | None = AccountState(9, True, None)
        self.account_reads: list[tuple] = []
        self.approval_scopes: list[str] = []
        self.free = AsyncMock()
        self.inserted: list[dict[str, Any]] = []
        # Each source name's sync state row by its key, and the table of every write in order.
        self.states: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []
        self.knowledge = _SharedLock()
        self.idle: list[float] = []
        self.locked_reads: list[str] = []
        self.leases: list[tuple[str, str]] = []
        self.caller_checks: list[tuple[str, str]] = []
        for module in (preview, register, setup_source):
            monkeypatch.setattr(module, "require_worker_writer", self._writer, raising=False)
            monkeypatch.setattr(module, "current_routes", lambda: self.routes, raising=False)
        for module in (preview, register):
            monkeypatch.setattr(module, "current_auth", lambda: self.auth)
        monkeypatch.setattr(setup_source.approvals, "current", self._approval)
        monkeypatch.setattr(setup_source.accounts, "current_reader_account", self._account)
        monkeypatch.setattr(setup_source.source_ops, "_require_source_namespace", AsyncMock())
        monkeypatch.setattr(setup_source.source_ops, "_require_no_erasure", AsyncMock())
        monkeypatch.setattr(setup_source.source_ops, "_require_free", self.free)
        monkeypatch.setattr(register.source_ops, "sources_lease", self._lease)
        monkeypatch.setattr(setup_source.row_lock, "scope_transaction", self._transaction)
        # Registration runs under its source lease, whose sends end a minute away.
        monkeypatch.setattr(
            setup_source.rmt_carry, "lease_writes_end", lambda: setup_source.time.monotonic() + 60
        )
        monkeypatch.setattr(setup_source.row_lock, "allow_idle", AsyncMock())
        monkeypatch.setattr(setup_source, "namespace_erasing", AsyncMock(return_value=False))
        monkeypatch.setattr(setup_source.approvals, "current_on", self._approval_on)
        monkeypatch.setattr(setup_source.accounts, "reader_account_on", self._account_on)
        monkeypatch.setattr(source_store, "_default_client", lambda: self)

    async def _writer(self, auth, org, namespace) -> str:
        self.caller_checks.append((org, namespace))
        if self.subject is None:
            raise WorkerSetupRefused()
        return self.subject

    async def _approval(self, key):
        assert (key.org, key.worker_id, key.profile_digest) == ("org", _WORKER, _DIGEST)
        self.approval_scopes.append(key.namespace)
        return self.approval

    async def _account(self, org, namespace, owner, worker, connection):
        self.account_reads.append((org, namespace, owner, worker, connection))
        return None if self.account is None else (_DIGEST, self.account)

    @asynccontextmanager
    async def _lease(self, org, namespace):
        self.leases.append((org, namespace))
        yield

    @asynccontextmanager
    async def _transaction(self, org, namespace):
        """The namespace's knowledge lock held shared for the transaction."""
        async with self.knowledge.shared():
            yield SimpleNamespace(org=org, namespace=namespace)

    async def _approval_on(self, conn, key, *, lock=False):
        assert lock and (conn.org, conn.namespace) == (key.org, key.namespace)
        self.locked_reads.append("approval")
        return await self._approval(key)

    async def _account_on(self, conn, org, namespace, owner, worker, connection, *, lock=False):
        assert lock and (conn.org, conn.namespace) == (org, namespace)
        self.locked_reads.append("account")
        return await self._account(org, namespace, owner, worker, connection)

    async def erase_owner(self) -> bool:
        """Owner erasure as `_erase_worker_owners` runs it: the account goes under the
        knowledge lock taken exclusively, then a scan deletes the owner's worker rows.
        Whether the scan found one."""
        async with self.knowledge.exclusive():
            self.account = None
        found = [row for row in self.inserted if row["owner_subject"] == "alice"]
        self.inserted = [row for row in self.inserted if row not in found]
        return bool(found)

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.writes.append(table)
        if table == source_store.STATE_TABLE:
            # The sync state of a source name: the last write is the one read.
            self.states.update({row["state_key"]: row for row in rows})
            return
        assert table == source_store.TABLE
        self.inserted.extend(rows)

    async def preview(self, **fields: Any) -> WorkerPreviewOutput:
        return await preview.handle_worker_preview(WorkerPreviewInput(**_body(**fields)))

    async def register(self, previewed: WorkerPreviewOutput, **fields: Any):
        body = _body(fingerprint=previewed.fingerprint, evidence=previewed.evidence)
        return await register.handle_worker_register(WorkerRegisterInput(**(body | fields)))


@pytest.fixture
def setup(monkeypatch) -> _Setup:
    return _Setup(monkeypatch)


@pytest.mark.asyncio
async def test_a_preview_proves_every_identity_through_the_callers_account(setup) -> None:
    result = await setup.preview()
    assert result.status == "ok"
    assert (result.reader_policy, result.stores_copy, result.selected) == ("owner_only", False, 2)
    assert "stores no copy" in result.disclosure
    assert len(result.fingerprint) == 64 and result.evidence
    assert [scope.resource_id for scope in setup.channel.checked] == ["doc:one", "doc:two"]
    scope = setup.channel.checked[0]
    assert (scope.org, scope.namespace, scope.requester) == ("org", "team", "alice")
    assert (scope.connection_id, scope.connection_generation) == (_CONNECTION, 9)
    assert scope.approval_generation == 7 and scope.selection_generation == 1
    assert 0 < result.expires_at - int(time.time()) <= MAX_SELECTION_GRANT_AGE_SECONDS
    # A preview writes nothing.
    assert not setup.inserted and not setup.leases and not setup.locked_reads


@pytest.mark.asyncio
async def test_a_registration_writes_the_previewed_source_and_answers_its_id(setup) -> None:
    previewed = await setup.preview()
    result = await setup.register(previewed)
    assert result.status == "ok" and result.name == "handbook"
    assert set(result.model_dump(exclude_none=True)) == {"status", "source_id", "name"}
    assert setup.leases == [("org", "team")]
    assert setup.locked_reads == ["approval", "account"]
    [row] = setup.inserted
    assert (row["org"], row["namespace"], row["name"]) == ("org", "team", "handbook")
    assert row["source_id"] == str(result.source_id) and row["active"] is True
    assert (row["kind"], row["source_kind"], row["credential_mode"]) == ("", "mcp", "worker")
    assert (row["owner_subject"], row["created_by"]) == ("alice", "alice")
    assert row["connection_id"] == str(_CONNECTION)
    assert not row["credential_enc"] and not row["secret_enc"] and not row["approval_enc"]
    stored = source_store._source(row)
    config, selected = decode_worker_source(stored)
    assert [item.id for item in selected] == ["doc:one", "doc:two"]
    assert config.mode == "live" and config.reader_policy == "owner_only"
    assert (config.worker_id, config.profile_digest) == (_WORKER, _DIGEST)
    assert (config.owner_connection_id, config.owner_connection_generation) == (_CONNECTION, 9)
    assert (config.approval_generation, config.selection_generation) == (7, 1)


@pytest.mark.asyncio
async def test_a_registration_starts_on_no_state_a_removed_source_of_its_name_left(setup) -> None:
    """Fails when a registration under a removed source's name keeps that source's sync
    state: the list would answer its status, last sync time and waiting request as the
    registration's, for good when the registration is `live` and takes no turn."""
    key = source_store.state_key("handbook")
    left = {"status": "error", "last_synced_at": "2000-01-02T03:04:05+00:00"}
    left["requested_at"] = "2000-01-02T03:04:06.000000+00:00"
    setup.states[key] = {"state_key": key, "state_value": "cursor", "detail": json.dumps(left)}
    assert (await setup.register(await setup.preview())).status == "ok"
    # Reset before the row goes active, as an add does.
    assert setup.writes == [source_store.STATE_TABLE, source_store.TABLE]
    state = setup.states[key]
    assert (state["org"], state["namespace"]) == ("org", "team")
    assert (state["state_value"], state["detail"]) == ("", "{}")
    admin = SimpleNamespace(owner=AsyncMock(return_value=False), admin=AsyncMock(return_value=True))
    request_work.begin()
    shown = await source_ops._worker_registration(
        source_store._source(setup.inserted[0]), admin, {"detail": state["detail"]}
    )
    worker = shown.worker
    assert worker is not None and worker.worker_id == _WORKER
    assert (worker.status, worker.last_synced_at, worker.requested_at) == ("", "", "")


@pytest.mark.asyncio
async def test_the_registered_row_serves_the_owners_live_read(setup) -> None:
    result = await setup.register(await setup.preview())
    stored = source_store._source(setup.inserted[0])

    async def standing(request):
        return ReaderStanding("alice")

    async def source(org, namespace, name):
        return stored

    async def connection(org, namespace, owner, worker, connection_id):
        binding = ReaderConnection(owner, worker, connection_id, 9, _DIGEST)
        return CurrentConnection(binding, True)

    async def approval(org, namespace, worker, digest, mode, team):
        return 7 if (mode, team) == ("live", False) else None

    read = CurrentRead(
        RequestedResource("org", "team", "handbook", "doc:two"),
        standing,
        source,
        connection,
        AsyncMock(return_value=None),
        approval,
        AsyncMock(side_effect=AssertionError("an owner's read needs no owner check")),
    )
    scope = await read.resolve()
    assert scope.source_id == result.source_id and scope.resource_id == "doc:two"
    assert (scope.requester, scope.connection_id, scope.approval_generation) == (
        "alice",
        _CONNECTION,
        7,
    )
    # An unselected identity is not served.
    other = replace(read, request=RequestedResource("org", "team", "handbook", "doc:three"))
    with pytest.raises(WorkerReadRefused, match="denied"):
        await other.resolve()


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["preview", "register"])
async def test_a_refused_caller_is_denied_before_anything_else_is_read(setup, op) -> None:
    previewed = await setup.preview()
    setup.channel.checked.clear()
    setup.account_reads.clear()
    setup.subject = None
    setup.routes = None  # still `denied`, never `unavailable`
    result = await (setup.preview() if op == "preview" else setup.register(previewed))
    assert result.status == "denied"
    assert not setup.account_reads and not setup.channel.checked and not setup.inserted
    setup.auth = None
    assert (await (setup.preview() if op == "preview" else setup.register(previewed))).status == (
        "denied"
    )


_STORED_MODES = [
    {"mode": "snapshot"},
    {"mode": "selected_refresh", "interval_seconds": 3600},
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields", [*_STORED_MODES, {"team_access": True}], ids=["snapshot", "selected_refresh", "team"]
)
async def test_without_worker_copies_only_an_owner_only_live_source_is_served(
    setup, fields
) -> None:
    previewed = await setup.preview()
    setup.channel.checked.clear()
    assert (await setup.preview(**fields)).status == "unavailable"
    assert (await setup.register(previewed, **fields)).status == "unavailable"
    assert setup.caller_checks and not setup.channel.checked and not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", _STORED_MODES, ids=["snapshot", "selected_refresh"])
async def test_with_worker_copies_an_owner_only_stored_source_registers(
    setup, monkeypatch, fields
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    setup.routes.permits.side_effect = lambda worker, org, digest, mode, team: not team
    setup.approval = WorkerApproval(7, LIVE | SNAPSHOT | REFRESH, False, True)
    previewed = await setup.preview(**fields)
    assert previewed.status == "ok"
    assert (previewed.reader_policy, previewed.stores_copy) == ("owner_only", True)
    assert "owner alone" in previewed.disclosure
    assert (await setup.register(previewed, **fields)).status == "ok"
    config, _ = decode_worker_source(source_store._source(setup.inserted[0]))
    assert (config.mode, config.reader_policy) == (fields["mode"], "owner_only")
    assert config.interval_seconds == fields.get("interval_seconds")
    # Team access stays unserved.
    assert (await setup.preview(team_access=True, **fields)).status == "unavailable"


_REALM = "c" * 64


def _team_ready(setup: _Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    """Team reads served, approved and provisioned, on an account that attests a realm."""
    monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", True)
    setup.routes.permits.side_effect = lambda worker, org, digest, mode, team: True
    setup.approval = WorkerApproval(7, LIVE, True, True)
    setup.account = AccountState(9, True, _REALM)


@pytest.mark.asyncio
async def test_a_live_source_shared_with_the_team_registers_where_everything_allows_it(
    setup, monkeypatch
) -> None:
    _team_ready(setup, monkeypatch)
    previewed = await setup.preview(team_access=True)
    assert previewed.status == "ok"
    assert (previewed.reader_policy, previewed.stores_copy) == ("current_team_access", False)
    assert "their own linked account" in previewed.disclosure
    assert (await setup.register(previewed, team_access=True)).status == "ok"
    config, _ = decode_worker_source(source_store._source(setup.inserted[0]))
    assert (config.mode, config.reader_policy) == ("live", "current_team_access")
    # The same owner-only preview stays owner-only, and carries no team sentence.
    owner_only = await setup.preview()
    assert owner_only.reader_policy == "owner_only"
    assert "their own linked account" not in owner_only.disclosure


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["setting", "approval", "provision", "realm", "stored_mode"])
async def test_a_team_source_is_unavailable_without_each_thing_it_needs(
    setup, monkeypatch, gap
) -> None:
    _team_ready(setup, monkeypatch)
    previewed = await setup.preview(team_access=True)
    assert previewed.status == "ok"
    fields: dict[str, Any] = {"team_access": True}
    if gap == "setting":
        monkeypatch.setattr(settings, "knowledge_source_worker_team_reads_enabled", False)
    elif gap == "approval":
        setup.approval = WorkerApproval(7, LIVE, False, True)
    elif gap == "provision":
        setup.routes.permits.side_effect = lambda worker, org, digest, mode, team: not team
    elif gap == "realm":
        setup.account = AccountState(9, True, None)
    else:
        # A team source keeps no copy, even where the deployment keeps worker copies.
        monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
        setup.approval = WorkerApproval(7, LIVE | SNAPSHOT, True, True)
        fields["mode"] = "snapshot"
    assert (await setup.preview(**fields)).status == "unavailable"
    assert (await setup.register(previewed, **fields)).status == "unavailable"
    assert not setup.inserted


@pytest.mark.parametrize(
    "fields",
    [{"mode": "selected_refresh"}, {"mode": "snapshot", "interval_seconds": 3600}],
    ids=["refresh-without", "snapshot-with"],
)
def test_an_interval_comes_with_selected_refresh_alone(fields) -> None:
    with pytest.raises(pydantic.ValidationError):
        WorkerPreviewInput(**_body(**fields))


@pytest.mark.asyncio
async def test_without_routes_a_writer_hears_unavailable(setup) -> None:
    previewed = await setup.preview()
    setup.routes = None
    assert (await setup.preview()).status == "unavailable"
    assert (await setup.register(previewed)).status == "unavailable"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "approval",
    [None, WorkerApproval(7, LIVE, False, False), WorkerApproval(7, SNAPSHOT, False, True)],
    ids=["none", "inactive", "not-live"],
)
async def test_a_profile_not_approved_for_live_reads_is_unavailable(setup, approval) -> None:
    setup.approval = approval
    assert (await setup.preview()).status == "unavailable"
    assert not setup.channel.checked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account", [None, AccountState(9, False, None)], ids=["unlinked", "revoked"]
)
async def test_an_account_the_caller_has_not_linked_is_denied(setup, account) -> None:
    setup.account = account
    assert (await setup.preview()).status == "denied"
    assert setup.account_reads == [("org", "team", "alice", _WORKER, _CONNECTION)]
    assert not setup.channel.checked


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["SOURCE_EXISTS", "SOURCE_WORKER_OWNED"])
async def test_a_held_name_answers_name_taken(setup, code) -> None:
    previewed = await setup.preview()
    setup.free.side_effect = ValidationError("taken", code=code)
    assert (await setup.preview()).status == "name_taken"
    assert (await setup.register(previewed)).status == "name_taken"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_another_registry_refusal_is_the_adds_own_error(setup) -> None:
    setup.free.side_effect = ValidationError("full", code="SOURCE_QUOTA")
    with pytest.raises(ValidationError, match="full"):
        await setup.preview()


@pytest.mark.asyncio
async def test_an_erasure_that_may_reach_the_collection_is_denied(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    monkeypatch.setattr(
        setup_source.source_ops,
        "_require_no_erasure",
        AsyncMock(side_effect=ErasureRunningError("erasing")),
    )
    assert (await setup.register(previewed)).status == "denied"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["denied", "reconnect", "unsupported", "timeout", "unavailable"])
async def test_a_refused_proof_answers_its_status(setup, reason) -> None:
    setup.channel.refusal = reason
    expected = {"reconnect": "denied", "unsupported": "denied"}.get(reason, reason)
    assert await setup.preview() == WorkerPreviewOutput(status=expected)


@pytest.mark.asyncio
async def test_a_worker_at_capacity_partway_through_answers_overloaded(setup) -> None:
    # The worker's own read limit (its 429) can refuse a check after earlier ones passed.
    setup.channel.later_refusal = "overloaded"
    assert await setup.preview() == WorkerPreviewOutput(status="overloaded")
    assert len(setup.channel.checked) == 1


@pytest.mark.asyncio
async def test_a_proof_already_running_answers_overloaded(setup) -> None:
    setup.channel.refusal = "overloaded"
    assert (await setup.preview()).status == "overloaded"


@pytest.mark.asyncio
async def test_a_caller_who_loses_the_collection_mid_proof_is_denied(setup, monkeypatch) -> None:
    async def writer(auth, org, namespace) -> str:
        setup.caller_checks.append((org, namespace))
        if len(setup.caller_checks) > 2:
            raise WorkerSetupRefused()
        return "alice"

    monkeypatch.setattr(setup_source, "require_worker_writer", writer)
    assert (await setup.preview()).status == "denied"


@pytest.mark.asyncio
async def test_a_changed_preview_answers_stale(setup) -> None:
    previewed = await setup.preview()
    assert (await setup.register(previewed, fingerprint="0" * 64)).status == "stale"
    # Another selection than the one previewed is another registration.
    reordered = list(reversed(_SELECTION))
    assert (await setup.register(previewed, selection=reordered)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["a", "not-sealed-here", "x" * 4096])
async def test_evidence_not_sealed_here_answers_stale(setup, evidence) -> None:
    previewed = await setup.preview()
    assert (await setup.register(previewed, evidence=evidence)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_evidence_is_bound_to_its_source_name(setup) -> None:
    previewed = await setup.preview()
    assert (await setup.register(previewed, name="another")).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_evidence_sealed_under_another_secret_answers_stale(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    monkeypatch.setattr(settings, "jwt_secret", "another-unit-test-secret")
    assert (await setup.register(previewed)).status == "stale"


@pytest.mark.asyncio
async def test_expired_evidence_answers_stale(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    later = previewed.expires_at
    monkeypatch.setattr(register, "time", SimpleNamespace(time=lambda: later))
    assert (await setup.register(previewed)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        lambda s: setattr(s, "approval", WorkerApproval(8, LIVE, False, True)),
        lambda s: setattr(s, "account", AccountState(10, True, None)),
    ],
    ids=["approval-generation", "account-generation"],
)
async def test_the_registration_refences_the_approval_and_account(setup, change) -> None:
    previewed = await setup.preview()
    change(setup)
    assert (await setup.register(previewed)).status == "stale"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_the_registration_rechecks_the_caller_under_the_lease(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    checks = len(setup.caller_checks)
    calls = iter(["alice", None])

    async def writer(auth, org, namespace) -> str:
        setup.caller_checks.append((org, namespace))
        subject = next(calls)
        if subject is None:
            raise WorkerSetupRefused()
        return subject

    for module in (register, setup_source):
        monkeypatch.setattr(module, "require_worker_writer", writer)
    assert (await setup.register(previewed)).status == "denied"
    assert len(setup.caller_checks) == checks + 2 and setup.leases
    assert not setup.inserted


@pytest.mark.asyncio
async def test_another_writer_cannot_register_the_callers_preview(setup) -> None:
    previewed = await setup.preview()
    setup.subject = "bob"
    assert (await setup.register(previewed)).status == "stale"
    assert setup.account_reads[-1][2] == "bob"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_evidence_from_one_collection_does_not_register_in_another(setup) -> None:
    previewed = await setup.preview()
    result = await setup.register(previewed, namespace="other")
    assert result.status == "stale"
    assert ("org", "other") in setup.caller_checks
    assert setup.account_reads[-1][:2] == ("org", "other")
    assert setup.approval_scopes[-1] == "other"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_a_busy_source_lease_answers_overloaded(setup, monkeypatch) -> None:
    previewed = await setup.preview()

    @asynccontextmanager
    async def busy(org, namespace):
        raise OverloadedError("busy")
        yield

    monkeypatch.setattr(register.source_ops, "sources_lease", busy)
    assert (await setup.register(previewed)).status == "overloaded"


def test_only_the_registration_writes_an_active_worker_row() -> None:
    row = encode_worker_source(
        org="org",
        namespace="team",
        name="handbook",
        source_id=UUID(int=8),
        owner="alice",
        config=_config(),
        selection=(ResourceIdentity(type="resource", id="doc:one"),),
    )
    with pytest.raises(ValueError, match="only inactive"):
        source_store._raw_columns(row)


@pytest.mark.asyncio
async def test_the_registration_writer_refuses_any_other_row(monkeypatch) -> None:
    client = SimpleNamespace(insert=AsyncMock())
    monkeypatch.setattr(source_store, "_default_client", lambda: client)
    row = encode_worker_source(
        org="org",
        namespace="team",
        name="handbook",
        source_id=UUID(int=8),
        owner="alice",
        config=_config(),
        selection=(ResourceIdentity(type="resource", id="doc:one"),),
    )
    native = KnowledgeSource(
        org="org", namespace="team", name="handbook", kind="gdrive", source_id=str(UUID(int=8))
    )
    history = row.worker_history
    damaged = replace(row, worker_history=replace(history, config_json=json.dumps({"other": "x"})))
    for refused in (replace(row, active=False), native, damaged, replace(row, secret_enc="x")):
        with pytest.raises(ValueError):
            await source_store.insert_worker_registration(refused)
    client.insert.assert_not_awaited()
    await source_store.insert_worker_registration(row)
    client.insert.assert_awaited_once()


def _config():
    return WorkerSourceConfig(
        version=1,
        worker_id=_WORKER,
        profile_digest=_DIGEST,
        approval_generation=7,
        owner_connection_id=_CONNECTION,
        owner_connection_generation=9,
        selection_generation=1,
        mode="live",
        reader_policy="owner_only",
    )


def test_no_wire_field_names_the_owner_or_the_source_id() -> None:
    """`replaces` is the one field that names a source id, and only the caller's own: a
    request that names another owner's source reads as one that names none."""
    fields = set(WorkerPreviewInput.model_fields)
    assert fields == {
        "org",
        "namespace",
        "name",
        "worker_id",
        "profile_digest",
        "connection_id",
        "mode",
        "interval_seconds",
        "team_access",
        "selection",
        "replaces",
    }
    assert set(WorkerRegisterInput.model_fields) == fields | {"fingerprint", "evidence"}


def _held(setup: _Setup, monkeypatch: pytest.MonkeyPatch, **changed: Any) -> KnowledgeSource:
    """The registry answers the row last written as the name's active source, created at
    a fixed time, and the collection has no mirror."""
    row = replace(
        source_store._source(setup.inserted[-1]),
        created_at=datetime(2001, 2, 3, 4, 5, 6),
        version=len(setup.inserted),
        **changed,
    )
    monkeypatch.setattr(setup_source.source_store, "get_source", AsyncMock(return_value=row))
    monkeypatch.setattr(setup_source.mirrors, "live_mirror", AsyncMock(return_value=""))
    return row


_THIRD = {"type": "resource", "id": "doc:three"}


@pytest.mark.asyncio
async def test_a_replacement_plans_the_next_generation_under_the_held_id(
    setup, monkeypatch
) -> None:
    """Fails when a replacement's proof, evidence or row carries a new source id or the
    first generation, when it checks the name as free, when its row loses the held
    creation time or resets the source's sync state, or when a paused source's
    replacement is written resumed."""
    first = await setup.register(await setup.preview())
    held = _held(setup, monkeypatch)
    setup.channel.checked.clear()
    setup.free.reset_mock()
    selection = [_SELECTION[1], _THIRD]
    previewed = await setup.preview(replaces=str(first.source_id), selection=selection)
    assert previewed.status == "ok", previewed
    assert (previewed.adds, previewed.removes, previewed.keeps) == (1, 1, 1)
    assert (previewed.team_links_end, previewed.retiring) == (False, 0)
    # The proof is made for the held source at the generation after the held one.
    assert [scope.resource_id for scope in setup.channel.checked] == ["doc:two", "doc:three"]
    assert {scope.source_id for scope in setup.channel.checked} == {first.source_id}
    assert {scope.selection_generation for scope in setup.channel.checked} == {2}
    setup.writes.clear()
    result = await setup.register(previewed, replaces=str(first.source_id), selection=selection)
    assert result.status == "ok", result
    assert (result.source_id, result.name) == (first.source_id, "handbook")
    assert (result.copies, result.retiring) == ("none", 0)
    # The name is held: no free-name or quota check, and the sync state is not reset.
    setup.free.assert_not_awaited()
    assert setup.writes == [source_store.TABLE]
    row = setup.inserted[-1]
    assert (row["source_id"], row["created_at"]) == (held.source_id, held.created_at)
    assert (row["owner_subject"], row["created_by"]) == ("alice", "alice")
    config, selected = decode_worker_source(source_store._source(row))
    assert [item.id for item in selected] == ["doc:two", "doc:three"]
    assert (config.selection_generation, config.paused) == (2, False)

    # A paused source's replacement stays paused, at the next generation again.
    paused = config.model_copy(update={"paused": True})
    stored = encode_worker_source(
        org="org",
        namespace="team",
        name="handbook",
        source_id=first.source_id,
        owner="alice",
        config=paused,
        selection=selected,
    )
    await source_store.insert_worker_registration(stored)
    _held(setup, monkeypatch)
    again = await setup.preview(replaces=str(first.source_id), selection=[_THIRD])
    assert (again.status, again.adds, again.removes, again.keeps) == ("ok", 0, 1, 1)
    assert (
        await setup.register(again, replaces=str(first.source_id), selection=[_THIRD])
    ).status == "ok"
    config, selected = decode_worker_source(source_store._source(setup.inserted[-1]))
    assert [item.id for item in selected] == ["doc:three"]
    assert (config.selection_generation, config.paused) == (3, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held",
    [
        {"source_id": str(UUID(int=77))},
        {"owner_subject": "bob", "created_by": "bob"},
        {"active": False},
    ],
    ids=["another-id", "another-owner", "not-a-registration"],
)
async def test_a_replacement_of_a_source_that_is_not_the_callers_reads_as_missing(
    setup, monkeypatch, held
) -> None:
    """Fails when a preview or a registration that names another source's id, another
    owner's source or a row that is no current registration answers anything but the
    `denied` a name without a source gets, or reaches the worker or the registry."""
    first = await setup.register(await setup.preview())
    _held(setup, monkeypatch)
    previewed = await setup.preview(replaces=str(first.source_id))
    assert previewed.status == "ok"
    setup.channel.checked.clear()
    setup.account_reads.clear()
    for found in (_held(setup, monkeypatch, **held), None):
        if found is None:
            monkeypatch.setattr(
                setup_source.source_store, "get_source", AsyncMock(return_value=None)
            )
        assert (await setup.preview(replaces=str(first.source_id))).status == "denied"
        refused = await setup.register(previewed, replaces=str(first.source_id))
        assert refused.model_dump(exclude_none=True) == {"status": "denied"}
    assert not setup.channel.checked and not setup.account_reads
    assert len(setup.inserted) == 1


@pytest.mark.asyncio
async def test_a_replacement_changes_nothing_but_the_selection(setup, monkeypatch) -> None:
    """Fails when a replacement is planned onto an approval whose generation moved since
    the registration: the row would take up authority its registration never had."""
    first = await setup.register(await setup.preview())
    _held(setup, monkeypatch)
    setup.approval = WorkerApproval(8, LIVE, False, True)
    assert (await setup.preview(replaces=str(first.source_id))).status == "denied"
    assert len(setup.inserted) == 1


@pytest.mark.asyncio
async def test_the_copies_to_retire_are_counted_from_one_listing(setup, monkeypatch) -> None:
    """Fails when the stored copies and the ones the selection does not hold are counted
    from more than one read of the mirror: a copy a running turn writes or retires between
    two reads would move one count and not the other, so a removed resource's copy could
    answer as kept."""
    await setup.register(await setup.preview())
    row = _held(setup, monkeypatch)
    config, selected = decode_worker_source(row)
    held = setup_source.HeldRegistration(
        source=row, config=config.model_copy(update={"mode": "snapshot"}), selection=selected
    )
    monkeypatch.setattr(setup_source.mirrors, "live_mirror", AsyncMock(return_value="mirror"))
    removed = resource_uri(row.source_id, "doc:removed")
    stored = [resource_uri(row.source_id, item.id) for item in selected] + [removed]
    listing = AsyncMock(return_value=[{"source_uri": uri} for uri in stored])
    monkeypatch.setattr(setup_source.source_store, "source_revisions", listing)
    for read in ("count_documents", "copies_at"):
        monkeypatch.setattr(setup_source.source_store, read, AsyncMock(side_effect=AssertionError))
    assert await setup_source.copies_outside(held, selected) == (3, 1)
    assert await setup_source.copies_outside(held, selected[:1]) == (3, 2)
    tag = source_id_tag(row.source_id)
    assert listing.await_args_list == [call("org", "mirror", tag, searchable_only=False)] * 2
    listing.return_value = []
    assert await setup_source.copies_outside(held, selected) == (0, 0)


def test_a_new_registrations_fingerprint_is_unchanged() -> None:
    """Fails when a new registration's plan hashes to another fingerprint than a build
    without `paused` in the setup state computes: a preview made on one build of a
    rolling upgrade would register as `stale` on the other. The pinned value is that
    build's for this state."""
    items = tuple(ResourceIdentity(**item) for item in _SELECTION)
    connection = ReaderConnection("alice", _WORKER, _CONNECTION, 9, _DIGEST)
    account = ApprovedWorkerAccount("org", connection, 7, active=True, modes=frozenset({"live"}))
    caller = SetupCaller("org", "alice", "assistant")
    destination = SetupDestination(
        "org", "team", UUID(int=6), "team", 1, 1, caller, ordinary=True, can_write=True
    )
    grant = VerifiedSelectionGrant(
        "org", connection, 7, selection_sha256(items), 1000, 1300, "team", UUID(int=6),
        UUID(int=5), 1,
    )  # fmt: skip
    state = SetupState(caller, destination, account, grant, UUID(int=5), 1, 1, 1100)
    plan = plan_worker_setup(state, SetupIntent(items, "live"))
    assert plan.config.paused is False
    assert plan.fingerprint == "083312f2252fd348a1b6b8f9c260f7c81152d85c9be795c95f701e3c487f1094"
    # The flag is part of what a replacement of a paused source is confirmed against.
    paused = plan_worker_setup(replace(state, paused=True), SetupIntent(items, "live"))
    assert paused.config.paused is True and paused.fingerprint != plan.fingerprint


@pytest.mark.parametrize(
    "fields",
    [
        {"selection": []},
        {"selection": [_SELECTION[0], _SELECTION[0]]},
        {
            "selection": [
                {"type": "resource", "id": f"doc:{i}"} for i in range(MAX_SETUP_RESOURCES + 1)
            ]
        },
        {"name": "Handbook"},
        {"name": "h"},
        {"profile_digest": "B" * 64},
    ],
    ids=["empty", "duplicate", "too-many", "upper-case", "short", "digest"],
)
def test_an_invalid_setup_is_refused_as_input(fields) -> None:
    with pytest.raises(pydantic.ValidationError):
        WorkerPreviewInput(**_body(**fields))


def test_the_setup_ops_need_a_writer_with_a_whole_namespace_token() -> None:
    preview_op = OPERATIONS_BY_NAME["knowledge.source.worker_preview"]
    register_op = OPERATIONS_BY_NAME["knowledge.source.worker_register"]
    assert preview_op.required_role == register_op.required_role == Role.WRITER
    # Not idempotent: no cached answer replays evidence the proof gave earlier.
    assert not preview_op.idempotent and not preview_op.audit
    assert not register_op.idempotent and register_op.audit
    assert {preview_op.name, register_op.name} <= NARROW_REFUSED_OPS
    assert preview_op.maturity == register_op.maturity == "experimental"


@pytest.mark.asyncio
async def test_an_owner_erasure_that_deleted_the_account_first_refuses_the_registration(
    setup,
) -> None:
    previewed = await setup.preview()
    assert not await setup.erase_owner()
    assert (await setup.register(previewed)).status == "denied"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_an_owner_erasure_during_the_registration_waits_for_the_row_and_finds_it(
    setup, monkeypatch
) -> None:
    previewed = await setup.preview()
    erasures: list[asyncio.Task[bool]] = []
    write = setup.insert

    async def insert(table, rows):
        # The erasure starts at the registration's first write, while it holds its locks,
        # and gets every chance to run before the row lands.
        if not erasures:
            erasures.append(asyncio.create_task(setup.erase_owner()))
        for _ in range(10):
            await asyncio.sleep(0)
        assert not erasures[0].done() and setup.account is not None
        await write(table, rows)

    monkeypatch.setattr(setup, "insert", insert)
    assert (await setup.register(previewed)).status == "ok"
    # Its scan ran after the insert, so the owner's row did not outlive the erasure.
    assert await erasures[0] is True
    assert setup.account is None and not setup.inserted


@pytest.mark.asyncio
async def test_a_writer_holding_the_account_row_answers_overloaded(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    monkeypatch.setattr(
        setup_source.accounts, "reader_account_on", AsyncMock(side_effect=WorkerRowBusy)
    )
    assert (await setup.register(previewed)).status == "overloaded"
    assert not setup.inserted


@pytest.mark.asyncio
async def test_an_erasure_the_postgres_ledger_holds_is_denied_under_the_lock(
    setup, monkeypatch
) -> None:
    previewed = await setup.preview()
    monkeypatch.setattr(setup_source, "namespace_erasing", AsyncMock(return_value=True))
    assert (await setup.register(previewed)).status == "denied"
    assert not setup.inserted


def _registry(path) -> KeptCH:
    return KeptCH(
        path,
        ddl("knowledge_sources"),
        ddl("namespaces"),
        ddl("erasure_requests"),
        ddl("documents"),
        ddl("code_index_state"),
    )


@pytest.fixture
def registry(setup, monkeypatch, tmp_path):
    """The real registry checks of `knowledge.source.add` over clickhouse-local."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = _registry(tmp_path)
    for name, check in _REGISTRY_CHECKS.items():
        monkeypatch.setattr(source_ops, name, check)
    monkeypatch.setattr(source_store, "_default_client", lambda: ch)
    monkeypatch.setattr(ledger, "_default_client", lambda: ch)
    return ch


async def _native(ch: KeptCH, name: str, **fields: Any) -> None:
    row = {
        "org": "org",
        "namespace": "team",
        "name": name,
        "source_id": str(UUID(int=99)),
        "kind": "gdrive",
        "source_kind": "gdrive",
        "active": False,
    }
    await ch.insert(source_store.TABLE, [row | fields])


@pytest.mark.asyncio
async def test_a_worker_source_counts_in_the_personal_quota_class(
    setup, registry, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_sources_max_per_namespace", 1)
    monkeypatch.setattr(settings, "knowledge_connected_sources_max_per_person", 1)
    assert (await setup.register(await setup.preview())).status == "ok"
    stored = await source_store.get_source("org", "team", "handbook")
    assert stored is not None and stored.credential_mode == "worker"
    assert await source_store.active_count("org", "team", connected=True) == 1
    assert await source_store.active_count("org", "team") == 0
    # An administrator's shared source still has the shared quota's one slot.
    await source_ops._require_free("org", "team", "shared")
    # The owner's next source on their own account, worker or connected, is over the cap.
    with pytest.raises(ValidationError) as refused:
        await setup.preview(name="second")
    assert refused.value.to_detail()["code"] == "SOURCE_QUOTA"
    with pytest.raises(ValidationError):
        await source_ops._require_free("org", "team", "connected", owner_subject="alice")
    await source_ops._require_free("org", "team", "connected", owner_subject="bob")
    # The per-namespace cap of that class counts the worker source too.
    monkeypatch.setattr(settings, "knowledge_connected_sources_max_per_person", 8)
    monkeypatch.setattr(settings, "knowledge_connected_sources_max_per_namespace", 1)
    with pytest.raises(ValidationError):
        await source_ops._require_free("org", "team", "connected", owner_subject="bob")
    # The registered name is taken, as `knowledge.source.add` finds it.
    monkeypatch.setattr(settings, "knowledge_connected_sources_max_per_namespace", 64)
    assert (await setup.preview()).status == "name_taken"


@pytest.mark.asyncio
async def test_a_removed_sources_name_is_refused_as_the_add_refuses_it(setup, registry) -> None:
    await _native(registry, "kept")
    await registry.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, tags, actor)"
        " VALUES ('org', 'team', 'gdrive://kept/1', ['source:kept'], {actor:String})",
        {"actor": SYNC_WORKER_ACTOR},
    )
    await _native(registry, "mirrored", access="mirrored", credential_mode="connected")
    await _native(registry, "retired", source_kind="mcp", kind="", credential_mode="worker")
    for name, code in (("kept", "SOURCE_DOCUMENTS_KEPT"), ("mirrored", "SOURCE_NOT_SERVED")):
        with pytest.raises(ValidationError) as refused:
            await setup.preview(name=name)
        assert refused.value.to_detail()["code"] == code
    # A removed worker source keeps its name.
    assert (await setup.preview(name="retired")).status == "name_taken"
    assert not setup.channel.checked


class _InsertLost(Exception):
    """The registry insert raised; whether the server may still apply it is the test's."""


class _Hold:
    """The fence's clock and sleep: a sleep is recorded and waits for `release`, then
    moves the clock past it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.released = asyncio.Event()

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        await self.released.wait()
        self.now += seconds


def _lost_insert(setup: _Setup, monkeypatch, *, unanswered: bool) -> tuple[_Hold, asyncio.Event]:
    """A registration under a source lease whose sends end at 1050: the insert raises,
    with its send unanswered or answered."""
    hold, sent = _Hold(), asyncio.Event()
    idle: list[float] = []
    monkeypatch.setattr(setup_source, "time", SimpleNamespace(monotonic=hold.monotonic))
    monkeypatch.setattr(
        setup_source,
        "asyncio",
        SimpleNamespace(sleep=hold.sleep, CancelledError=asyncio.CancelledError),
    )
    monkeypatch.setattr(setup_source.rmt_carry, "lease_writes_end", lambda: 1050.0)
    monkeypatch.setattr(setup_source.rmt_carry, "unanswered_claim_writes", lambda: unanswered)

    async def allow_idle(conn, seconds: float) -> None:
        idle.append(seconds)

    async def insert(table, rows):
        sent.set()
        raise _InsertLost()

    monkeypatch.setattr(setup_source.row_lock, "allow_idle", allow_idle)
    monkeypatch.setattr(setup, "insert", insert)
    setup.idle = idle
    return hold, sent


@pytest.mark.asyncio
async def test_an_unanswered_insert_holds_the_fence_until_its_send_can_no_longer_run(
    setup, monkeypatch
) -> None:
    previewed = await setup.preview()
    hold, sent = _lost_insert(setup, monkeypatch, unanswered=True)
    registration = asyncio.create_task(setup.register(previewed))
    await sent.wait()
    erasure = asyncio.create_task(setup.erase_owner())
    for _ in range(20):
        await asyncio.sleep(0)
    # The transaction stays open until the lease's last send can no longer run, and the
    # erasure's account delete waits behind it.
    assert hold.sleeps == [50.0] and setup.knowledge.readers == 1
    assert not erasure.done() and setup.account is not None
    assert setup.idle == [60.0]
    # The server applies the lost insert before its bound.
    setup.inserted.append({"namespace": "team", "owner_subject": "alice"})
    hold.released.set()
    with pytest.raises(_InsertLost):
        await registration
    # Released at the bound; the erasure then deletes the account and finds the row.
    assert hold.now == 1050.0
    assert await erasure is True
    assert setup.account is None and not setup.inserted


@pytest.mark.asyncio
async def test_an_answered_insert_refusal_releases_the_fence_at_once(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    hold, _ = _lost_insert(setup, monkeypatch, unanswered=False)
    with pytest.raises(_InsertLost):
        await setup.register(previewed)
    assert hold.sleeps == [] and setup.knowledge.readers == 0
    assert not await setup.erase_owner() and setup.account is None


@pytest.mark.asyncio
async def test_a_cancelled_registration_still_holds_until_the_bound(setup, monkeypatch) -> None:
    previewed = await setup.preview()
    hold, sent = _lost_insert(setup, monkeypatch, unanswered=True)
    registration = asyncio.create_task(setup.register(previewed))
    await sent.wait()
    for _ in range(5):
        await asyncio.sleep(0)
    registration.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not registration.done() and setup.knowledge.readers == 1
    hold.released.set()
    with pytest.raises(asyncio.CancelledError):
        await registration
    assert hold.now == 1050.0 and setup.knowledge.readers == 0


@pytest.mark.asyncio
async def test_a_cancelled_anyio_scope_neither_spins_nor_ends_the_hold_early(
    setup, monkeypatch
) -> None:
    """anyio cancels again at every await of a cancelled scope; the shielded hold waits
    once, to its bound, and then raises the insert's own error."""
    previewed = await setup.preview()
    hold, sent = _lost_insert(setup, monkeypatch, unanswered=True)
    scopes: list[anyio.CancelScope] = []

    async def register() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await setup.register(previewed)

    registration = asyncio.create_task(register())
    await sent.wait()
    scopes[0].cancel()
    for _ in range(50):
        await asyncio.sleep(0)
    assert hold.sleeps == [50.0] and not registration.done()
    assert setup.knowledge.readers == 1
    hold.released.set()
    with pytest.raises(_InsertLost):
        await registration
    assert hold.now == 1050.0
    assert hold.sleeps == [50.0] and setup.knowledge.readers == 0


@pytest.mark.asyncio
async def test_the_registration_is_stamped_before_the_callers_authority_is_checked(
    setup, monkeypatch
) -> None:
    """An owner erasure keeps rows registered at or after its revocation cutoff; a row is
    stamped no later than the check that admitted it, so a cutoff after that check
    reaches it."""
    previewed = await setup.preview()
    events: list[str] = []
    stamped = datetime(2030, 1, 2, 3, 4, 5)  # the registry's naive UTC

    def now() -> datetime:
        events.append("stamp")
        return stamped

    async def writer(auth, org, namespace) -> str:
        events.append("check")
        return "alice"

    monkeypatch.setattr(register, "naive_utc_now_seconds", now)
    monkeypatch.setattr(register, "require_worker_writer", writer)
    monkeypatch.setattr(setup_source, "require_worker_writer", writer)
    assert (await setup.register(previewed)).status == "ok"
    assert events == ["check", "stamp", "check"]
    [row] = setup.inserted
    assert row["created_at"] == stamped


def test_an_unanswered_insert_under_a_real_claim_holds_past_its_timeout(monkeypatch) -> None:
    """Under `leases.holding(settle_writes=True)` the fence holds until the claim's last
    send can no longer run, past the claim's work timeout, which then answers 503."""
    from tests.unit.clock_fake import idle_time
    from tests.unit.test_claim_write_settlement import Keeper

    keeper = Keeper(monkeypatch)
    clock = keeper.clock
    monkeypatch.setattr(setup_source, "time", SimpleNamespace(monotonic=clock.monotonic))
    readers: list[int] = []

    @asynccontextmanager
    async def transaction(org, namespace):
        readers.append(1)
        try:
            yield SimpleNamespace()
        finally:
            readers.append(-1)

    idle = AsyncMock()
    monkeypatch.setattr(setup_source.row_lock, "scope_transaction", transaction)
    monkeypatch.setattr(setup_source.row_lock, "allow_idle", idle)
    monkeypatch.setattr(setup_source, "namespace_erasing", AsyncMock(return_value=False))
    monkeypatch.setattr(setup_source, "resolve", AsyncMock(return_value="authority"))
    setup = WorkerPreviewInput(**_body())
    seen: dict[str, float] = {}

    async def registration() -> None:
        async with leases.holding("knowledge-source:org:team", ttl_s=60, settle_writes=True):
            lease = keeper.keys["knowledge-source:org:team"][0]
            end = min(
                clock() + leases.work_left(lease, 60),
                lease.renewed_at + 60 - rmt_carry.send_bound_s(),
            )
            seen["end"] = end
            seen["writes_end"] = rmt_carry.lease_writes_end()
            async with setup_source.account_fence(setup, "alice", None):
                keeper.send("registration")
                raise _InsertLost()

    with asyncio.Runner() as runner, idle_time(runner.get_loop(), clock):
        with pytest.raises(leases.ClaimExpired):
            runner.run(registration())
    assert seen["writes_end"] == seen["end"] + rmt_carry.send_bound_s()
    # Held past the claim's work timeout, to the end of its last send's bound.
    assert clock() >= seen["writes_end"] > seen["end"]
    assert readers == [1, -1]
    idle.assert_awaited_once()
    assert idle.await_args.args[1] == pytest.approx(seen["writes_end"] - 1000.0 + 10)


def test_the_preview_client_timeout_outlasts_the_largest_proof() -> None:
    # A full selection's proof runs inline, so an SDK must wait for all of it.
    op = OPERATIONS_BY_NAME["knowledge.source.worker_preview"]
    assert op.client_timeout_s >= proof_seconds(MAX_SETUP_RESOURCES)


def test_the_generated_references_carry_the_whole_mode_description() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    described = WorkerPreviewInput.model_fields["mode"].description
    assert described and "unavailable" in described
    for generated in (
        "sdk/typescript/src/generated/ops.ts",
        "docs/reference/operations/knowledge.md",
    ):
        assert described in (root / generated).read_text(), generated
