"""A ClickHouse client that holds a send inside its insert, for a case that acts while
the send waits there."""

from __future__ import annotations

import asyncio
from typing import Any


class HeldInsert:
    """A ClickHouse client whose first insert into `table` sets `entered`, then waits for
    `release` before it is sent."""

    def __init__(self, client: Any, table: str) -> None:
        self.client, self.table = client, table
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    async def insert(self, table: str, *args: Any, **kwargs: Any) -> Any:
        if table == self.table and not self.entered.is_set():
            self.entered.set()
            await self.release.wait()
        return await self.client.insert(table, *args, **kwargs)
