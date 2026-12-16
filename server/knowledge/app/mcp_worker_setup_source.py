"""Resolve a worker source setup from current Loom authority, and carry its selection
evidence from the preview to the registration.

The preview proves the selection through the caller's own linked account. Any server
process may answer the registration, so the preview returns the proof's grant sealed
under the deployment's root secret, and the registration opens it and checks it against
authority it resolves again; the grant binds the source ID, which the preview mints or,
for a request that replaces a source's selection, is that source's own."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

import anyio
from pydantic import BaseModel, ConfigDict, ValidationError

from server.core import rmt_carry
from server.core.ch import sequential_reads
from server.core.errors import ErasureRunningError
from server.core.errors import ValidationError as RequestError
from server.core.secrets_at_rest import open_sealed, seal
from server.knowledge.app import mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.app.mcp_worker_approval import (
    WorkerSetupRefused,
    namespace_erasing,
    require_worker_writer,
)
from server.knowledge.app.mcp_worker_read import WorkerAccountScope
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_selection import SelectionAuthority
from server.knowledge.domain.mcp_identity import ResourceIdentity, resource_uri
from server.knowledge.domain.mcp_worker_setup import (
    ApprovedWorkerAccount,
    SetupCaller,
    SetupDestination,
    SetupIntent,
    SetupState,
    VerifiedSelectionGrant,
    WorkerSetupPlan,
)
from server.knowledge.domain.mcp_worker_source import (
    ReaderConnection,
    WorkerMode,
    WorkerSourceConfig,
    WorkerSourceRefused,
    decode_worker_source,
)
from server.knowledge.domain.sources import KnowledgeSource, source_id_tag
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store import pg_mcp_worker_enrollment as accounts
from server.knowledge.store import pg_worker_row_lock as row_lock
from server.knowledge.store import sources as source_store
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from asyncpg import Connection

    from server.auth.jwt import AuthInfo
    from server.knowledge.api.models_worker_setup import (
        WorkerCapabilitiesInput,
        WorkerResourcesInput,
        WorkerSourceSetup,
    )
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes

_EVIDENCE_PURPOSE = "knowledge_sources.worker_setup_evidence"
# Loom keeps no generation of a collection, its grants or its source policy; the
# registration checks the caller's role afresh under the source lease instead.
_UNVERSIONED = 1
FIRST_SELECTION = 1  # a new registration's selection generation
_IDLE_MARGIN_S = 10  # not a setting: idle allowance past the last send, for the commit

type SetupStatus = Literal["denied", "name_taken", "overloaded", "unavailable"]


class SetupRefused(Exception):
    """A setup step's answer other than `ok`."""

    def __init__(self, status: SetupStatus) -> None:
        super().__init__(status)
        self.status: SetupStatus = status


class EvidenceStale(Exception):
    """The registration carries no evidence this deployment sealed for its source name."""


def caller_agent(auth: AuthInfo) -> str:
    """The calling agent a preview is bound to; a person's own session names none, so
    the person stands for it."""
    return auth.agent_principal.removeprefix("agent:") or auth.subject


def destination_id(org: str, namespace: str) -> UUID:
    """A stable ID for the collection, which Loom names only by org and namespace."""
    return uuid.uuid5(uuid.NAMESPACE_URL, "loom:collection:" + json.dumps([org, namespace]))


def intent_of(setup: WorkerSourceSetup) -> SetupIntent:
    return SetupIntent(
        tuple(setup.selection),
        setup.mode,
        interval_seconds=setup.interval_seconds,
        share_with_team=setup.team_access,
    )


def servable(setup: WorkerSourceSetup) -> bool:
    """A live registration, owner-only or, while the deployment serves team reads, shared
    with the collection; or an owner-only snapshot or selected refresh while it keeps
    worker copies. A team source keeps no copy: each reader reads live, through their own
    account."""
    if setup.team_access:
        return setup.mode == "live" and settings.knowledge_source_worker_team_reads_enabled
    return setup.mode == "live" or settings.knowledge_source_worker_copies_enabled


