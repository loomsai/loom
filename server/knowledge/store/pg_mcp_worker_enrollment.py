"""Opaque account enrollment under the caller's Postgres authority transaction."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import asyncpg

from server.core import governance_journal, pg
from server.knowledge.store import pg_worker_row_lock as row_lock
from server.knowledge.store.pg_worker_row_lock import (
    fetchrow_for_share,
    require_authority_transaction,
)
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from uuid import UUID

    from asyncpg import Connection, Record


@dataclass(frozen=True, repr=False)
class AccountKey:
    org: str
    namespace: str
    requester: str
    worker_id: UUID
    profile_digest: str
    connection_id: UUID


@dataclass(frozen=True, repr=False)
class Challenge:
    account: AccountKey
    generation: int
    nonce: UUID
    issued_at: int
    expires_at: int


@dataclass(frozen=True, repr=False)
class WriteOrigin:
    agent: str
    session_id: str
    actor: str
    source_class: str


@dataclass(frozen=True, repr=False)
class AccountState:
    generation: int
    active: bool
    resource_space: str | None


class OwnerBound(RuntimeError):
    """More owners hold a worker row than the registry scan bound reads."""


_ACCOUNT_SCOPE = (
    "org = $1 AND namespace = $2 AND subject = $3 AND worker_id = $4 "
    "AND profile_digest = $5 AND connection_id = $6"
)

# A consumed or expired challenge can never be consumed again: the connection's next
# issue removes it, so the table holds at most a connection's live challenge.
_PRUNE_STALE = """
DELETE FROM loom.mcp_worker_enrollment_challenges
WHERE org = $1 AND connection_id = $2
  AND (consumed OR expires_at <= extract(epoch FROM statement_timestamp()))
"""

# A challenge whose enrollment failed after it was issued: spent, so it can never be
# consumed and no longer blocks the connection's next issue.
_SPEND = """
UPDATE loom.mcp_worker_enrollment_challenges SET consumed = true
WHERE org = $1 AND connection_id = $2 AND nonce = $3 AND NOT consumed
RETURNING true
"""

_ISSUE = """
INSERT INTO loom.mcp_worker_enrollment_challenges
    (org, namespace, subject, worker_id, profile_digest, connection_id,
     generation, nonce, issued_at, expires_at, agent, session_id, actor, source_class)
SELECT $1::text, $2::text, $3::text, $4::uuid, $5::text, $6::uuid, $7::bigint, $8::uuid,
       $9::bigint, $10::bigint, $11::text, $12::text, $13::text, $14::text
WHERE $9::bigint <= extract(epoch FROM statement_timestamp())
  AND $10::bigint > extract(epoch FROM statement_timestamp())
  AND NOT EXISTS (
      SELECT 1 FROM loom.mcp_worker_enrollment_challenges
      WHERE org = $1 AND connection_id = $6 AND NOT consumed
        AND expires_at > extract(epoch FROM statement_timestamp())
  )
ON CONFLICT (org, nonce) DO NOTHING
RETURNING true
"""

# The account's own unconsumed, unexpired challenge, in its collection and under its owner.
_LIVE_CHALLENGE = f"""
SELECT EXISTS (
    SELECT FROM loom.mcp_worker_enrollment_challenges
    WHERE {_ACCOUNT_SCOPE} AND NOT consumed
      AND expires_at > extract(epoch FROM statement_timestamp())
)
"""

_LOCK = """
SELECT pg_advisory_xact_lock(hashtextextended(
    jsonb_build_array('mcp_worker_account'::text, $1::text, $2::uuid)::text, 0))
