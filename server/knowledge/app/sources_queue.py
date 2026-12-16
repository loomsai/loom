"""This process's callers of one namespace's sources lease, queued in the order they came,
so concurrent sync turns of one namespace take the lease in turn rather than poll the
lease store against each other until one gives up."""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from collections.abc import AsyncIterator


class _Queue:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


# Per event loop, then per (org, namespace); an entry goes once its last caller leaves.
_queues: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str], _Queue]] = (
    weakref.WeakKeyDictionary()
)


@contextlib.asynccontextmanager
async def queued(org: str, namespace: str, wait_s: float) -> AsyncIterator[bool]:
    """Wait behind this process's other callers for the namespace: yields True once this
    caller's turn came, False when `wait_s` passed first. Every wait is timed, a free lock
    is taken at once."""
    queues = _queues.setdefault(asyncio.get_running_loop(), {})
    queue = queues.setdefault((org, namespace), _Queue())
    queue.users += 1
    try:
        try:
            async with asyncio.timeout(wait_s):
                await queue.lock.acquire()
        except TimeoutError:
            yield False
            return
        try:
            yield True
        finally:
            queue.lock.release()
    finally:
        queue.users -= 1
        if not queue.users:
            del queues[(org, namespace)]
