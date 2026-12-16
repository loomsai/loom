"""Lock sessions as `server.core.pg.lock_session` opens and keeps them, with no Postgres
behind them: a connection that records its statements and a counter of opens."""

from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import Callable, Iterator
from typing import Any

import asyncpg
import pytest

from server.core import pg

# What a statement whose SQL holds a marker does: "hang" until its client timeout, as
# asyncpg's wait for a reply that never comes; "block" until it is cancelled; raise the
# exception; or answer after that many seconds.
Effect = str | BaseException | float


class LockConn:
    """Records each statement and whether a close or a terminate ran while one was in
    flight; calls its termination listeners once it ends, as asyncpg does."""

    def __init__(
        self,
        *,
        busy: bool = False,
        lost: str = "",
        effects: dict[str, Effect] | None = None,
        close_s: float = 0.0,
    ) -> None:
        self.busy, self.lost, self.close_s = busy, lost, close_s
        self.effects = dict(effects or {})
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.timeout: float | None = None
        self.listeners: set[Callable[[Any], None]] = set()
        self.running = 0
        self.closed = self.terminated = self.ended_mid_statement = False
        self.unlocked_at: list[float] = []

    async def execute(self, sql: str, *args: Any, timeout: float | None = None) -> str:  # noqa: ASYNC109 — asyncpg's API
        if self.is_closed():
            raise asyncpg.InterfaceError("connection is closed")  # as asyncpg's _check_open
        self.statements.append((sql, args))
        self.timeout = timeout
        self.running += 1
        try:
            for marker, effect in self.effects.items():
                if marker in sql:
                    await _apply(effect, timeout)
        finally:
            self.running -= 1
        if self.busy and "pg_advisory_lock(" in sql:
            raise asyncpg.LockNotAvailableError("lock timeout")
        if self.lost and self.lost in sql:
            raise asyncpg.ConnectionDoesNotExistError("connection lost")
        if "unlock_all" in sql:
            self.unlocked_at.append(time.monotonic())
        return "SELECT 1"

    def add_termination_listener(self, callback: Callable[[Any], None]) -> None:
        self.listeners.add(callback)

    def remove_termination_listener(self, callback: Callable[[Any], None]) -> None:
        self.listeners.discard(callback)

    def server_end(self) -> None:
        """The server ends the session: an idle_session_timeout, a pg_terminate_backend."""
        self.closed = True
        self._ended()

    def terminate(self) -> None:
        self.terminated = True
        self._ended()

    async def close(self, *, timeout: float | None = None) -> None:  # noqa: ASYNC109 — asyncpg's API
        await asyncio.sleep(self.close_s)
        self.closed = True
        self._ended()

    def is_closed(self) -> bool:
        return self.closed or self.terminated

    def kinds(self) -> list[str]:
        """Each statement by what it does: timeouts, lock or unlock."""
        return [
            "unlock" if "unlock_all" in sql else "lock" if "advisory_lock" in sql else "timeouts"
            for sql, _ in self.statements
        ]

    def _ended(self) -> None:
        if self.running:
            self.ended_mid_statement = True
        if self.listeners:
            loop = asyncio.get_running_loop()
            for callback in self.listeners:
                loop.call_soon(callback, self)
            self.listeners.clear()


async def _apply(effect: Effect, bound_s: float | None) -> None:
    if effect == "hang":
        await asyncio.sleep(bound_s or 0)
        raise TimeoutError
    if effect == "block":
        await asyncio.Event().wait()
    if isinstance(effect, BaseException):
        raise effect
    if isinstance(effect, float):
        await asyncio.sleep(effect)


class Opens:
    """`pg.connect_dedicated` as a counter: it hands out the connections queued first, then
    new ones."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *queued: LockConn) -> None:
        self.opened: list[LockConn] = []
        self.queued = list(queued)
        monkeypatch.setattr(pg, "connect_dedicated", self.connect)

    async def connect(self, **_: Any) -> LockConn:
        conn = self.queued.pop(0) if self.queued else LockConn()
        self.opened.append(conn)
        return conn


@pytest.fixture
def idle_locks(monkeypatch: pytest.MonkeyPatch) -> Iterator[weakref.WeakKeyDictionary[Any, Any]]:
    """A registry of idle lock sessions of the test's own, and of session places; the
    sessions left in it are ended afterwards, so none of their timers outlives the test."""
    idle: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()
    monkeypatch.setattr(pg, "_idle_locks_by_loop", idle)
    monkeypatch.setattr(pg, "_class_places_by_loop", weakref.WeakKeyDictionary())
    yield idle
    for stack in list(idle.values()):
        for entry in list(stack):
            pg._drop_idle(entry, end=True)


async def idle_lock_sessions(n: int) -> None:
    """`n` lock sessions held at once, then left idle."""
    leave = asyncio.Event()
    entered = asyncio.Semaphore(0)

    async def hold() -> None:
        async with pg.lock_session():
            entered.release()
            await leave.wait()

    holders = [asyncio.create_task(hold()) for _ in range(n)]
    async with asyncio.timeout(5):
        for _ in holders:
            await entered.acquire()
    leave.set()
    await asyncio.gather(*holders)


async def until(condition: Callable[[], object]) -> None:
    """Wait for `condition`; past 5 s fail the test instead of spinning on."""
    async with asyncio.timeout(5):
        while True:
            if condition():
                return
            await asyncio.sleep(0.001)


def idle_stack() -> list[Any]:
    """The running loop's idle lock sessions, oldest first."""
    return pg._idle_locks_by_loop.get(asyncio.get_running_loop(), [])


def short() -> dict[str, int]:
    return pg.pool_reading()["dedicated"]["short"]