"""

# The row of a person's link in flight (`open_link`) is activated only by the consume
# of its own generation while its deadline is ahead; any other row needs the same
# resource space and a strictly newer generation.
_CONSUME = f"""
WITH claimed AS (
    UPDATE loom.mcp_worker_enrollment_challenges
    SET consumed = true
    WHERE {_ACCOUNT_SCOPE} AND generation = $7 AND nonce = $8
      AND issued_at = $9 AND expires_at = $10 AND NOT consumed
      AND issued_at <= extract(epoch FROM statement_timestamp())
      AND expires_at > extract(epoch FROM statement_timestamp())
    RETURNING org, namespace, subject, worker_id, profile_digest, connection_id,
              generation, agent, session_id, actor, source_class
), written AS (
    INSERT INTO loom.mcp_worker_accounts AS account
        (org, namespace, subject, worker_id, profile_digest, connection_id,
         generation, agent, session_id, actor, source_class, resource_space, active)
    SELECT org, namespace, subject, worker_id, profile_digest, connection_id,
           generation, agent, session_id, actor, source_class, $11::text, true
    FROM claimed
    ON CONFLICT (org, connection_id) DO UPDATE SET
        generation = EXCLUDED.generation, active = true, updated_at = clock_timestamp(),
        agent = EXCLUDED.agent, session_id = EXCLUDED.session_id,
        actor = EXCLUDED.actor, source_class = EXCLUDED.source_class,
        resource_space = EXCLUDED.resource_space, link_until = NULL
    WHERE account.namespace = EXCLUDED.namespace AND account.subject = EXCLUDED.subject
      AND account.worker_id = EXCLUDED.worker_id
      AND account.profile_digest = EXCLUDED.profile_digest
      AND ((account.link_until IS NULL
            AND account.resource_space IS NOT DISTINCT FROM EXCLUDED.resource_space
            AND account.generation < EXCLUDED.generation)
        OR (account.link_until IS NOT NULL AND NOT account.active
            AND account.generation = EXCLUDED.generation
            AND account.link_until > extract(epoch FROM statement_timestamp())))
    RETURNING true
)
SELECT EXISTS (SELECT FROM written) OR EXISTS (
    SELECT FROM loom.mcp_worker_accounts
    WHERE {_ACCOUNT_SCOPE} AND generation = $7 AND active
      AND resource_space IS NOT DISTINCT FROM $11 AND EXISTS (SELECT FROM claimed)
)
"""

# A collection's account rows only: they are written in that collection and erased with
# it or with their owner (`erase_subject`).
_CURRENT_READER = """
SELECT profile_digest, generation, active, resource_space FROM loom.mcp_worker_accounts
WHERE org = $1 AND namespace = $2 AND subject = $3 AND worker_id = $4 AND connection_id = $5
"""

# One owner's accounts on one profile of a collection, active ones first and then the
# latest written; the index on (subject, org, namespace) serves it. The row of a link
# in flight is not an account yet.
_ACCOUNTS_OF = """
SELECT connection_id, generation, active FROM loom.mcp_worker_accounts
WHERE subject = $1 AND org = $2 AND namespace = $3 AND worker_id = $4 AND profile_digest = $5
  AND link_until IS NULL
ORDER BY active DESC, updated_at DESC, connection_id LIMIT $6
"""

# The row of a person's link, written before the worker is sent the code: generation 1,
# inactive, with the deadline of the link on the Postgres clock. A second attempt of the
# same link finds its own row and keeps its deadline.
_OPEN_LINK = f"""
WITH written AS (
    INSERT INTO loom.mcp_worker_accounts
        (org, namespace, subject, worker_id, profile_digest, connection_id,
         generation, agent, session_id, actor, source_class, active, link_until)
    VALUES ($1::text, $2::text, $3::text, $4::uuid, $5::text, $6::uuid,
            1, $7::text, $8::text, $9::text, $10::text, false,
            extract(epoch FROM statement_timestamp())::bigint + $11::bigint)
    ON CONFLICT (org, connection_id) DO NOTHING
    RETURNING true
)
SELECT EXISTS (SELECT FROM written) OR EXISTS (
    SELECT FROM loom.mcp_worker_accounts
    WHERE {_ACCOUNT_SCOPE} AND generation = 1 AND NOT active
      AND link_until > extract(epoch FROM statement_timestamp())
)
"""

# Only the row of a link nothing activated: an account, linked or disconnected, stays.
_DROP_LINK = f"""
DELETE FROM loom.mcp_worker_accounts
WHERE {_ACCOUNT_SCOPE} AND link_until IS NOT NULL AND NOT active
RETURNING true
"""

# The links of every org whose deadline has passed, oldest first; the partial index on
# (link_until) serves it.
_EXPIRED_LINKS = """
SELECT org, namespace, subject, worker_id, profile_digest, connection_id,
       agent, session_id, actor, source_class
