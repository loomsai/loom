"""Read opaque source worker authority from the deployment's Postgres store."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from uuid import UUID

from server.knowledge.app import connected_accounts
from server.knowledge.app.mcp_worker_authority import CurrentConnection, ReaderEnrollment
from server.knowledge.app.mcp_worker_protected import Deliver, LiveSourceDirectory
from server.knowledge.app.mcp_worker_read import WorkerReadRefused, WorkerReadScope
from server.knowledge.app.mcp_worker_routes import WorkerRoutes
from server.knowledge.domain.mcp_worker_source import ReaderConnection, WorkerMode
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store import pg_mcp_worker_enrollment as accounts
from server.knowledge.store import pg_mcp_worker_readers as readers
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy
from server.knowledge.store.sources import get_source

if TYPE_CHECKING:
    from asyncpg import Connection


async def current_connection(
    org: str, namespace: str, owner: str, worker_id: UUID, connection_id: UUID
) -> CurrentConnection | None:
    row = await accounts.current_reader_account(org, namespace, owner, worker_id, connection_id)
    if row is None:
        return None
    profile_digest, state = row
    binding = ReaderConnection(owner, worker_id, connection_id, state.generation, profile_digest)
    return CurrentConnection(binding, state.active, state.resource_space)


async def current_enrollment(
    org: str, namespace: str, source_id: UUID, requester: str
) -> ReaderEnrollment | None:
    row = await readers.current(readers.LinkKey(org, namespace, source_id, requester))
    if row is None or row.active is not True:
        return None
    return ReaderEnrollment(
        row.selection_generation,
        row.connection_id,
        row.connection_generation,
        row.link_generation,
    )


async def _account_space(
    conn: Connection, scope: WorkerReadScope, subject: str, connection: UUID, generation: int
) -> str | None:
    row = await accounts.reader_account_on(
        conn, scope.org, scope.namespace, subject, scope.worker_id, connection, lock=True
    )
    if row is None:
        raise WorkerReadRefused("denied")
    profile, account = row
    if profile != scope.profile_digest or not account.active or account.generation != generation:
        raise WorkerReadRefused("denied")
    return account.resource_space


async def fence_live_delivery(
    scope: WorkerReadScope, deliver: Deliver, deadline: float, recheck_source: Deliver
) -> None:
    """Keep revocation, erasure and source changes fenced until this frame has been
    handed off. `recheck_source` reads the source again under the source lock."""
    owner = scope.source_owner
    if owner.worker_id != scope.worker_id or owner.profile_digest != scope.profile_digest:
        raise WorkerReadRefused("denied")
    key = approvals.ApprovalKey(scope.org, scope.namespace, scope.worker_id, scope.profile_digest)
    async with (
        asyncio.timeout_at(deadline),
        approvals.scope_transaction(key, sources=True) as conn,
    ):
        await recheck_source()
        try:
            approval = await approvals.current_on(conn, key, lock=True)
            team = owner.owner != scope.requester
            if (
                approval is None
                or not approval.active
                or not approval.modes & approvals.LIVE
                or approval.generation != scope.approval_generation
                or (team and not approval.team_access)
            ):
                raise WorkerReadRefused("denied")
            if team:
                link_key = readers.LinkKey(
                    scope.org, scope.namespace, scope.source_id, scope.requester
                )
                link = await readers.current_on(conn, link_key, lock=True)
                if link != readers.Link(
                    scope.selection_generation,
                    scope.connection_id,
                    scope.connection_generation,
                    scope.enrollment_generation,
                    True,
                ):
                    raise WorkerReadRefused("denied")
            elif (
                scope.connection_id,
                scope.connection_generation,
                scope.enrollment_generation,
            ) != (
                owner.connection_id,
                owner.connection_generation,
                0,
            ):
                raise WorkerReadRefused("denied")

            space = await _account_space(
                conn, scope, owner.owner, owner.connection_id, owner.connection_generation
            )
            if team and (
                not space
                or space
                != await _account_space(
                    conn, scope, scope.requester, scope.connection_id, scope.connection_generation
                )
            ):
                raise WorkerReadRefused("denied")
        except WorkerRowBusy:
            # A row a writer holds refuses NOWAIT: the frame is withheld, not an outage.
            raise WorkerReadRefused("denied") from None
        if asyncio.get_running_loop().time() >= deadline:
            raise WorkerReadRefused("denied")
        await deliver()


def live_directory(routes: WorkerRoutes) -> LiveSourceDirectory:
    """Compose the canonical source and account stores with a provisioned route registry."""

    async def approval(
        org: str, namespace: str, worker: UUID, profile: str, mode: WorkerMode, team: bool
    ) -> int | None:
        if not routes.permits(worker, org, profile, mode, team):
            return None
        return await approvals.current_generation(org, namespace, worker, profile, mode, team)

    return LiveSourceDirectory(
        source=get_source,
        connection=current_connection,
        enrollment=current_enrollment,
        worker=routes.get,
        worker_approval=approval,
        fence_delivery=fence_live_delivery,
        owner_standing=connected_accounts.team_owner_standing,
    )
