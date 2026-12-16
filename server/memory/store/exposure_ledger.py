"""loom.memory_exposures: one row per read that returned memories, with the token's
subject and id, the returned keys and a query digest. Identifiers only: no content and no
query text."""

from __future__ import annotations

from typing import Any

from server.core.ch_writes import async_insert_settings
from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.memory_exposures"


async def insert(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(
        TABLE, rows, settings=async_insert_settings(background=True)
    )
