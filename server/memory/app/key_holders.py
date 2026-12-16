"""Which memory keys a namespace holds now, for a caller that serves a key only while
the namespace holds a row at it."""

from __future__ import annotations

from collections.abc import Sequence

import server.memory.store as memory_repo
from server.memory.app.search import pg_validation


async def keys_held(org: str, namespace: str, memory_keys: Sequence[str]) -> set[str]:
    """The keys among `memory_keys` at which the namespace holds a row that is not
    deleted, under any agent, user or session. Under the Postgres authority the read
    starts once ClickHouse holds every revision the namespace committed, or fails
    (`published_reads`). No key, no statement."""
    keys = sorted({k for k in memory_keys if k})
    if not keys:
        return set()
    async with pg_validation.published_reads(org, [namespace]):
        rows = await memory_repo.rows_at_keys(org, namespace, keys)
    return {str(r["memory_key"]) for r in rows if r["tombstoned_at"] is None}