@dataclass(frozen=True, repr=False)
class SetupAuthority:
    """The caller's approved, linked account as one setup step read it."""

    org: str
    namespace: str
    account: ApprovedWorkerAccount
    team_approved: bool

    def selection(self, source_id: UUID, generation: int) -> SelectionAuthority:
        return SelectionAuthority(
            self.org,
            self.namespace,
            destination_id(self.org, self.namespace),
            source_id,
            generation,
            self.account.approval_generation,
            self.account.connection,
        )

    def state(
        self,
        agent: str,
        source_id: UUID,
        grant: VerifiedSelectionGrant | None,
        now: int,
        *,
        generation: int,
        paused: bool = False,
    ) -> SetupState:
        """The state a plan is made from: `generation` is the selection generation the
        plan writes, and `paused` the held registration's flag when it replaces one."""
        caller = SetupCaller(self.org, self.account.connection.owner, agent)
        destination = SetupDestination(
            self.org,
            self.namespace,
            destination_id(self.org, self.namespace),
            # A person's own place takes no source (`require_registrable`), so the
            # destination is a shared one the caller writes, as the caller check proved.
            "team",
            _UNVERSIONED,
            _UNVERSIONED,
            caller,
            ordinary=True,
            can_write=True,
            team_approved=self.team_approved,
        )
        return SetupState(
            caller,
            destination,
            self.account,
            grant,
            source_id,
            generation,
            _UNVERSIONED,
            now,
            # The sync keeps a copy in the mirror, whose retirement queue and erasure
            # remove it, only while copies are on.
            store_qualified=settings.knowledge_source_worker_copies_enabled,
            erasure_qualified=settings.knowledge_source_worker_copies_enabled,
            paused=paused,
        )


async def approved_account(
    org: str,
    namespace: str,
    worker_id: UUID,
    profile_digest: str,
    connection_id: UUID,
    owner: str,
    routes: WorkerRoutes,
    *,
    conn: Connection | None = None,
) -> tuple[approvals.WorkerApproval, frozenset[WorkerMode], accounts.AccountState]:
    """The collection's current approval of the profile within the routes file, the modes
    both allow, and `owner`'s own account linked under it: `unavailable` without an active
    approval that allows `live`, `denied` when the account row is missing, inactive or on
    another profile. The account row is keyed by `owner`, so another person's connection
    is a missing row. On `conn`, an authority transaction, both rows are read locked
    until it ends, and a row a writer holds answers `overloaded`."""
    if current_routes() is not routes:
        raise SetupRefused("unavailable")
    key = approvals.ApprovalKey(org, namespace, worker_id, profile_digest)
    try:
        if conn is None:
            approval = await approvals.current(key)
            row = await accounts.current_reader_account(
                org, namespace, owner, worker_id, connection_id
            )
        else:
            approval = await approvals.current_on(conn, key, lock=True)
            row = await accounts.reader_account_on(
                conn, org, namespace, owner, worker_id, connection_id, lock=True
            )
    except WorkerRowBusy:
        raise SetupRefused("overloaded") from None
    modes: frozenset[WorkerMode] = frozenset(
        mode
        for mode, bit in approvals.MODE_BITS.items()
        if approval is not None
        and approval.modes & bit
        and routes.permits(worker_id, org, profile_digest, mode, False)
    )
    if approval is None or not approval.active or "live" not in modes:
        raise SetupRefused("unavailable")
    if row is None or row[0] != profile_digest or not row[1].active:
        raise SetupRefused("denied")
    return approval, modes, row[1]


