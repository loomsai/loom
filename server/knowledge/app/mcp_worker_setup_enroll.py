"""Link a collection member's own operator-provisioned worker account.

The caller is checked first, so only someone who may read the collection learns that
the deployment, its approval or its worker cannot enroll accounts (`unavailable`). The
account is enrolled for the authenticated caller in the collection named, under that
collection's current approval of the profile; nothing else is read or written."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import WorkerEnrollInput, WorkerEnrollOutput
from server.knowledge.app.mcp_worker_approval import (
    WorkerSetupRefused,
    namespace_erasing,
    require_worker_member,
    write_origin,
)
from server.knowledge.app.mcp_worker_enrollment import EnrollmentRefused
from server.knowledge.app.mcp_worker_enrollment_flow import (
    CHALLENGE_SECONDS,
    EnrollmentAuthority,
    link_worker_account,
)
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy

if TYPE_CHECKING:
    from asyncpg import Connection

    from server.auth.jwt import AuthInfo
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes


async def handle_worker_enroll(input: WorkerEnrollInput) -> WorkerEnrollOutput:
    generation = int(input.connection_generation)
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerEnrollOutput(status="denied")
        try:
            owner = await require_worker_member(auth, input.org, input.namespace)
        except WorkerSetupRefused:
            return WorkerEnrollOutput(status="denied")
        key = approvals.ApprovalKey(
            input.org, input.namespace, input.worker_id, input.profile_digest
        )
        authority = await enrollment_authority(key, auth, owner)
        if authority is None:
            return WorkerEnrollOutput(status="unavailable")
        # A challenge expires `CHALLENGE_SECONDS` after its whole-second issue time, which
        # may be up to a second before now: end a second sooner, so an enrollment that
        # outlasts its challenge answers `timeout`, not a refusal of the expired grant.
        deadline = asyncio.get_running_loop().time() + CHALLENGE_SECONDS - 1
        try:
            linked = await link_worker_account(
                authority,
                connection_id=input.connection_id,
                generation=generation,
                deadline=deadline,
            )
        except EnrollmentRefused as refusal:
            return WorkerEnrollOutput(status=refusal.reason)
    binding = linked.binding
    return WorkerEnrollOutput(
        status="ok",
        connection_id=binding.connection_id,
        connection_generation=str(binding.connection_generation),
    )


async def enrollment_authority(
    key: approvals.ApprovalKey, auth: AuthInfo, owner: str
) -> EnrollmentAuthority | None:
    """The enrollment under the collection's current approval, or None when the routes
    file, the approval or the worker's enrollment key is missing."""
    # Routes run only under the Postgres authority, fixed for the process.
    routes = current_routes()
    if routes is None:
        return None
    approved = _enrollable(await approvals.current(key), key, routes)
    if approved is None:
        return None
    route = routes.enrollment_route(
        key.worker_id, key.org, key.namespace, key.profile_digest, approved
    )
    if route is None:
        return None

    async def current_generation(conn: Connection | None) -> int | None:
        """The approval generation while the owner may still enroll here. The member
        check reads stores the scope lock does not fence, on pooled connections, so it
        runs outside the transaction, before each one; a transaction reads the erasure
        ledger and locks the approval row on its own connection."""
        if conn is None:
            try:
                if await require_worker_member(auth, key.org, key.namespace) != owner:
                    return None
            except WorkerSetupRefused:
                return None
            if current_routes() is not routes:
                return None
            return _enrollable(await approvals.current(key), key, routes)
        if await namespace_erasing(conn, key.org, key.namespace):
            return None
        try:
            approval = await approvals.current_on(conn, key, lock=True)
        except WorkerRowBusy:
            return None  # an administrator is changing it
        return _enrollable(approval, key, routes)

    return EnrollmentAuthority(key.org, owner, write_origin(auth), route, current_generation)


def _enrollable(
    approval: approvals.WorkerApproval | None, key: approvals.ApprovalKey, routes: WorkerRoutes
) -> int | None:
    """The generation of an active approval of which the routes file still provisions a
    mode, as a live read requires; an account serves any of them."""
    if approval is None or not approval.active:
        return None
    provisioned = any(
        approval.modes & bit
        and routes.permits(key.worker_id, key.org, key.profile_digest, mode, False)
        for mode, bit in approvals.MODE_BITS.items()
    )
    return approval.generation if provisioned else None
