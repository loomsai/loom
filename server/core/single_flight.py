"""Shared tasks by key in a process: callers that ask for a key while its task runs share
that task's answer instead of sending the same read again, unless the task started longer
ago than the caller accepts; a new task then replaces it for later callers, and the older
one runs on beside it to its end."""

from __future__ import annotations

import asyncio
import functools
import math
import time
from collections.abc import Callable, Coroutine, Hashable
from contextvars import Context
from typing import Any


class SingleFlight[K: Hashable, T]:
    """One caller's tasks by key, each answering a `T`, and when each started on `clock`.
    A caller keeps its own instance, so its keys and answers are its own."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        # The task running for each key, and the clock's reading when it started; a key
        # leaves both when its task ends, and a newer task for it replaces both.
        self._running: dict[K, asyncio.Future[T]] = {}
        self._began: dict[K, float] = {}
        self._clock = clock

    async def run(
        self,
        key: K,
        make: Callable[[], Coroutine[Any, Any, T]],
        *,
        context: Context | None = None,
    ) -> T:
        """The answer of `make()`, run as a task in `context` (a copy of the caller's by
        default), or of the task already running for `key`. Nothing is kept past the task.

        Every caller, the first included, waits through `shield`: a caller that stops waiting
        (a request whose deadline passed) does not cancel the task the others share."""
        return await asyncio.shield(self.start(key, make, context=context))

    def start(
        self,
        key: K,
        make: Callable[[], Coroutine[Any, Any, T]],
        *,
        context: Context | None = None,
        max_age_s: float = math.inf,
    ) -> asyncio.Future[T]:
        """The task running for `key` (`running`), else `make()` started now as one in
        `context`; for a caller that does not wait for the answer (a refresh behind a cached
        one). A task too old to join runs on to its end, and the new one is the key's task
        for the callers after this one."""
        if (task := self.running(key, max_age_s=max_age_s)) is not None:
            return task
        task = asyncio.get_running_loop().create_task(make(), context=context)
        self._running[key] = task
        self._began[key] = self._clock()
        task.add_done_callback(functools.partial(self._finished, key))
        return task

    def running(self, key: K, *, max_age_s: float = math.inf) -> asyncio.Future[T] | None:
        """The task for `key` that runs on this event loop and started less than
        `max_age_s` ago, which `start` joins rather than starting another; None when there
        is none."""
        task = self._running.get(key)
        if (
            task is None
            or task.done()
            or task.get_loop() is not asyncio.get_running_loop()
            or self._clock() - self._began[key] >= max_age_s
        ):
            return None
        return task

    def _finished(self, key: K, task: asyncio.Future[T]) -> None:
        if self._running.get(key) is task:
            del self._running[key], self._began[key]
        if not task.cancelled():
            # Retrieved: a task every caller left must not log "never retrieved".
            task.exception()
