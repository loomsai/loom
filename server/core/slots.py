"""Slots a process hands out per event loop.

A module-level `asyncio.Semaphore` binds to the first loop that waits on it, and a later
loop (a test's own loop, a worker started with `asyncio.run`) then fails with "bound to a
different event loop": each loop gets its own semaphore, dropped with the loop.
"""

from __future__ import annotations

import asyncio
import weakref

LoopSemaphores = weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]


def loop_semaphore(registry: LoopSemaphores, size: int) -> asyncio.Semaphore:
    """The running loop's semaphore in `registry`, of `size` slots."""
    loop = asyncio.get_running_loop()
    slots = registry.get(loop)
    if slots is None:
        slots = registry[loop] = asyncio.Semaphore(size)
    return slots
