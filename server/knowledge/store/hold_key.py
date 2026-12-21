"""The deployment's hold key (`loom.knowledge_hold_key`): 32 random bytes, sealed under
purpose `knowledge.hold_key`, that key every held value's `match_hmac`. One row, drawn
once under a cluster lease (`server.knowledge.app.screening.hold_key`); `loom secrets
reseal` rewrites the row under a new root and never changes the key."""

from __future__ import annotations

from typing import Final

from server.core.ch import own_write_reads
from server.core.repo_base import _CHClient, _default_client

TABLE: Final = "loom.knowledge_hold_key"


async def sealed_key(*, ch: _CHClient | None = None) -> str | None:
    """The sealed key, or None before one was drawn. Read with read-your-writes, so a row
    another replica just wrote is seen."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT sealed FROM {TABLE} FINAL WHERE id = 0"
        )
    return str(row["sealed"]) if row else None


async def insert_key(sealed: str, *, ch: _CHClient | None = None) -> None:
    """Store a drawn key; the caller holds the key's lease and found no row under it."""
    await (ch or _default_client()).insert(
        TABLE, [{"id": 0, "sealed": sealed, "version": 1}], settings={"async_insert": 0}
    )
