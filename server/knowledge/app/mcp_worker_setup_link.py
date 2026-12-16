"""Link a collection member's own worker account to a team worker source, and unlink it.

A team source (`current_team_access`) is a live registration the owner shared with the
collection. A member other than the owner reads it only through their own account,
enrolled in the collection on the source's worker and profile, attesting the owner's
account's resource realm, and linked here at the source's selection. The link is checked
again on every read and every frame (`CurrentRead`, `fence_live_delivery`); this op only
refuses a link those checks would refuse.

The caller is checked first and again after the reads the authority transaction does
not fence, as the enrollment checks it. In one authority transaction, which holds the
namespace's knowledge lock shared so an owner or reader erasure waits for it or finds
the link, the approval and both accounts are read locked and the link is written. A
reader unlinks themselves; a collection administrator unlinks any reader, which ends that
reader's team reads without touching the approval every registration on the profile
depends on."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal
from uuid import UUID

from server.auth import aliases
from server.auth.context import current_auth
from server.core.ch import sequential_reads
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerLinkInput,
    WorkerLinkOutput,
    WorkerUnlinkInput,
    WorkerUnlinkOutput,
)
from server.knowledge.app import connected_accounts
from server.knowledge.app.mcp_worker_approval import (
    WorkerSetupRefused,
    namespace_erasing,
    require_worker_member,
    require_worker_setup_admin,
    write_origin,
)
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.domain.mcp_worker_source import WorkerSourceRefused, decode_worker_source
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store import pg_mcp_worker_enrollment as accounts
from server.knowledge.store import pg_mcp_worker_readers as readers
from server.knowledge.store import pg_worker_row_lock as row_lock
from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy
from server.knowledge.store.sources import get_source
from server.settings import settings

if TYPE_CHECKING:
    from asyncpg import Connection

    from server.auth.jwt import AuthInfo
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes
    from server.knowledge.domain.mcp_worker_source import WorkerSourceConfig
    from server.knowledge.domain.sources import KnowledgeSource


type _Status = Literal["denied", "overloaded", "unavailable"]


class _Refused(Exception):
    """A link or unlink step's answer other than `ok`."""

    def __init__(self, status: _Status) -> None:
        super().__init__(status)
        self.status: _Status = status


async def handle_worker_link(input: WorkerLinkInput) -> WorkerLinkOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerLinkOutput(status="denied")
        try:
            reader = await require_worker_member(auth, input.org, input.namespace)
        except WorkerSetupRefused:
            return WorkerLinkOutput(status="denied")
        # Routes run only under the Postgres authority, fixed for the process.
        routes = current_routes()
        if routes is None or not settings.knowledge_source_worker_team_reads_enabled:
            return WorkerLinkOutput(status="unavailable")
        try:
            src, config = await _team_source(input, routes, reader)
            # Pooled reads the knowledge lock does not fence run before its transaction.
            if not await connected_accounts.worker_owner_standing(src):
                raise _Refused("denied")
            await _require_same_caller(auth, input.org, input.namespace, reader, routes)
            async with row_lock.scope_transaction(input.org, input.namespace) as conn:
                generation = await _link_on(conn, input, src, config, reader, auth)
        except _Refused as refusal:
            return WorkerLinkOutput(status=refusal.status)
        except WorkerRowBusy:
            return WorkerLinkOutput(status="overloaded")
    return WorkerLinkOutput(status="ok", link_generation=str(generation))


async def _team_source(
    input: WorkerLinkInput, routes: WorkerRoutes, reader: str
) -> tuple[KnowledgeSource, WorkerSourceConfig]:
    """The active live team registration of that name, which `reader` does not own and
    whose profile the routes file still provisions for team reads."""
    src, config = await _worker_source(input.org, input.namespace, input.name)
    if (
        config.paused
        or config.mode != "live"
        or config.reader_policy != "current_team_access"
        or src.owner_subject == reader
        or not routes.permits(config.worker_id, input.org, config.profile_digest, "live", True)
    ):
        raise _Refused("denied")
    return src, config


async def _worker_source(
    org: str, namespace: str, name: str
) -> tuple[KnowledgeSource, WorkerSourceConfig]:
    # The read must see every replica's commits.
    with sequential_reads():
        src = await get_source(org, namespace, name)
    if src is None:
        raise _Refused("denied")
    try:
        config, _ = decode_worker_source(src)
    except WorkerSourceRefused:
        raise _Refused("denied") from None
    return src, config


async def _require_same_caller(
    auth: AuthInfo, org: str, namespace: str, subject: str, routes: WorkerRoutes
) -> None:
    """The member check again, after the reads it may have outlasted."""
    try:
        if await require_worker_member(auth, org, namespace) != subject:
            raise _Refused("denied")
    except WorkerSetupRefused:
        raise _Refused("denied") from None
    if current_routes() is not routes:
        raise _Refused("unavailable")


