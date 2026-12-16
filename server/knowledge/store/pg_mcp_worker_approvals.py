"""Store approvals of opaque worker profiles on one collection scope."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.core import pg
from server.knowledge.domain.mcp_worker_setup import MAX_WORKER_PROFILE_PAGE
from server.knowledge.store import pg_worker_row_lock as row_lock
from server.knowledge.store.pg_worker_row_lock import (
    fetchrow_for_share,
    require_authority_transaction,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

    from asyncpg import Connection, Record

    from server.knowledge.domain.mcp_worker_source import WorkerMode
    from server.knowledge.store.pg_mcp_worker_enrollment import WriteOrigin

LIVE = 1
SNAPSHOT = 2
REFRESH = 4
_ALL_MODES = LIVE | SNAPSHOT | REFRESH
MODE_BITS: dict[WorkerMode, int] = {
    "live": LIVE,
    "snapshot": SNAPSHOT,
    "selected_refresh": REFRESH,
}


@dataclass(frozen=True, repr=False)
class ApprovalKey:
    org: str
    namespace: str
    worker_id: UUID
    profile_digest: str

    def arguments(self) -> tuple[str, str, UUID, str]:
        return self.org, self.namespace, self.worker_id, self.profile_digest


@dataclass(frozen=True, repr=False)
class WorkerApproval:
    generation: int
    modes: int
    team_access: bool
    active: bool


_SCOPE = "org = $1 AND namespace = $2 AND worker_id = $3 AND profile_digest = $4"
_FIELDS = "generation, modes, team_access, active"
_CURRENT = f"SELECT {_FIELDS} FROM loom.mcp_worker_approvals WHERE {_SCOPE}"
# Rows after the cursor in key order: every active approval, and any row of the
# provisioned keys on the caller's page, so a revoked one shows its generation.
_PAGE = f"""
SELECT worker_id, profile_digest, {_FIELDS} FROM loom.mcp_worker_approvals
WHERE org = $1 AND namespace = $2
AND ($3::uuid IS NULL OR (worker_id, profile_digest) > ($3::uuid, $4::text))
AND (active OR (worker_id, profile_digest) IN (SELECT * FROM unnest($5::uuid[], $6::text[])))
ORDER BY worker_id, profile_digest
LIMIT $7
"""
# The collection's active approvals after the cursor in key order, each with the caller's
# own account on its profile: the linked account written last, else the account written
# last. No other subject's account row is read, and the row of a link in flight is not
# an account yet.
_MEMBER_PAGE = """
SELECT a.worker_id, a.profile_digest, a.modes, a.team_access,
       account.connection_id, account.generation AS connection_generation,
       account.active AS account_active
FROM loom.mcp_worker_approvals AS a
LEFT JOIN LATERAL (
    SELECT connection_id, generation, active FROM loom.mcp_worker_accounts
    WHERE org = $1 AND namespace = $2 AND subject = $3
      AND worker_id = a.worker_id AND profile_digest = a.profile_digest
      AND link_until IS NULL
    ORDER BY active DESC, updated_at DESC, connection_id
    LIMIT 1
) AS account ON true
WHERE a.org = $1 AND a.namespace = $2 AND a.active
AND ($4::uuid IS NULL OR (a.worker_id, a.profile_digest) > ($4::uuid, $5::text))
ORDER BY a.worker_id, a.profile_digest
LIMIT $6
"""
_CREATE = """
INSERT INTO loom.mcp_worker_approvals
    (org, namespace, worker_id, profile_digest, modes, team_access,
     agent, session_id, actor, source_class, active, generation)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, true,
        nextval('loom.mcp_worker_approval_generations'))
ON CONFLICT (org, namespace, worker_id, profile_digest) DO NOTHING
RETURNING generation, modes, team_access, active
"""
_REPLACE = f"""
UPDATE loom.mcp_worker_approvals
SET modes = $5::smallint, team_access = $6, agent = $7, session_id = $8,
    actor = $9, source_class = $10, active = ($5::smallint > 0),
    generation = nextval('loom.mcp_worker_approval_generations')
