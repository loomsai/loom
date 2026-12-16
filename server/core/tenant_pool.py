"""The reserve every per-process pool keeps for light tenants (`TenantPool`): request and
held slots, body and upload bytes and uploads (`server.core.admission`), ClickHouse
statement slots (`server.core.ch`) and Postgres connections (`server.core.pg`).

A pool of S units keeps R of them in reserve, ceil(S x LOOM_TENANT_POOL_RESERVE) unless the
pool says otherwise. Any key takes units while the pool, with them, holds at most S - R;
past that only a key holding at most f units, counting the new ones, may: f is R / 8
rounded up, at least the pool's floor. A pool that waits hands a freed unit to the waiter
the rule admits whose key holds the fewest, the oldest among equals; a pool that refuses
answers at once. Keys holding more than f units therefore hold at most S - R together, and a
key holding nothing is refused only when other light keys fill the reserve, however many
heavy keys there are (docs/architecture/failure-and-recovery.md#tenant-reserve).

The key is the running request's org (`current_key`), "-" outside a request. A unit taken
before its request's key is known counts in the pool's total alone until the request claims
it (`claim`), which the rule may refuse. Only a process that serves requests keeps the
reserve: at 0, the default, and in the workers child or a command, a pool admits as a plain
counter or semaphore does, room only and first come first served.
"""

from __future__ import annotations

import asyncio
import contextvars
import heapq
import itertools
import math
from collections import OrderedDict
from collections.abc import Callable, Iterable
from typing import NamedTuple

from server.core import retirement
from server.settings import settings

# The key of work outside any request.
OUTSIDE = "-"
# not a setting: the reserve holds eight light keys at the floor
FLOOR_SHARE = 8

_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("loom_tenant_key", default=OUTSIDE)


def current_key() -> str:
    """The running request's tenant key, "-" outside a request."""
    return _KEY.get()


def set_key(key: str) -> str:
    """Make `key` the running request's tenant key; the key before is returned."""
    before = _KEY.get()
    _KEY.set(key)
    return before


def serving() -> bool:
    """Whether this process serves requests; the workers child and a command run none."""
    return retirement.get_gate().role == "server"


def reserve_fraction() -> float:
    """LOOM_TENANT_POOL_RESERVE where requests run, else 0."""
    return settings.tenant_pool_reserve if serving() else 0.0


def share_reserve(size: int) -> int:
    """R for a pool of `size` units: its LOOM_TENANT_POOL_RESERVE share."""
    return min(size, math.ceil(size * reserve_fraction()))


def no_reserve(size: int) -> int:
    """R for a pool that keeps none."""
    return 0


class Bounds(NamedTuple):
    size: int  # S; 0 = no limit
    reserve: int  # R
    floor: int  # f


class _Waiter:
    __slots__ = ("future", "key", "order")

    def __init__(self, key: str | None, future: asyncio.Future[None], order: int) -> None:
        self.key = key
        self.future = future
        self.order = order


def _first_waiting(queue: Iterable[_Waiter]) -> _Waiter | None:
    """The oldest waiter still waiting: one whose wait was cancelled stays queued until it
    runs."""
    return next((w for w in queue if not w.future.done()), None)


