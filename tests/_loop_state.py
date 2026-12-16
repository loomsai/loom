"""What a test leaves of this process's store clients on an event loop other than the
one the tests share.

Every async test and fixture runs on the session's loop (pyproject.toml); a unit test may
run on a loop of its own, which closes when it ends. `server.core.pg` keeps its pool, that
pool's close and opening, and its idle lock sessions per event loop, and `pg.close_pool()`
raises ProcessStopping ("Another event loop still owns Postgres state") while another loop
holds any of them. A test that leaves a pool on its own loop (`asyncio.run`, a private loop)
therefore makes every later close on the shared loop fail, and nothing can close that pool
from there. The ClickHouse client keeps one driver, whose connections belong to the loop it
connected on.

The conftests' guards call `forget_state_off` after each test and fail the test it
names anything for, so the failure stops at the test that left it.
"""

from __future__ import annotations

import asyncio
import sys
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

# Each ClickHouse client's driver and the event loop it connected on.
Connected = weakref.WeakKeyDictionary[Any, tuple[Any, asyncio.AbstractEventLoop]]


@contextmanager
def ch_connects_recorded() -> Iterator[Connected]:
    """Record where each ClickHouse client connects, which the client does not."""
    from server.core.ch import CHClient

    connected: Connected = weakref.WeakKeyDictionary()
    connect = CHClient.connect

    async def recorded(self: CHClient) -> None:
        before = getattr(self, "_client", None)
        try:
            await connect(self)
        finally:
            # A connect publishes its driver before its last step, which can still raise.
            if self._client is not before:
                connected[self] = (self._client, asyncio.get_running_loop())

    patch = pytest.MonkeyPatch()
    patch.setattr(CHClient, "connect", recorded)
    try:
        yield connected
    finally:
        patch.undo()


def _named(loop: asyncio.AbstractEventLoop) -> str:
    return "a closed event loop" if loop.is_closed() else "an event loop the tests do not share"


def _forget_postgres(shared: asyncio.AbstractEventLoop) -> list[str]:
    pg = sys.modules.get("server.core.pg")
    if pg is None:
        return []
    held = {
        "a Postgres pool": set(pg._pools),
        "a Postgres pool close, running or kept,": set(pg._closing),
        "a Postgres pool opening in progress": {
            loop for loop, lock in pg._opening.items() if lock.locked()
        },
        "an idle Postgres lock session": {
            loop for loop, stack in pg._idle_locks_by_loop.items() if stack
        },
    }
    left = [
        f"{what} on {_named(loop)}"
        for what, loops in held.items()
        for loop in loops
        if loop is not shared
    ]
    for by_loop in (
        pg._pools,
        pg._closing,
        pg._opening,
        pg._pool_places_by_loop,
        pg._class_places_by_loop,
        pg._idle_locks_by_loop,
    ):
        for loop in [loop for loop in by_loop if loop is not shared]:
            by_loop.pop(loop, None)
    return left


def _forget_clickhouse(shared: asyncio.AbstractEventLoop, connected: Connected) -> list[str]:
    from server.core.ch import get_client

    client = get_client()
    driver, loop = connected.get(client, (None, shared))
    if client._client is None or client._client is not driver or loop is shared:
        return []
    client._client = None
    connected.pop(client, None)
    return [f"the ClickHouse client connected on {_named(loop)}"]


def forget_state_off(shared: asyncio.AbstractEventLoop, connected: Connected | None = None) -> str:
    """Forget what this process's Postgres pool registry, and the ClickHouse client
    `connected` recorded, hold for an event loop other than `shared`, so the next test
    starts without it, and say what that was for the test's failure ('' for nothing).
    Reads only state in memory."""
    postgres = _forget_postgres(shared)
    clickhouse = [] if connected is None else _forget_clickhouse(shared, connected)
    if not postgres and not clickhouse:
        return ""
    said = [
        "test left store state on an event loop other than the one the tests share: "
        + "; ".join(postgres + clickhouse)
        + "."
    ]
    if postgres:
        said.append(
            "While a pool is held there, every pg.close_pool() on the shared loop raises "
            "ProcessStopping ('Another event loop still owns Postgres state'), and nothing "
            "can close it from there. Await the work in an async test, on the shared loop; a "
            "test that needs a loop of its own patches in a registry of its own "
            "(monkeypatch pg._pools, pg._opening, pg._closing and pg._idle_locks_by_loop)."
        )
    if clickhouse:
        said.append(
            "The shared loop cannot use its connections: await the work on the shared loop, "
            "or disconnect the client (get_client().disconnect()) on the loop it connected on."
        )
    said.append("The state is forgotten, so the next test runs without it.")
    return " ".join(said)
