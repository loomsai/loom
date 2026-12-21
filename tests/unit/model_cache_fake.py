"""The model caches' ClickHouse tables, faked: `CacheTables` stands in for the client the
LLM response cache and the shared embedding cache read and write, and `settle` waits for
the writes they leave running before a test reads the table again.

    fake = CacheTables()
    monkeypatch.setattr(ch_mod, "get_client", lambda: fake)
    await CachedLLMClient(inner, org="acme", ch=fake).complete("s", "a prompt")
    await settle()
    assert len(fake.rows) == 1
"""

from __future__ import annotations

import asyncio
from typing import Any

import server.embedding._cache as ec
from server.llm import cache as lc


class CacheTables:
    """The two model cache tables, as the ClickHouse client reads and writes them: rows by
    (model, key); a vector read for another dimension finds nothing."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        row = self.rows.get((params["model"], params["key"]))
        if row is None or ("dim" in params and len(row.get("embedding", [])) != params["dim"]):
            return None
        return row

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        for r in rows:
            self.rows[(r["model"], r["key"])] = r


async def settle() -> None:
    """Wait for the cache writes and the shared in-flight calls the caches left running."""
    for _ in range(3):
        await asyncio.sleep(0)
    for tasks in (lc._TASKS, ec._SHARED_TASKS):
        if tasks:
            await asyncio.gather(*list(tasks), return_exceptions=True)