class TenantPool:
    """One per-process pool of `size()` units (0: no limit), `reserve(size)` of them kept
    for keys holding at most the floor, and the units each key holds."""

    def __init__(
        self,
        size: Callable[[], int],
        *,
        reserve: Callable[[int], int] = share_reserve,
        floor: int = 1,
    ) -> None:
        self.size = size
        self.reserve = reserve
        self.floor = floor
        self.in_use = 0
        self.held: dict[str, int] = {}
        # Every waiter not handed a unit yet, oldest first, and each key's. A waiter leaves
        # both when it is handed one or its wait ends (`enter`).
        self._queue: OrderedDict[_Waiter, None] = OrderedDict()
        self._by_key: dict[str | None, OrderedDict[_Waiter, None]] = {}
        self._order = itertools.count()
        # With a reserve, a heap of the waiting keys by (held, oldest waiter's order,
        # stamp). The rule admits every key holding fewer units than one it admits, so only
        # the top is checked. give() refreshes a key that holds fewer, and an entry that
        # comes up stale (its key holds more, or its oldest waiter left) is refreshed then.
        self._heap: list[tuple[int, int, int, str | None]] = []
        self._live_stamp: dict[str | None, int] = {}  # the stamp of each key's live entry
        self._stamps = itertools.count()
        self._heap_built = False

    @property
    def waiters(self) -> int:
        return len(self._queue)

    def bounds(self) -> Bounds:
        """S, R and f now."""
        size = self.size()
        if size <= 0:
            return Bounds(0, 0, 0)
        reserve = self.reserve(size)
        return Bounds(size, reserve, max(self.floor, math.ceil(reserve / FLOOR_SHARE)))

    def unreserved(self) -> int:
        """S - R, at least 1: the most one ask may take; 0 = no limit."""
        size, reserve, _ = self.bounds()
        return max(1, size - reserve) if size else 0

    def has_room(self, n: int = 1) -> bool:
        """Whether `n` more units fit in the pool, whatever their key."""
        size = self.size()
        return size <= 0 or self.in_use + n <= size

    def admits(self, key: str | None, n: int = 1) -> bool:
        """Whether the rule lets `key` take `n` more units now. A key not known yet
        (None) needs room alone: the request claims the units once it knows its key."""
        return self._admits(self.bounds(), key, n)

    def _admits(self, bounds: Bounds, key: str | None, n: int) -> bool:
        if not bounds.size:
            return True
        if self.in_use + n > bounds.size:
            return False
        if key is None or self.in_use + n <= bounds.size - bounds.reserve:
            return True
        return self._held(key) + n <= bounds.floor

    def take(self, key: str | None = None, n: int = 1) -> bool:
        """Take `n` units for `key` when the rule admits them now; False, taking nothing,
        otherwise. A waiter the rule admits is served first."""
        self._hand_off()
        if not self.admits(key, n):
            return False
        self._add(key, n)
        return True

    async def enter(self, timeout_s: float | None, key: str | None = None) -> bool:
        """One unit for `key`, waiting up to `timeout_s` seconds (None: however long it
        takes); False when none came."""
        if self.take(key):
            return True
        waiter = _Waiter(key, asyncio.get_running_loop().create_future(), next(self._order))
        self._queue[waiter] = None
        self._by_key.setdefault(key, OrderedDict())[waiter] = None
        if self._heap_built and key not in self._live_stamp:
            self._refresh(key, waiter)
        try:
            async with asyncio.timeout(timeout_s):
                await waiter.future
        except TimeoutError:
            # True when the unit was handed over as the wait ended
            return waiter.future.done() and not waiter.future.cancelled()
        except BaseException:
            if waiter.future.done() and not waiter.future.cancelled():
                self.give(key)
            raise
        finally:
            self._leave(waiter)
        return True

    def give(self, key: str | None = None, n: int = 1) -> None:
        """Give back `n` units `key` holds, to the waiters first."""
        self.in_use -= n
        if key is not None:
            left = self.held[key] - n
            if left:
                self.held[key] = left
            else:
                del self.held[key]
            if key in self._live_stamp:
                self._refresh(key, _first_waiting(self._by_key.get(key, ())))
        self._hand_off()

    def full(self, key: str | None = None) -> bool:
        """Whether `key` would wait for a unit now: the rule refuses it, or a waiter the
        rule admits goes first."""
        return not self.admits(key) or self._next_waiter() is not None

    def claimable(self, key: str, n: int) -> bool:
        """Whether the rule would have let `key` take the `n` units a request of it took
        before its key was known."""
        bounds = self.bounds()
        if not bounds.reserve or self.in_use <= bounds.size - bounds.reserve:
            return True
        return self._held(key) + n <= bounds.floor

    def claim(self, key: str, n: int) -> None:
        """Count `n` units taken with no key as `key`'s (`claimable` first)."""
        self.held[key] = self.held.get(key, 0) + n

    def _held(self, key: str | None) -> int:
        return self.held.get(key, 0) if key is not None else 0

    def _add(self, key: str | None, n: int) -> None:
        self.in_use += n
        if key is not None:
            self.held[key] = self.held.get(key, 0) + n

    def _leave(self, waiter: _Waiter) -> None:
        self._queue.pop(waiter, None)
        queue = self._by_key.get(waiter.key)
        if queue is not None:
            queue.pop(waiter, None)
            if not queue:
                del self._by_key[waiter.key]
        if not self._queue:
            self._drop_heap()

    def _hand_off(self) -> None:
        while (waiter := self._next_waiter()) is not None:
            self._leave(waiter)
            self._add(waiter.key, 1)
            waiter.future.set_result(None)

    def _next_waiter(self) -> _Waiter | None:
        """The waiter a free unit goes to: none while the pool is full; with no reserve, the
        oldest; else the oldest waiter of the key holding the fewest, the oldest first among
        equals, when the rule admits it."""
        if not self._queue:
            return None
        bounds = self.bounds()
        if bounds.size and self.in_use >= bounds.size:
            return None
        if not bounds.reserve:
            self._drop_heap()
            return _first_waiting(self._queue)
        if not self._heap_built:
            self._heap_built = True
            for key, queue in self._by_key.items():
                self._refresh(key, _first_waiting(queue))
        return self._lightest(bounds)

    def _lightest(self, bounds: Bounds) -> _Waiter | None:
        """The oldest waiter of the key at the heap's top, when the rule admits it. Replaced
        entries are dropped on the way, and stale ones refreshed."""
        while self._heap:
            held, order, stamp, key = self._heap[0]
            if self._live_stamp.get(key) != stamp:  # replaced, or its key was taken out
                heapq.heappop(self._heap)
                continue
            head = _first_waiting(self._by_key.get(key, ()))
            if head is not None and (held, order) == (self._held(key), head.order):
                return head if self._admits(bounds, key, 1) else None
            heapq.heappop(self._heap)
            self._refresh(key, head)
        return None

    def _refresh(self, key: str | None, head: _Waiter | None) -> None:
        """Enter `key` in the heap at what it holds now and its oldest waiter `head`, or
        take it out when none of its waiters waits."""
        if head is None:
            self._live_stamp.pop(key, None)
        else:
            stamp = next(self._stamps)
            self._live_stamp[key] = stamp
            heapq.heappush(self._heap, (self._held(key), head.order, stamp, key))
        if len(self._heap) > 2 * len(self._live_stamp) + 1:
            # Replaced entries that never came up, as when a light key always waits on top.
            self._heap = [e for e in self._heap if self._live_stamp.get(e[3]) == e[2]]
            heapq.heapify(self._heap)

    def _drop_heap(self) -> None:
        """Drop the heap: no reserve, or no waiter, so it is built again when needed."""
        if self._heap_built:
            self._heap.clear()
            self._live_stamp.clear()
            self._heap_built = False