FROM loom.mcp_worker_accounts
WHERE link_until IS NOT NULL AND link_until <= extract(epoch FROM statement_timestamp())
ORDER BY link_until, org, connection_id LIMIT $1
"""

_REVOKE = f"""
UPDATE loom.mcp_worker_accounts
SET active = false, updated_at = clock_timestamp(),
    agent = $8, session_id = $9, actor = $10, source_class = $11
WHERE {_ACCOUNT_SCOPE} AND generation = $7 AND active
RETURNING true
"""

# The accounts an owner erasure may delete, a page in connection order: exactly the rows
# the cutoff rule lets `erase_subject` delete. The index on (subject, org, namespace)
# serves it.
_ACCOUNTS_OF_OWNER = """
SELECT namespace, subject, worker_id, profile_digest, connection_id, generation
FROM loom.mcp_worker_accounts
WHERE subject = $1 AND org = $2
  AND ($3::bigint IS NULL OR extract(epoch FROM updated_at) < $3)
  AND ($4::uuid IS NULL OR connection_id > $4)
ORDER BY connection_id LIMIT $5
"""

# The accounts of the named collections, a page in connection order; the index on
# (org, namespace) serves it.
_ACCOUNTS_IN = """
SELECT namespace, subject, worker_id, profile_digest, connection_id, generation
FROM loom.mcp_worker_accounts
WHERE org = $1 AND namespace = ANY($2::text[])
  AND ($3::uuid IS NULL OR connection_id > $3)
ORDER BY connection_id LIMIT $4
"""

# Every account of the org, a page in connection order; the primary key serves it.
_ACCOUNTS_OF_ORG = """
SELECT namespace, subject, worker_id, profile_digest, connection_id, generation
FROM loom.mcp_worker_accounts
WHERE org = $1 AND ($2::uuid IS NULL OR connection_id > $2)
ORDER BY connection_id LIMIT $3
"""

_ACCOUNT_NAMESPACES = """
SELECT DISTINCT namespace FROM loom.mcp_worker_accounts
WHERE org = $1 AND connection_id = ANY($2::uuid[]) ORDER BY namespace
"""

# The connections of the list that name no row in the org, each as `uuid::text`, its one
# canonical text. An account's row, active or revoked, answers as held, and so does the
# row of a link in flight. The primary key serves each probe.
_ABSENT_ACCOUNTS = """
SELECT c::text AS connection_id FROM unnest($2::uuid[]) AS c
WHERE NOT EXISTS (
    SELECT FROM loom.mcp_worker_accounts WHERE org = $1 AND connection_id = c
)
ORDER BY c
"""

_DELETE_ACCOUNTS = """
WITH gone AS (
    DELETE FROM loom.mcp_worker_accounts
    WHERE org = $1 AND connection_id = ANY($2::uuid[])
      AND ($3::bigint IS NULL OR extract(epoch FROM updated_at) < $3)
    RETURNING 1
)
SELECT count(*) FROM gone
"""

# not a setting: one page of an erasure's worker pass
ACCOUNT_PAGE = 200


# The tables keyed by a canonical sign-in subject, each with a row's unix-seconds time
# for the cutoff rule: an owner's enrollment challenges (issue time) and accounts, and a
# team reader's source links (last write). Approvals name no subject.
_WRITTEN_AT = {
    "loom.mcp_worker_enrollment_challenges": "issued_at",
    "loom.mcp_worker_accounts": "extract(epoch FROM updated_at)",
    "loom.mcp_worker_source_readers": "extract(epoch FROM updated_at)",
}
SUBJECT_TABLES = tuple(_WRITTEN_AT)
_OWNERS = " UNION ".join(
    f"SELECT org, subject FROM {table} WHERE subject = ANY($1::text[]) "
    "AND ($2::text IS NULL OR org = $2)"
    for table in SUBJECT_TABLES
)
_IDENTITIES = " UNION ".join(
    f"SELECT org, subject FROM {table} WHERE ($1::text IS NULL OR org = $1)"
    for table in SUBJECT_TABLES
)
_SUBJECT_NAMESPACES = " UNION ".join(
    f"SELECT namespace FROM {table} WHERE org = $1 AND subject = $2" for table in SUBJECT_TABLES
)


def _account_args(account: AccountKey) -> tuple[str, str, str, UUID, str, UUID]:
    return (
        account.org,
        account.namespace,
        account.requester,
        account.worker_id,
        account.profile_digest,
        account.connection_id,
    )


def _challenge_args(
    challenge: Challenge,
) -> tuple[str, str, str, UUID, str, UUID, int, UUID, int, int]:
    return (
        *_account_args(challenge.account),
        challenge.generation,
        challenge.nonce,
        challenge.issued_at,
        challenge.expires_at,
    )


def _origin_args(origin: WriteOrigin) -> tuple[str, str, str, str]:
    return origin.agent, origin.session_id, origin.actor, origin.source_class


@asynccontextmanager
async def owner_transaction(account: AccountKey) -> AsyncIterator[Connection]:
    """The account's namespace scope, taken before the account enrollment lock."""
    async with row_lock.scope_transaction(account.org, account.namespace) as conn:
        yield conn