async def account_scope(
    named: WorkerResourcesInput | WorkerCapabilitiesInput, owner: str, routes: WorkerRoutes
) -> WorkerAccountScope:
    """`owner`'s own account under the collection's approval (`approved_account`), as one
    read found it, for a call that reads the account through its worker."""
    approval, _, state = await approved_account(
        named.org,
        named.namespace,
        named.worker_id,
        named.profile_digest,
        named.connection_id,
        owner,
        routes,
    )
    return WorkerAccountScope(
        named.worker_id,
        named.org,
        named.namespace,
        owner,
        named.connection_id,
        state.generation,
        named.profile_digest,
        approval.generation,
    )


async def resolve(
    setup: WorkerSourceSetup, owner: str, routes: WorkerRoutes, *, conn: Connection | None = None
) -> SetupAuthority:
    """The collection's current approval within the routes file, and the caller's own
    account linked under it (`approved_account`), as the authority of one setup step."""
    org, worker, digest = setup.org, setup.worker_id, setup.profile_digest
    approval, modes, state = await approved_account(
        org, setup.namespace, worker, digest, setup.connection_id, owner, routes, conn=conn
    )
    # Team reads need the provision's team access for the mode as well as the approval's:
    # each read checks both again (`CurrentRead`, `fence_live_delivery`).
    team = approval.team_access and routes.permits(worker, org, digest, setup.mode, True)
    account = ApprovedWorkerAccount(
        org,
        ReaderConnection(owner, worker, setup.connection_id, state.generation, digest),
        approval.generation,
        active=True,
        modes=modes,
        verified_resource_space=state.resource_space,
        # Every team read checks its reader's own link, account and realm.
        exact_reader_checks=team,
    )
    return SetupAuthority(org, setup.namespace, account, team)


async def require_caller(setup: WorkerSourceSetup, auth: AuthInfo, owner: str) -> None:
    """The caller check again, which must find the same caller."""
    try:
        if await require_worker_writer(auth, setup.org, setup.namespace) != owner:
            raise SetupRefused("denied")
    except WorkerSetupRefused:
        raise SetupRefused("denied") from None


async def recheck(
    setup: WorkerSourceSetup,
    auth: AuthInfo,
    owner: str,
    routes: WorkerRoutes,
    *,
    held: HeldRegistration | None = None,
) -> SetupAuthority:
    """`resolve` after the caller check again and, for a replacement, after the
    registration is read again and found as `held`: any write of it since answers
    `denied`."""
    await require_caller(setup, auth, owner)
    if held is not None and await held_registration(setup, owner) != held:
        raise SetupRefused("denied")
    return await resolve(setup, owner, routes)


@asynccontextmanager
async def account_fence(
    setup: WorkerSourceSetup, owner: str, routes: WorkerRoutes
) -> AsyncIterator[SetupAuthority]:
    """`resolve` in an authority transaction the caller writes its registry row inside.

    The transaction holds the namespace's knowledge lock shared and the approval and
    account rows locked until the write has landed or can no longer land. An owner
    erasure deletes the account under that lock taken exclusively before it reads the
    registry, so either it deleted the account first and this answers `denied`, or it
    waits behind the transaction and then finds the row; when its wait runs out it ends
    with nothing deleted and a retry finds the account again. A write that raised with
    its send unanswered may still be applied, so the transaction stays open, whatever
    cancels the request, until the source lease's last send can no longer run
    (`rmt_carry.lease_writes_end`), at most the lease's TTL and the send bound away; the
    caller holds that lease. Meanwhile erasure of the collection waits or answers a
    retryable 503, its enrollment and approval writers can queue behind a waiting erasure,
    and its live frames wait on the source lock: the price of an unanswered insert, which
    erasure's correctness needs paid.

    Lock order: the caller already holds the source lease and, on the lease's own
    connection, the source lock exclusively; this takes the knowledge lock shared, then
    the row locks, which are NOWAIT. A live frame's fence takes the source lock before the
    knowledge lock, both shared. Owner and namespace erasure take the knowledge lock
    exclusively without any source lease or source lock, and owner erasure takes a source
    lease only once that transaction has ended, so nothing waits on this source lease
    while it holds the knowledge lock exclusively, and no wait closes a cycle. The source
    lock is not taken here again: it is held exclusively on the other connection."""
    writes_end = rmt_carry.lease_writes_end()
    if writes_end is None:
        raise RuntimeError("a registration fence runs under its namespace's source lease")
    async with row_lock.scope_transaction(setup.org, setup.namespace) as conn:
        # Idle while the registry write and any wait for it run.
        await row_lock.allow_idle(conn, writes_end - time.monotonic() + _IDLE_MARGIN_S)
        if await namespace_erasing(conn, setup.org, setup.namespace):
            raise SetupRefused("denied")
        authority = await resolve(setup, owner, routes, conn=conn)
        try:
            yield authority
        except BaseException:
            if rmt_carry.unanswered_claim_writes():
                await _hold_until(writes_end)
            raise


