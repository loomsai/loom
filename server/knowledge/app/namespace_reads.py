"""A process's per-namespace answers of one read, kept in a `TtlCache` and read together.

A request asks for several namespaces at once. Each is answered from the cache, else from
the read in flight for it, and the namespaces left are read in one more read, registered
under each of them before any await, so a request that misses one meanwhile joins it. The
read's answer is every waiting request's, so it runs in a context of its own, with no
request's query tag, quota key or deadline, and each request waits for it shielded: one
that stops waiting leaves it to the others and to the cache. A namespace forgotten while
its read runs is not kept from that read, which may predate the change that made the
caller forget it. A read that fails keeps nothing.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from server.core.ttl_cache import MISS, TtlCache


class NamespaceReads[V]:
    """The answers of `cache`, keyed by (org, namespace), and the reads in flight."""

    def __init__(self, cache: TtlCache[tuple[str, str], V], *, name: str) -> None:
        self.cache = cache
        self.name = name  # the name of each read's task
        # The read in flight under each (org, namespace) it reads; it leaves when it ends.
        self._reading: dict[tuple[str, str], asyncio.Task[dict[str, V]]] = {}

    async def get(
        self,
        org: str,
        namespaces: Sequence[str],
        read: Callable[[str, list[str]], Coroutine[Any, Any, dict[str, V]]],
    ) -> dict[str, V]:
        """Each of `namespaces` and its answer, from the cache, the read in flight for it,
        or `read(org, missed)`, which answers each namespace it is given, started now for
        the others. Raises what a read it waits for raised."""
        found: dict[str, V] = {}
        waits: dict[str, asyncio.Task[dict[str, V]]] = {}
        missed: list[str] = []
        for namespace in dict.fromkeys(namespaces):
            if (kept := self.cache.get((org, namespace), MISS)) is not MISS:
                found[namespace] = kept
            elif (task := self._reading.get((org, namespace))) is not None:
                waits[namespace] = task
            else:
                missed.append(namespace)
        if missed:
            task = asyncio.get_running_loop().create_task(
                self._read_and_keep(org, missed, read),
                name=self.name,
                context=contextvars.Context(),
            )
            task.add_done_callback(functools.partial(self._ended, org, missed))
            for namespace in missed:
                self._reading[(org, namespace)] = waits[namespace] = task
        for namespace, task in waits.items():
            found[namespace] = (await asyncio.shield(task))[namespace]
        return found

    async def _read_and_keep(
        self,
        org: str,
        namespaces: list[str],
        read: Callable[[str, list[str]], Coroutine[Any, Any, dict[str, V]]],
    ) -> dict[str, V]:
        mine = asyncio.current_task()
        began = time.monotonic()
        found = await read(org, namespaces)
        for namespace in namespaces:
            if self._reading.get((org, namespace)) is mine:
                self.cache.put((org, namespace), found[namespace], started=began)
        return found

    def _ended(self, org: str, namespaces: list[str], task: asyncio.Task[dict[str, V]]) -> None:
        for namespace in namespaces:
            if self._reading.get((org, namespace)) is task:
                del self._reading[(org, namespace)]
        if not task.cancelled():
            # Retrieved: a read every request left must not log "never retrieved".
            task.exception()

    def forget(self, org: str, namespace: str) -> None:
        """Drop the namespace's answer, and keep nothing of a read of it in flight: the
        next request reads the store."""
        self.cache.pop((org, namespace), None)
        self._reading.pop((org, namespace), None)

    def in_flight(self) -> set[asyncio.Task[dict[str, V]]]:
        """The reads in flight."""
        return set(self._reading.values())

    def clear(self) -> None:
        """Forget every answer and every read in flight."""
        self.cache.clear()
        self._reading.clear()
