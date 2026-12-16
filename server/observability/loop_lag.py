"""How late this process's event loop runs a ready callback.

A task sleeps a tenth of a second at a time and records how much later than asked it
woke. A callback that holds the loop, a full garbage collection or a saturated process
shows as that overshoot. A request waits as long before the outermost ASGI layer stamps
its start, a wait its budget cannot see; `loom.event_loop.lag_ms` reports it.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncIterator

_INTERVAL_S = 0.1  # not a setting: the gauge's resolution

# The metric reader's thread takes what the loop's sampler records.
_lock = threading.Lock()
_worst_ms: float | None = None


def _record(lag_ms: float) -> None:
    global _worst_ms
    with _lock:
        if _worst_ms is None or lag_ms > _worst_ms:
            _worst_ms = lag_ms


def take_worst_ms() -> float | None:
    """The largest overshoot since the last call, or None when no sample was taken."""
    global _worst_ms
    with _lock:
        worst, _worst_ms = _worst_ms, None
    return worst


async def run(interval_s: float = _INTERVAL_S) -> None:
    while True:
        due = time.perf_counter() + interval_s
        await asyncio.sleep(interval_s)
        _record(max(0.0, (time.perf_counter() - due) * 1000.0))


@contextlib.asynccontextmanager
async def sampling() -> AsyncIterator[None]:
    """The sampler on the running loop while the context is open, in a process that
    exports metrics; in any other nothing reads the gauge, so nothing samples."""
    from server.core.background import detached_task
    from server.observability import otel

    if not otel.metrics_on():
        yield
        return
    task = detached_task(run(), name="loom-event-loop-lag")
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