async def _hold_until(deadline: float) -> None:
    """Wait until `deadline` (monotonic), through cancellation, which is raised after.

    anyio cancels again at every await of a cancelled scope, so the wait is shielded from
    it; a one-off asyncio cancel (a timeout around the claim) is absorbed and remembered."""
    cancelled = False
    with anyio.CancelScope(shield=True):
        while (left := deadline - time.monotonic()) > 0:
            try:
                await asyncio.sleep(left)
            except asyncio.CancelledError:
                cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def require_registrable(org: str, namespace: str, name: str, owner: str) -> None:
    """The checks `knowledge.source.add` makes of a new source on `owner`'s own account: a
    collection that takes sources, no erasure that may still reach it, and a free name
    within the per-namespace and per-person quotas of sources on a person's account. A
    held name answers `name_taken`, an erasure `denied`; any other refusal is the add's
    own error."""
    try:
        await source_ops._require_source_namespace(org, namespace)
        await source_ops._require_no_erasure(org, namespace)
        await source_ops._require_free(org, namespace, name, owner_subject=owner)
    except ErasureRunningError:
        raise SetupRefused("denied") from None
    except RequestError as error:
        # An active source of the name, or a removed worker source that keeps it.
        if error.to_detail()["code"] in ("SOURCE_EXISTS", "SOURCE_WORKER_OWNED"):
            raise SetupRefused("name_taken") from None
        raise


@dataclass(frozen=True, repr=False)
class HeldRegistration:
    """The active registration a request replaces the selection of, as one read found it."""

    source: KnowledgeSource
    config: WorkerSourceConfig
    selection: tuple[ResourceIdentity, ...]


async def held_registration(setup: WorkerSourceSetup, owner: str) -> HeldRegistration:
    """The active source of the request's name, when it is the registration the request
    replaces: a source worker's registration whose ID is `replaces`, owned by `owner`, on
    the request's worker, profile, account, mode, interval and team access. Anything else
    answers `denied`, the word a name that holds no source gets."""
    with sequential_reads():
        source = await source_store.get_source(setup.org, setup.namespace, setup.name)
    try:
        if source is None:
            raise SetupRefused("denied")
        config, selection = decode_worker_source(source)
    except WorkerSourceRefused:
        raise SetupRefused("denied") from None
    if not (
        source.source_id == str(setup.replaces)
        and source.owner_subject == owner
        and config.worker_id == setup.worker_id
        and config.profile_digest == setup.profile_digest
        and config.owner_connection_id == setup.connection_id
        and config.mode == setup.mode
        and config.interval_seconds == setup.interval_seconds
        and (config.reader_policy == "current_team_access") == setup.team_access
    ):
        raise SetupRefused("denied")
    return HeldRegistration(source, config, selection)


