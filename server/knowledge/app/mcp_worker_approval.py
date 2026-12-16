"""Check a source worker setup caller, an administrator, a collection writer or a
collection member, and apply an administrator's approval within the deployment's worker
provision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.auth import authz
from server.auth.answer_tokens import is_answer_token
from server.auth.context import current_auth
from server.auth.session_protection import protected_for
from server.core.diagnostics import private_work
from server.core.errors import (
    AuthInsufficientError,
    SessionProtectionRequiredError,
    ValidationError,
)
from server.knowledge.app import connected_accounts, session_admission
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store.pg_mcp_worker_enrollment import WriteOrigin
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import source_class_for
from server.operations.base import Role
from server.settings import settings

if TYPE_CHECKING:
    from asyncpg import Connection

    from server.auth.jwt import AuthInfo
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes


class WorkerSetupRefused(ValueError):
    def __init__(self) -> None:
        super().__init__("source worker setup unavailable")


class WorkerApprovalStale(WorkerSetupRefused):
    """The approval changed after the administrator read its generation: read it again."""


class WorkerSetupUnavailable(Exception):
    """The deployment provisions no source workers; answered only to an administrator."""


@dataclass(frozen=True, repr=False)
class ApprovalChange:
    key: approvals.ApprovalKey
    expected_generation: int
    modes: int
    team_access: bool


def _can_approve(change: ApprovalChange, routes: WorkerRoutes) -> bool:
    """An approval grants only modes and team access the operator's routes file allows for
    this org, worker and profile; removing one needs no provision. `replace_on` refuses
    any bit outside the known modes. Removing needs an approval to remove, so every other
    refusal `replace_on` can answer is a stale generation."""
    if change.modes == 0:
        return not change.team_access and change.expected_generation > 0
    key = change.key
    return all(
        routes.permits(key.worker_id, key.org, key.profile_digest, mode, change.team_access)
        for mode, bit in approvals.MODE_BITS.items()
        if change.modes & bit
    )


async def require_worker_setup_admin(auth: AuthInfo, org: str, namespace: str) -> str:
    """The sign-in subject of a collection administrator whose token writes there."""
    return await _require_caller(auth, org, namespace, Role.ADMIN)


async def require_worker_member(auth: AuthInfo, org: str, namespace: str) -> str:
    """The sign-in subject of anyone who may read the collection, as a live read's reader
    may, and whose token writes there: an account they link serves only their own live
    reads there."""
    return await _require_caller(auth, org, namespace, Role.VIEWER)


async def require_worker_writer(auth: AuthInfo, org: str, namespace: str) -> str:
    """The sign-in subject of a collection writer, the role `knowledge.source.add` needs
    for a source on the caller's own account, who registers a worker source there."""
    return await _require_caller(auth, org, namespace, Role.WRITER)


async def _require_caller(auth: AuthInfo, org: str, namespace: str, role: Role) -> str:
    """The caller's subject when they hold `role` in the collection, in a protected session
    under their own sign-in; anyone else is refused the same way, whatever the collection
    holds."""
    # Setup writes in the collection (an approval, an account link), the profile list
    # serves the approval and the member's list serves the link, so a token whose write
    # scope leaves it out is refused
    # (`can_write` falls back to the read scope when the token names none).
    if (
        auth.org != org
        or not auth.can_write(org, namespace)
        or auth.impersonated_by
        or is_answer_token(auth)
        or not settings.auth_actually_required()
        or not settings.knowledge_mirrored_sources_enabled
        or not protected_for(auth)
    ):
        raise WorkerSetupRefused()
    try:
        await session_admission.require(auth)
        if not await authz.row_in_scope(org, namespace, role):
            raise WorkerSetupRefused()
        owner_org, subject = await connected_accounts.own_subject(auth)
    except (SessionProtectionRequiredError, AuthInsufficientError):
        raise WorkerSetupRefused() from None
    except ValidationError as error:
        # An expired sign-in or a lost standing; any other refusal is not the caller's.
        if error.to_detail()["code"] != "CONNECTION_UNAVAILABLE":
            raise
        raise WorkerSetupRefused() from None
    if owner_org != org:
        raise WorkerSetupRefused()
    return subject


def write_origin(auth: AuthInfo) -> WriteOrigin:
    """The calling agent, session, actor and source class a worker setup row records."""
    return WriteOrigin(
        auth.agent_principal.removeprefix("agent:") or "-",
        auth.session_id or "-",
        writer_actor(),
        source_class_for(default="asserted"),
    )


async def apply_worker_approval(
    change: ApprovalChange, *, routes: WorkerRoutes | None
) -> approvals.WorkerApproval:
    """Refuses the caller first, so only an administrator learns that the deployment
    provisions no workers (`WorkerSetupUnavailable`, for `routes` None)."""
    with private_work():
        auth = current_auth()
        if auth is None:
            raise WorkerSetupRefused()
        # The admin checks read stores the scope lock does not fence, and some borrow a
        # pooled connection, so they run once before it. The erasure fence, which the
        # lock does fence, runs on the transaction's own connection.
        await require_worker_setup_admin(auth, change.key.org, change.key.namespace)
        if routes is None:
            raise WorkerSetupUnavailable()
        # The routes file is in memory, so an unprovisioned change never takes the lock.
        if not _can_approve(change, routes):
            raise WorkerSetupRefused()
        async with approvals.scope_transaction(change.key) as conn:
            # Namespace erasure deletes a collection's approvals; an owner's or a user's
            # erasure holds none of them, so the approving subject does not narrow this.
            if await namespace_erasing(conn, change.key.org, change.key.namespace):
                raise WorkerSetupRefused()
            # The approving admin is the row's writer; the approval is the collection's.
            origin = write_origin(auth)
            saved = await approvals.replace_on(
                conn,
                change.key,
                expected_generation=change.expected_generation,
                modes=change.modes,
                team_access=change.team_access,
                origin=origin,
            )
            if saved is None:
                raise WorkerApprovalStale()
            return saved


async def namespace_erasing(conn: Connection, org: str, namespace: str) -> bool:
    """Whether an unfinished erasure may reach the collection, read on `conn`, the setup
    write's own transaction."""
    # Imported here: the erasure saga imports the knowledge plane.
    from server.erasure.app import ledger_reads

    return await ledger_reads.namespace_erasure_open_on(conn, org, namespace)