async def lock_account(conn: Connection, account: AccountKey) -> None:
    """Lock one account ID, including before its first write; use Read Committed."""
    require_authority_transaction(conn)
    await conn.execute(_LOCK, account.org, account.connection_id)


async def issue_challenge(conn: Connection, challenge: Challenge, origin: WriteOrigin) -> bool:
    """Insert a fresh server-generated nonce under current owner and approval fences."""
    # Refused outside a transaction before its arguments, like the other writers.
    require_authority_transaction(conn)
    if not 0 < challenge.expires_at - challenge.issued_at <= 120 or challenge.issued_at < 0:
        return False
    await lock_account(conn, challenge.account)
    with governance_journal.not_journalled("store.settled"):
        await conn.execute(_PRUNE_STALE, challenge.account.org, challenge.account.connection_id)
    return (await conn.fetchval(_ISSUE, *_challenge_args(challenge), *_origin_args(origin))) is True


async def challenge_live(conn: Connection, account: AccountKey) -> bool:
    """Whether the account itself, not merely its connection ID, holds a live challenge;
    run after `issue_challenge` refused, which holds the account lock."""
    require_authority_transaction(conn)
    return (await conn.fetchval(_LIVE_CHALLENGE, *_account_args(account))) is True


async def consume_challenge(
    conn: Connection, challenge: Challenge, *, resource_space: str | None
) -> bool:
    """Consume an authenticated binding and install its verified metadata atomically.

    The caller holds current owner, source and approval fences. A matched challenge
    is spent even on an account conflict if the caller commits the refusal.
    """
    await lock_account(conn, challenge.account)
    return (await conn.fetchval(_CONSUME, *_challenge_args(challenge), resource_space)) is True


async def spend_challenge(conn: Connection, challenge: Challenge) -> bool:
    """Spend an issued challenge whose enrollment failed, so its owner can retry at once
    rather than wait for it to expire; false when it was already spent."""
    await lock_account(conn, challenge.account)
    args = (challenge.account.org, challenge.account.connection_id, challenge.nonce)
    return (await conn.fetchval(_SPEND, *args)) is True


async def current_reader_account(
    org: str, namespace: str, owner: str, worker_id: UUID, connection_id: UUID
) -> tuple[str, AccountState] | None:
    return _reader_account(
        await pg.fetchrow(_CURRENT_READER, org, namespace, owner, worker_id, connection_id)
    )


async def reader_account_on(
    conn: Connection,
    org: str,
    namespace: str,
    owner: str,
    worker_id: UUID,
    connection_id: UUID,
    *,
    lock: bool = False,
) -> tuple[str, AccountState] | None:
    args = (org, namespace, owner, worker_id, connection_id)
    if lock:
        return _reader_account(await fetchrow_for_share(conn, _CURRENT_READER, *args))
    return _reader_account(await conn.fetchrow(_CURRENT_READER, *args))


def _reader_account(row: Record | None) -> tuple[str, AccountState] | None:
    if row is None:
        return None
    return row["profile_digest"], AccountState(
        row["generation"], row["active"], row["resource_space"]
    )


