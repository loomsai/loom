"""The source worker authority stores' transaction rule, and their FOR SHARE NOWAIT
read: a row a writer holds refuses at once instead of waiting."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import asyncpg

from server.core import pg

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from asyncpg import Connection, Record


def require_authority_transaction(conn: Connection) -> None:
    """A worker authority write or row lock runs in the caller's Postgres authority
    transaction, which holds its fences and locks until commit."""
    if not pg.enabled() or not conn.is_in_transaction():
        raise RuntimeError("source worker authority requires an authority transaction")


@asynccontextmanager
async def scope_transaction(
    org: str, namespace: str, *, sources: bool = False
) -> AsyncIterator[Connection]:
    """An authority transaction holding the namespace's knowledge lock shared, so an
    owner erasure (which takes it exclusively) waits for it. `sources` also holds the
    source lock shared, before the knowledge lock, in the order source writes take them
    (`pg_source_lock`)."""
    if not pg.enabled():
        raise RuntimeError("source worker authority requires Postgres authority")
    async with pg.transaction() as conn:
        if sources:
            await conn.execute(
                f"SELECT pg_advisory_xact_lock_shared({pg.SOURCES_LOCK_KEY})", org, namespace
            )
        await conn.execute(
            f"SELECT pg_advisory_xact_lock_shared({pg.KNOWLEDGE_LOCK_KEY})", org, namespace
        )
        yield conn


async def allow_idle(conn: Connection, seconds: float) -> None:
    """Let the caller's authority transaction sit idle for `seconds`, never less than the
    pool's own limit, before Postgres ends it and releases its locks."""
    require_authority_transaction(conn)
    idle_ms = max(int(pg.idle_timeout_ms()), int(seconds * 1000))
    await conn.execute(f"SET LOCAL idle_in_transaction_session_timeout = {idle_ms}")


class WorkerRowBusy(Exception):
    """Another transaction holds the worker authority row."""


async def fetchrow_for_share(conn: Connection, query: str, *args: Any) -> Record | None:
    """The row, locked until the caller's transaction ends."""
    require_authority_transaction(conn)
    try:
        return await conn.fetchrow(query + " FOR SHARE NOWAIT", *args)
    except asyncpg.LockNotAvailableError:
        raise WorkerRowBusy from None