async def require_replaceable(setup: WorkerSourceSetup, owner: str) -> HeldRegistration:
    """The checks a registration makes of its collection, that it takes sources and that
    no erasure may still reach it, then the registration the request replaces
    (`held_registration`). The name is held and no source is added, so neither the free
    name nor a source quota is checked. An erasure answers `denied`; a collection that
    takes no source answers the add's own error."""
    try:
        await source_ops._require_source_namespace(setup.org, setup.namespace)
        await source_ops._require_no_erasure(setup.org, setup.namespace)
    except ErasureRunningError:
        raise SetupRefused("denied") from None
    return await held_registration(setup, owner)


def require_selection_only(held: HeldRegistration, plan: WorkerSetupPlan) -> None:
    """A replacement's plan differs from the held registration in its selection and in the
    generation after the held one, and in nothing else: an approval or an account whose
    generation moved since the registration is not taken up by an edit (`denied`)."""
    generation = held.config.selection_generation + 1
    if plan.config != held.config.model_copy(update={"selection_generation": generation}):
        raise SetupRefused("denied")


async def copies_outside(
    held: HeldRegistration, selection: tuple[ResourceIdentity, ...]
) -> tuple[int, int]:
    """How many live copies the sync wrote for the registration its namespace's mirror
    stores, and how many of them `selection` does not hold, which the source's next turn
    retires. (0, 0) for a `live` registration, which keeps none, and for a namespace
    without a mirror. Both counts come from the one listing the turn's sweep reads, each
    copy judged by its own address, so they describe the same copies."""
    source = held.source
    if held.config.mode == "live":
        return 0, 0
    mirror = await mirrors.live_mirror(source.org, source.namespace)
    if not mirror:
        return 0, 0
    with sequential_reads():
        stored = await source_store.source_revisions(
            source.org, mirror, source_id_tag(source.source_id), searchable_only=False
        )
    selected = {resource_uri(source.source_id, item.id) for item in selection}
    return len(stored), sum(copy["source_uri"] not in selected for copy in stored)


class _Evidence(BaseModel):
    """A sealed selection grant and the source name it was previewed for."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    org: str
    namespace: str
    owner: str
    worker_id: UUID
    connection_id: UUID
    connection_generation: int
    profile_digest: str
    approval_generation: int
    resources_sha256: str
    confirmed_at: int
    expires_at: int
    destination_id: UUID
    source_id: UUID
    selection_generation: int


def seal_evidence(name: str, grant: VerifiedSelectionGrant) -> str:
    account = grant.connection
    evidence = _Evidence(
        name=name,
        org=grant.org,
        namespace=grant.namespace,
        owner=account.owner,
        worker_id=account.worker_id,
        connection_id=account.connection_id,
        connection_generation=account.connection_generation,
        profile_digest=account.profile_digest,
        approval_generation=grant.approval_generation,
        resources_sha256=grant.resources_sha256,
        confirmed_at=grant.confirmed_at,
        expires_at=grant.expires_at,
        destination_id=grant.destination_id,
        source_id=grant.source_id,
        selection_generation=grant.selection_generation,
    )
    return seal(_EVIDENCE_PURPOSE, evidence.model_dump_json())


def open_evidence(setup: WorkerSourceSetup, token: str) -> VerifiedSelectionGrant:
    """The grant the preview sealed for this source name; any other token, including one
    sealed before the root secret rotated, is stale."""
    plain = open_sealed(_EVIDENCE_PURPOSE, token)
    if plain is None:
        raise EvidenceStale()
    try:
        evidence = _Evidence.model_validate_json(plain)
    except ValidationError:
        raise EvidenceStale() from None
    if evidence.name != setup.name:
        raise EvidenceStale()
    account = ReaderConnection(
        evidence.owner,
        evidence.worker_id,
        evidence.connection_id,
        evidence.connection_generation,
        evidence.profile_digest,
    )
    return VerifiedSelectionGrant(
        evidence.org,
        account,
        evidence.approval_generation,
        evidence.resources_sha256,
        evidence.confirmed_at,
        evidence.expires_at,
        evidence.namespace,
        evidence.destination_id,
        evidence.source_id,
        evidence.selection_generation,
    )