async def accounts_of(
    conn: Connection,
    org: str,
    namespace: str,
    subject: str,
    worker_id: UUID,
    profile_digest: str,
    *,
    limit: int,
) -> list[tuple[UUID, int, bool]]:
    """The connection, generation and standing of up to `limit` accounts `subject` holds
    on one profile of a collection, active ones first."""
    rows = await conn.fetch(_ACCOUNTS_OF, subject, org, namespace, worker_id, profile_digest, limit)
    return [(row["connection_id"], row["generation"], row["active"]) for row in rows]


async def open_link(
    conn: Connection, account: AccountKey, origin: WriteOrigin, *, seconds: int
) -> bool:
    """Write the row of `account`'s link in flight, to be activated within `seconds`, or
    find the one this link wrote. False when the connection holds any other row: an
    account, linked or disconnected, or a link whose deadline has passed."""
    await lock_account(conn, account)
    args = (*_account_args(account), *_origin_args(origin), seconds)
    return (await conn.fetchval(_OPEN_LINK, *args)) is True


async def drop_link(conn: Connection, account: AccountKey) -> bool:
    """Delete the row of `account`'s link that nothing activated; false when the
    connection holds no such row."""
    await lock_account(conn, account)
    with governance_journal.not_journalled("store.settled"):
        return (await conn.fetchval(_DROP_LINK, *_account_args(account))) is True


async def expired_links(*, limit: int) -> list[tuple[AccountKey, WriteOrigin]]:
    """Up to `limit` links, of every org, whose deadline has passed, oldest first, each
    with the provenance its row was written with."""
    return [
        (
            _account_key(row["org"], row),
            WriteOrigin(row["agent"], row["session_id"], row["actor"], row["source_class"]),
        )
        for row in await pg.fetch(_EXPIRED_LINKS, limit)
    ]


async def revoke_account(
    conn: Connection, account: AccountKey, *, generation: int, origin: WriteOrigin
) -> bool:
    """Revoke the exact enrolled generation, retaining its fence against re-enrollment."""
    await lock_account(conn, account)
    return (
        await conn.fetchval(_REVOKE, *_account_args(account), generation, *_origin_args(origin))
    ) is True


def _account_key(org: str, row: Record) -> AccountKey:
    return AccountKey(
        org,
        row["namespace"],
        row["subject"],
        row["worker_id"],
        row["profile_digest"],
        row["connection_id"],
    )


def _erasable(org: str, rows: list[Record]) -> list[tuple[AccountKey, int]]:
    return [(_account_key(org, row), row["generation"]) for row in rows]


async def accounts_of_owner(
    org: str, subject: str, *, before: int | None, after: UUID | None, limit: int = ACCOUNT_PAGE
) -> list[tuple[AccountKey, int]]:
    """A page of the accounts `subject` holds in any collection of the org, each with its
    generation, past the connection `after`; with `before` (unix seconds), only the
    rows last written earlier, as `erase_subject` deletes them."""
    if pg.unstorable((org, subject)):
        return []
    return _erasable(org, await pg.fetch(_ACCOUNTS_OF_OWNER, subject, org, before, after, limit))


async def accounts_in(
    org: str, namespaces: Sequence[str], *, after: UUID | None, limit: int = ACCOUNT_PAGE
) -> list[tuple[AccountKey, int]]:
    """A page of the accounts of the named collections, each with its generation, past
    the connection `after`."""
    names = [namespace for namespace in namespaces if not pg.unstorable(namespace)]
    if pg.unstorable(org) or not names:
        return []
    return _erasable(org, await pg.fetch(_ACCOUNTS_IN, org, names, after, limit))


async def accounts_of_org(
    org: str, *, after: UUID | None, limit: int = ACCOUNT_PAGE
) -> list[tuple[AccountKey, int]]:
    """A page of every account of the org, each with its generation, past the connection
    `after`: an org's deletion."""
    if pg.unstorable(org):
        return []
    return _erasable(org, await pg.fetch(_ACCOUNTS_OF_ORG, org, after, limit))


async def delete_accounts(
    org: str, connection_ids: Sequence[UUID], *, before: int | None = None
) -> int:
    """Delete the accounts of these connections in the org, and with `before` (unix
    seconds) only those last written earlier; the number deleted. Each namespace
    holding one is locked first, in sorted order, as `erase_subject` locks it."""
    if pg.unstorable(org) or not connection_ids:
        return 0
    connections = list(connection_ids)
    async with pg.transaction() as conn:
        for row in await conn.fetch(_ACCOUNT_NAMESPACES, org, connections):
            await conn.execute(
                f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", org, row["namespace"]
            )
        return int(await conn.fetchval(_DELETE_ACCOUNTS, org, connections, before))