async def _link_on(
    conn: Connection,
    input: WorkerLinkInput,
    src: KnowledgeSource,
    config: WorkerSourceConfig,
    reader: str,
    auth: AuthInfo,
) -> int:
    """Check the approval and both accounts locked, then write the link at the source's
    selection; an unchanged active link is answered as it stands."""
    if await namespace_erasing(conn, input.org, input.namespace):
        raise _Refused("denied")
    key = approvals.ApprovalKey(input.org, input.namespace, config.worker_id, config.profile_digest)
    approval = await approvals.current_on(conn, key, lock=True)
    if (
        approval is None
        or not approval.active
        or not approval.modes & approvals.LIVE
        or not approval.team_access
        or approval.generation != config.approval_generation
    ):
        raise _Refused("denied")
    owner_generation, realm = await _account(
        conn, input, config, src.owner_subject, config.owner_connection_id
    )
    if owner_generation != config.owner_connection_generation or not realm:
        raise _Refused("denied")
    # The same resource ID names the same upstream object only within one realm.
    generation, reader_realm = await _account(conn, input, config, reader, input.connection_id)
    if reader_realm != realm:
        raise _Refused("denied")
    link_key = readers.LinkKey(input.org, input.namespace, UUID(src.source_id), reader)
    current = await readers.current_on(conn, link_key)
    wanted = (config.selection_generation, input.connection_id, generation, True)
    if current is not None and wanted == (
        current.selection_generation,
        current.connection_id,
        current.connection_generation,
        current.active,
    ):
        return current.link_generation
    written = await readers.set_on(
        conn,
        link_key,
        selection_generation=config.selection_generation,
        connection_id=input.connection_id,
        connection_generation=generation,
        expected_link_generation=current.link_generation if current is not None else 0,
        origin=write_origin(auth),
    )
    if written is None:
        raise _Refused("overloaded")  # another link of this reader landed first
    return written


async def _account(
    conn: Connection,
    input: WorkerLinkInput,
    config: WorkerSourceConfig,
    subject: str,
    connection_id: UUID,
) -> tuple[int, str | None]:
    """The generation and resource realm of `subject`'s active account on the source's
    worker and profile in this collection, read locked."""
    row = await accounts.reader_account_on(
        conn, input.org, input.namespace, subject, config.worker_id, connection_id, lock=True
    )
    if row is None or row[0] != config.profile_digest or not row[1].active:
        raise _Refused("denied")
    return row[1].generation, row[1].resource_space


async def handle_worker_unlink(input: WorkerUnlinkInput) -> WorkerUnlinkOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerUnlinkOutput(status="denied")
        try:
            spellings = await _unlinker(auth, input)
            if current_routes() is None:
                return WorkerUnlinkOutput(status="unavailable")
            src, _ = await _worker_source(input.org, input.namespace, input.name)
            # The caller check again, after the source read it may have outlasted.
            if await _unlinker(auth, input) != spellings:
                return WorkerUnlinkOutput(status="denied")
            async with row_lock.scope_transaction(input.org, input.namespace) as conn:
                await _unlink_on(conn, input, src, spellings, auth)
        except WorkerSetupRefused:
            return WorkerUnlinkOutput(status="denied")
        except _Refused as refusal:
            return WorkerUnlinkOutput(status=refusal.status)
    return WorkerUnlinkOutput(status="ok")


async def _unlinker(auth: AuthInfo, input: WorkerUnlinkInput) -> list[str]:
    """The spellings whose links the caller ends: for a collection administrator, every
    verified spelling of the named reader; for a member naming themselves, only their own
    sign-in subject, since one verified email may tie two accounts."""
    subject = await require_worker_member(auth, input.org, input.namespace)
    if input.reader is None:
        return [subject]
    spellings = await aliases.verified_spellings(input.org, input.reader)
    try:
        await require_worker_setup_admin(auth, input.org, input.namespace)
    except WorkerSetupRefused:
        if readers.ascii_lower(subject) in {readers.ascii_lower(s) for s in spellings}:
            return [subject]
        raise
    return sorted(spellings)


async def _unlink_on(
    conn: Connection,
    input: WorkerUnlinkInput,
    src: KnowledgeSource,
    spellings: list[str],
    auth: AuthInfo,
) -> None:
    """Revoke the reader's active link under each of their spellings."""
    if await namespace_erasing(conn, input.org, input.namespace):
        raise _Refused("denied")
    source_id = UUID(src.source_id)
    found = await readers.active_spelled_on(conn, input.org, input.namespace, source_id, spellings)
    for subject, link in found.items():
        key = readers.LinkKey(input.org, input.namespace, source_id, subject)
        if not await readers.revoke_on(
            conn, key, expected_link_generation=link.link_generation, origin=write_origin(auth)
        ):
            raise _Refused("overloaded")  # the link changed after it was read
