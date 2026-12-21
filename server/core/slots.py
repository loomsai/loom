"""Slots a process hands out: a semaphore per event loop, a bounded wait for one of its
slots, and an org's share of them.

A module-level `asyncio.Semaphore` binds to the first loop that waits on it, and a later
loop (a test's own loop, a worker started with `asyncio.run`) then fails with "bound to a
different event loop": each loop gets its own semaphore, or its own value of any kind
(`loop_value`). A semaphore a task has waited on refers to its loop, so that loop's entry
stays for the life of the process. A wait for a slot that runs out answers 503 OVERLOADED
(`acquire_slot`), and an org's share caps the slots one org holds at once, so that one org
cannot take them all (`org_shared_slot`).
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from server.core.errors import OverloadedError, RateLimitedError
from server.settings import settings

LoopSemaphores = weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]
# not a setting: the Retry-After the 503 promises
_RETRY_AFTER_S = 1


def loop_value[T](
    registry: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, T], make: Callable[[], T]
) -> T:
    """The running loop's value in `registry`, made by `make` on the loop's first use."""
    loop = asyncio.get_running_loop()
    value = registry.get(loop)
    if value is None:
        value = registry[loop] = make()
    return value


def loop_semaphore(registry: LoopSemaphores, size: int) -> asyncio.Semaphore:
    """The running loop's semaphore in `registry`, of `size` slots."""
    return loop_value(registry, lambda: asyncio.Semaphore(size))


async def acquire_slot(
    slots: asyncio.Semaphore, what: str, *, wait_s: float | None = None, **extra: Any
) -> None:
    """One of `slots`, or 503 OVERLOADED after `wait_s` seconds (`ch_pool_wait_ms` when
    None). A free slot is taken even at a `wait_s` of 0. Each caller passes slots of its own
    and names them in `what` for the error, which carries `extra` (a `reason`)."""
    if wait_s is None:
        wait_ms = int(settings.ch_pool_wait_ms)
        if wait_ms <= 0:
            await slots.acquire()
            return
        wait_s = wait_ms / 1000.0
    try:
        # Not wait_for, which at a timeout of 0 refuses a free slot too.
        async with asyncio.timeout(wait_s):
            await slots.acquire()
    except TimeoutError:
        raise OverloadedError(
            f"every {what} of this process is busy; retry shortly",
            retry_after_s=_RETRY_AFTER_S,
            **extra,
        ) from None


@asynccontextmanager
async def org_shared_slot(
    held: dict[str, int],
    org: str,
    org_limit: int,
    slots: asyncio.Semaphore,
    what: str,
    *,
    org_message: str,
    org_reason: str,
    busy_reason: str,
    wait_s: float | None = None,
) -> AsyncIterator[None]:
    """One of the org's `org_limit` slots, counted in `held` (429 RATE_LIMITED past them,
    with the text `org_message` and the reason `org_reason`), then one of `slots` through
    `acquire_slot` (503 OVERLOADED with the reason `busy_reason` after `wait_s`). The org's
    count is checked and taken with no await between, and its key is deleted when it returns
    to 0."""
    count = held.get(org, 0)
    if count >= org_limit:
        raise RateLimitedError(org_message, retry_after_s=2, reason=org_reason)
    held[org] = count + 1
    try:
        await acquire_slot(slots, what, wait_s=wait_s, reason=busy_reason)
        try:
            yield
        finally:
            slots.release()
    finally:
        if held[org] > 1:
            held[org] -= 1
        else:
            del held[org]