async def absent_accounts(org: str, connection_ids: Sequence[UUID]) -> list[str]:
    """The connections among `connection_ids` for which the org holds no account row,
    active or revoked, each as its canonical text. An account row stays until an erasure
    deletes it, so an absent one ended its registrations for good. The row of a link in
    flight answers as held; the undo of a link that did not complete removes one too,
    and no registration names a row that was never active. An org Postgres cannot store
    answers none: nothing of it reads as absent."""
    if pg.unstorable(org) or not connection_ids:
        return []
    rows = await pg.fetch(_ABSENT_ACCOUNTS, org, list(connection_ids))
    return [str(row["connection_id"]) for row in rows]


async def owners(subjects: list[str], *, org: str | None = None) -> list[tuple[str, str]]:
    """The (org, subject) pairs holding a row of `SUBJECT_TABLES` under any of
    `subjects`, in `org` alone when given."""
    names = [subject for subject in subjects if not pg.unstorable(subject)]
    if not names or (org is not None and pg.unstorable(org)):
        return []
    rows = await pg.fetch(_OWNERS + " ORDER BY org, subject", names, org)
    return [(row["org"], row["subject"]) for row in rows]


async def owner_identities(*, org: str | None = None) -> list[tuple[str, str]]:
    """Every (org, subject) holding a row of `SUBJECT_TABLES`, in `org` alone when given,
    for owner deletion to match verified aliases; past the registry scan bound it
    refuses rather than miss an owner."""
    if org is not None and pg.unstorable(org):
        return []
    maximum = settings.knowledge_connected_registry_scan_limit
    rows = await pg.fetch(_IDENTITIES + " ORDER BY org, subject LIMIT $2", org, maximum + 1)
    if len(rows) > maximum:
        raise OwnerBound("source_worker_owner_bound")
    return [(row["org"], row["subject"]) for row in rows]


async def erase_subject(org: str, subject: str, *, before: int | None = None) -> int:
    """Delete every row of `SUBJECT_TABLES` one canonical sign-in owner holds, in every
    namespace of the org; with `before` (unix seconds), only rows last written earlier.
    Each namespace holding one is locked first, in sorted order, as namespace erasure
    locks it; a live frame holds that lock shared until it is handed off. A namespace
    that gains a row once the locks are held starts the transaction again holding it
    too, so the locks are always taken in one order."""
    if pg.unstorable((org, subject)):
        return 0
    known: set[str] = set()
    deadlocks = 0
    while True:
        try:
            async with pg.transaction() as conn:
                known |= await _namespaces(conn, org, subject)
                for namespace in sorted(known):
                    await conn.execute(
                        f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", org, namespace
                    )
                if await _namespaces(conn, org, subject) <= known:
                    return await _delete_subject(conn, org, subject, before)
        except pg.PostgresUnavailableError as e:
            # A user erasure whose scope grows can lock against this order; Postgres
            # aborts one side, which pg.transaction answers as a 503. Run again, as
            # steps_pg._erase_knowledge does; the third deadlock raises.
            deadlocks += 1
            if not isinstance(e.__cause__, asyncpg.exceptions.DeadlockDetectedError) or (
                deadlocks > 2
            ):
                raise


async def _delete_subject(conn: Connection, org: str, subject: str, before: int | None) -> int:
    removed = 0
    for table, written_at in _WRITTEN_AT.items():
        count = await conn.fetchval(
            f"WITH gone AS (DELETE FROM {table} WHERE org = $1 AND subject = $2"
            f" AND ($3::bigint IS NULL OR {written_at} < $3) RETURNING 1)"
            " SELECT count(*) FROM gone",
            org,
            subject,
            before,
        )
        removed += int(count)
    return removed


async def _namespaces(conn: Connection, org: str, subject: str) -> set[str]:
    return {row["namespace"] for row in await conn.fetch(_SUBJECT_NAMESPACES, org, subject)}
