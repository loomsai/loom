"""Store calls an integration test makes in its own process, against the server's stores.

`stores` connects the process's ClickHouse client and, on leaving, disconnects it and
closes the Postgres pool a call opened on this event loop (under the Postgres authority).
`run` awaits one call inside it on a loop of its own, for a test that is not async. A pool
left on a loop makes the next loop's `pg.close_pool` refuse ("Another event loop still
owns Postgres state"), so every in-process store call of a test goes through one of them.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from server.core import pg
from server.core.ch import get_client


@contextlib.asynccontextmanager
async def stores() -> AsyncIterator[Any]:
    """This process's ClickHouse client, connected as a server's is."""
    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        try:
            await ch.disconnect()
        finally:
            if pg.enabled():
                await pg.close_pool()


def run[T](call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited inside `stores`, on a loop of its own."""

    async def inside() -> T:
        async with stores():
            return await call()

    return asyncio.run(inside())