WHERE {_SCOPE} AND generation = $11
RETURNING {_FIELDS}
"""


def _approval(row: Record) -> WorkerApproval:
    return WorkerApproval(row["generation"], row["modes"], row["team_access"], row["active"])


def _result(row: Record | None) -> WorkerApproval | None:
    return None if row is None else _approval(row)


async def current(key: ApprovalKey) -> WorkerApproval | None:
    """The committed approval, read outside any transaction."""
    return _result(await pg.fetchrow(_CURRENT, *key.arguments()))


async def current_on(
    conn: Connection, key: ApprovalKey, *, lock: bool = False
) -> WorkerApproval | None:
    """The caller uses a transaction for a read it will rely on during a write."""
    if lock:
        return _result(await fetchrow_for_share(conn, _CURRENT, *key.arguments()))
    return _result(await conn.fetchrow(_CURRENT, *key.arguments()))


async def current_generation(
    org: str, namespace: str, worker_id: UUID, digest: str, mode: WorkerMode, team_reader: bool
) -> int | None:
    approval = await current(ApprovalKey(org, namespace, worker_id, digest))
    required = MODE_BITS.get(mode, 0)
    if (
        approval is None
        or not approval.active
        or not (approval.modes & required)
        or (team_reader and not approval.team_access)
    ):
        return None
    return approval.generation


async def page_after(
    org: str,
    namespace: str,
    *,
    after: tuple[UUID, str] | None,
    provisioned: tuple[tuple[UUID, str], ...],
    limit: int,
) -> dict[tuple[UUID, str], WorkerApproval]:
    """Up to `limit` + 1 approvals after `after` in key order: the active ones, and any of
    the `provisioned` keys."""
    if (
        not 1 <= limit <= MAX_WORKER_PROFILE_PAGE
        or len(provisioned) > MAX_WORKER_PROFILE_PAGE
        or len(set(provisioned)) != len(provisioned)
    ):
        raise ValueError("invalid source worker approval page")
    rows = await pg.fetch(
        _PAGE,
        org,
        namespace,
        after[0] if after else None,
        after[1] if after else None,
        [key[0] for key in provisioned],
        [key[1] for key in provisioned],
        limit + 1,
    )
    return {(row["worker_id"], row["profile_digest"]): _approval(row) for row in rows}


@dataclass(frozen=True, repr=False)
class MemberAccount:
    connection_id: UUID
    generation: int
    active: bool


@dataclass(frozen=True, repr=False)
class MemberApproval:
    modes: int
    team_access: bool
    account: MemberAccount | None


async def member_page(
    org: str,
    namespace: str,
    subject: str,
    *,
    after: tuple[UUID, str] | None,
    limit: int,
) -> dict[tuple[UUID, str], MemberApproval]:
    """Up to `limit` of the collection's active approvals after `after`, in key order,
    each with `subject`'s own account on that profile."""
    if not 1 <= limit <= MAX_WORKER_PROFILE_PAGE:
        raise ValueError("invalid source worker member page")
    rows = await pg.fetch(
        _MEMBER_PAGE,
        org,
        namespace,
        subject,
        after[0] if after else None,
        after[1] if after else None,
        limit,
    )
    return {(row["worker_id"], row["profile_digest"]): _member(row) for row in rows}


def _member(row: Record) -> MemberApproval:
    account = None
    if row["connection_id"] is not None:
        account = MemberAccount(
            row["connection_id"], row["connection_generation"], row["account_active"]
        )
    return MemberApproval(row["modes"], row["team_access"], account)


async def replace_on(
    conn: Connection,
    key: ApprovalKey,
    *,
    expected_generation: int,
    modes: int,
    team_access: bool,
    origin: WriteOrigin,
) -> WorkerApproval | None:
    """Change only the exact approval the authorized admin observed, recording the admin
    as the row's writer (`actor`): an approval is the collection's, not the admin's."""
    require_authority_transaction(conn)
    if (
        type(modes) is not int
        or not 0 <= modes <= _ALL_MODES
        or type(expected_generation) is not int
        or expected_generation < 0
        or (expected_generation == 0 and modes == 0)
        or type(team_access) is not bool
        or (not modes and team_access)
    ):
        return None
    args = (
        *key.arguments(),
        modes,
        team_access,
        origin.agent,
        origin.session_id,
        origin.actor,
        origin.source_class,
    )
    if expected_generation == 0:
        return _result(await conn.fetchrow(_CREATE, *args))
    return _result(await conn.fetchrow(_REPLACE, *args, expected_generation))


@asynccontextmanager
async def scope_transaction(
    key: ApprovalKey, *, sources: bool = False
) -> AsyncIterator[Connection]:
    """The approval's namespace scope (`pg_worker_row_lock.scope_transaction`)."""
    async with row_lock.scope_transaction(key.org, key.namespace, sources=sources) as conn:
        yield conn
