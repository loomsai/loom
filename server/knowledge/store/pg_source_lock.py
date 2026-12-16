"""The Postgres reader/writer lock of a namespace's source registry (`pg.SOURCES_LOCK_KEY`).

Source writes hold it exclusively for as long as they hold `sources_lease`; a live
source frame holds it shared in its fence transaction while it rereads the source and
hands off its bytes. Postgres queues a new shared request behind a waiting exclusive
one, so a writer waits for the frames already running, never for a stream of new ones.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import asyncpg

from server.core import pg
from server.core.background import TaskSet
from server.core.errors import OverloadedError

# Sessions kept past their block (`Hold.keep_s`), referenced until released.
_kept = TaskSet()


class Hold:
    """How long the lock outlasts its block: `keep_s` seconds from the block's exit."""

    def __init__(self) -> None:
        self.keep_s = 0.0


async def _release_after(stack: AsyncExitStack, delay_s: float) -> None:
    try:
        await asyncio.sleep(delay_s)
    finally:
        await stack.aclose()


@asynccontextmanager
async def exclusive(org: str, namespace: str, *, wait_s: float) -> AsyncIterator[Hold]:
    """Hold the lock for the block, and for `Hold.keep_s` after it when the block sets that:
    a background task keeps the session, so cancelling the block cannot end the lock early.
    The session is outside the pool, so a write whose body needs pooled connections, or
    nests a second lease, never waits on a pool its own locks fill; `pg.lock_session` says
    how it is reused. On top of `wait_s`, a new session's place wait and connect are each
    bounded as a pooled acquire is, and every first statement by `first_timeout_s`; a stale
    reused session is replaced once (`_locked`), with one more place wait and connect."""
    hold = Hold()
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(_locked(org, namespace, wait_s))
        except asyncpg.LockNotAvailableError:
            raise OverloadedError(
                f"another change to the document sources of {namespace!r} is running; retry"
            ) from None
        except Exception as e:
            # An outage answers 503, as pg.transaction does; anything else as it is.
            if pg.is_outage(e):
                raise pg.PostgresUnavailableError("Postgres did not answer") from e
            raise
        try:
            yield hold
        finally:
            if hold.keep_s > 0:
                kept = stack.pop_all()
                _kept.spawn(_release_after(kept, hold.keep_s), name="source lock hold")


@asynccontextmanager
async def _locked(org: str, namespace: str, wait_s: float) -> AsyncIterator[None]:
    """The lock on a lock session, for the block. A reused session from before a failover is
    replaced once, on what is left of the wait."""
    started = time.monotonic()
    for fresh in (False, True):
        async with pg.lock_session(fresh=fresh) as session:
            # Dirty until the lock statement returns: a session cut off before then may hold
            # the lock, so its release terminates it.
            session.dirty = True
            left_s = wait_s - (time.monotonic() - started) if fresh else wait_s
            try:
                wait_ms = await _set_timeouts(session, left_s)
            except Exception as e:
                if fresh or not session.stale(e):
                    raise
                continue
            # The client timeout must outlast lock_timeout as well.
            await session.conn.execute(
                f"SELECT pg_advisory_lock({pg.SOURCES_LOCK_KEY})",
                org,
                namespace,
                timeout=wait_ms / 1000 + 1,
            )
            session.dirty = False
            yield
            return


async def _set_timeouts(session: pg.LockSession, wait_s: float) -> int:
    """Each hold sets both, so nothing an earlier hold left on the session applies."""
    wait_ms = max(1, int(wait_s * 1000))
    # A server-side bound just past lock_timeout, so lock_timeout decides.
    await session.conn.execute(
        "SELECT set_config('lock_timeout', $1, false), set_config('statement_timeout', $2, false)",
        f"{wait_ms}ms",
        f"{wait_ms + 1000}ms",
        # The session has no timeout of its own: a backend that stops answering here must
        # not hold the source lease for as long as TCP takes to notice.
        timeout=session.first_timeout_s,
    )
    return wait_ms
