"""Keep each team reader's explicit enrollment tied to one source selection."""

from __future__ import annotations

import string
from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.core import pg
from server.knowledge.store.pg_mcp_worker_enrollment import WriteOrigin
from server.knowledge.store.pg_worker_row_lock import (
    fetchrow_for_share,
    require_authority_transaction,
)

if TYPE_CHECKING:
    from uuid import UUID

    from asyncpg import Connection, Record


@dataclass(frozen=True, repr=False)
class LinkKey:
    org: str
    namespace: str
    source_id: UUID
    requester: str

    def parameters(self) -> tuple[str, str, UUID, str]:
        return self.org, self.namespace, self.source_id, self.requester


@dataclass(frozen=True, repr=False)
class Link:
    selection_generation: int
    connection_id: UUID
    connection_generation: int
    link_generation: int
    active: bool


_SCOPE = "org = $1 AND namespace = $2 AND source_id = $3 AND subject = $4"
_GET = f"""
SELECT selection_generation, connection_id, connection_generation, link_generation, active
FROM loom.mcp_worker_source_readers WHERE {_SCOPE}
"""
# A source's active links under any of one person's spellings. The match folds ASCII
# letters only, as the directory's lower() does: under the "C" collation Postgres folds
# no other letter, so it never depends on the database's locale.
_ACTIVE_SPELLED = """
SELECT subject, selection_generation, connection_id, connection_generation, link_generation,
       active
FROM loom.mcp_worker_source_readers
WHERE org = $1 AND namespace = $2 AND source_id = $3 AND active
  AND lower(subject COLLATE "C") = ANY($4::text[])
ORDER BY subject
"""
_INSERT = """
INSERT INTO loom.mcp_worker_source_readers
    (org, namespace, source_id, subject, selection_generation, connection_id,
     connection_generation, agent, session_id, actor, source_class, active, link_generation)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, true,
        nextval('loom.mcp_worker_source_reader_generations'))
ON CONFLICT (org, namespace, source_id, subject) DO NOTHING
RETURNING link_generation
"""
_REPLACE = f"""
UPDATE loom.mcp_worker_source_readers
SET selection_generation = $5, connection_id = $6, connection_generation = $7,
    agent = $8, session_id = $9, actor = $10, source_class = $11, active = true,
    link_generation = nextval('loom.mcp_worker_source_reader_generations'),
    updated_at = clock_timestamp()
WHERE {_SCOPE} AND link_generation = $12 AND selection_generation <= $5
RETURNING link_generation
"""
_DISCONNECT = f"""
UPDATE loom.mcp_worker_source_readers
SET active = false, link_generation = nextval('loom.mcp_worker_source_reader_generations'),
    agent = $6, session_id = $7, actor = $8, source_class = $9, updated_at = clock_timestamp()
WHERE {_SCOPE} AND link_generation = $5 AND active
RETURNING link_generation
"""


async def current(key: LinkKey) -> Link | None:
    return _link(await pg.fetchrow(_GET, *key.parameters()))


async def current_on(conn: Connection, key: LinkKey, *, lock: bool = False) -> Link | None:
    """The link; with `lock`, held until the transaction ends. Unlocked, it reads the
    committed row without holding it."""
    if lock:
        return _link(await fetchrow_for_share(conn, _GET, *key.parameters()))
    return _link(await conn.fetchrow(_GET, *key.parameters()))


async def active_spelled_on(
    conn: Connection, org: str, namespace: str, source_id: UUID, spellings: list[str]
) -> dict[str, Link]:
    """The source's active links, by subject, whose subject is one of `spellings` with
    ASCII letters in any case, read in the caller's authority transaction."""
    require_authority_transaction(conn)
    folded = sorted({ascii_lower(spelling) for spelling in spellings})
    rows = await conn.fetch(_ACTIVE_SPELLED, org, namespace, source_id, folded)
    return {row["subject"]: _row_link(row) for row in rows}


def ascii_lower(text: str) -> str:
    """`text` with its ASCII capitals in lower case and every other letter unchanged."""
    return text.translate(_ASCII_LOWER)


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _link(row: Record | None) -> Link | None:
    return None if row is None else _row_link(row)


def _row_link(row: Record) -> Link:
    return Link(
        row["selection_generation"],
        row["connection_id"],
        row["connection_generation"],
        row["link_generation"],
        row["active"],
    )


async def set_on(
    conn: Connection,
    key: LinkKey,
    *,
    selection_generation: int,
    connection_id: UUID,
    connection_generation: int,
    expected_link_generation: int,
    origin: WriteOrigin,
) -> int | None:
    """The caller holds the current source, worker profile, and account authorizations."""
    require_authority_transaction(conn)
    generations = (selection_generation, connection_generation)
    if not (
        all(type(value) is int and 0 < value < 2**63 for value in generations)
        and type(expected_link_generation) is int
        and 0 <= expected_link_generation < 2**63
        and connection_id.int != 0
    ):
        return None
    args = (
        *key.parameters(),
        selection_generation,
        connection_id,
        connection_generation,
        origin.agent,
        origin.session_id,
        origin.actor,
        origin.source_class,
    )
    if expected_link_generation == 0:
        generation = await conn.fetchval(_INSERT, *args)
    else:
        generation = await conn.fetchval(_REPLACE, *args, expected_link_generation)
    return int(generation) if type(generation) is int and generation > 0 else None


async def revoke_on(
    conn: Connection, key: LinkKey, *, expected_link_generation: int, origin: WriteOrigin
) -> bool:
    """Unlink the reader, recording the revoker as the row's last writer."""
    require_authority_transaction(conn)
    if type(expected_link_generation) is not int or not 0 < expected_link_generation < 2**63:
        return False
    generation = await conn.fetchval(
        _DISCONNECT,
        *key.parameters(),
        expected_link_generation,
        origin.agent,
        origin.session_id,
        origin.actor,
        origin.source_class,
    )
    return type(generation) is int
