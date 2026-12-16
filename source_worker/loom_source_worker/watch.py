"""Change notices for watched sources: one upstream session a connection, kept in this
process's memory and nowhere else.

A notice is a hint. The registry remembers that the server named an id; it reads no
resource, confirms no access and writes nothing. A restart, another replica or a closed
session loses what was remembered, which costs a late hint and nothing else.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from uuid import UUID

from .mcp_client import MAX_WATCH_SECONDS, MCPSourceClient, MCPSourceError
from .protocol import AccountBinding, WatchGrant
from .read_service import ReadFailure, Watched

_WATCH_SOURCES = 8  # not a setting: bounds what one session remembers
_KEEPALIVE_SECONDS = 30
# How long a profile whose server offers no subscriptions, or refuses the notification
# stream, is not asked again.
_UNWATCHED_SECONDS = 3600

# Passes a notice to its session: a resource's address, or None for a changed list.
Notice = Callable[[str | None], None]
# Builds the connection's watching client with the credential a read resolves.
Open = Callable[[Notice], MCPSourceClient]


@dataclass(eq=False)
class _Source:
    """What one source watches on its session and what it was told since its last call."""

    selection_generation: int
    ids: tuple[str, ...] = ()
    # Each id by its own text: a notice is remembered as the id the source holds, so a
    # source keeps one copy of an address however often the server names it.
    held: dict[str, str] = field(default_factory=dict)
    lease_ends: float = 0.0
    # Never an id outside `held`, so at most the body's 240.
    notified: set[str] = field(default_factory=set)
    list_changed: bool = False


class _Session:
    def __init__(self, binding: AccountBinding) -> None:
        self.binding = binding
        self.lock = asyncio.Lock()
        # None until the call that created the session has opened it.
        self.client: MCPSourceClient | None = None
        self.opened = 0.0
        self.sources: dict[UUID, _Source] = {}
        # In the order subscribed.
        self.subscribed: dict[str, None] = {}

    def notice(self, uri: str | None) -> None:
        """Remember a notice for every source that holds its address; an address no
        source holds, a sub-resource's included, is dropped."""
        for source in self.sources.values():
            if uri is None:
                source.list_changed = True
            elif uri in source.held:
                source.notified.add(source.held[uri])


@asynccontextmanager
async def _held(lock: asyncio.Lock, deadline: float) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout_at(deadline):
            await lock.acquire()
    except TimeoutError:
        raise ReadFailure("timeout") from None
    try:
        yield
    finally:
        lock.release()


class WatchRegistry:
    """At most `sessions` watching sessions, one a connection, each with up to
    `_WATCH_SOURCES` sources. `sessions` of 0 turns watching off."""

    def __init__(self, sessions: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._cap = sessions
        self._clock = clock
        self._sessions: dict[UUID, _Session] = {}
        # When the server of a profile, by its digest, may be asked again.
        self._unwatched: dict[str, float] = {}
        self._keepalive_task: asyncio.Task[None] | None = None

    async def watch(
        self, grant: WatchGrant, ids: tuple[str, ...], open_client: Open, *, deadline: float
    ) -> Watched:
        """Watch `ids` for the grant's source and answer what its session heard since
        the source's last call, which the source then forgets."""
        binding = grant.binding
        if not self._cap:
            return Watched(watching=False)
        while True:
            # Read again after each wait: a call that waited for a session may find that
            # the session's own call learned the server sends no notice.
            if self._unwatched.get(binding.profile_digest, 0.0) > self._clock():
                return Watched(watching=False)
            session = self._sessions.get(binding.connection_id)
            if session is None:
                if len(self._sessions) >= self._cap:
                    raise ReadFailure("overloaded")
                session = self._sessions[binding.connection_id] = _Session(binding)
            async with _held(session.lock, deadline):
                # A session that ended while this call waited for it is looked up again.
                if self._sessions.get(binding.connection_id) is session:
                    answer = await self._serve(session, grant, ids, open_client, deadline)
                    if answer is not None:
                        return answer

    async def _serve(
        self,
        session: _Session,
        grant: WatchGrant,
        ids: tuple[str, ...],
        open_client: Open,
        deadline: float,
    ) -> Watched | None:
        """One call under the session's lock; None once the session ended and the call
        starts over with a new one."""
        binding, now = grant.binding, self._clock()
        if session.binding.connection_generation != binding.connection_generation:
            await self._end(session)
            return None
        if session.binding != binding:
            raise ReadFailure("denied")
        client = session.client
        opened = client is None
        if client is None:
            try:
                client = open_client(session.notice)
                await client.__aenter__()
            except BaseException:
                await self._end(session)
                raise
            session.client, session.opened = client, now
        elif self._spent(session, now):
            await self._end(session)
            return None
        if not client.notifies:
            await self._unwatch(session, now)
            return Watched(watching=False)
        self._start_keepalive()
        self._expire(session, now)
        source = session.sources.get(grant.source_id)
        resumed = source is not None and source.selection_generation == grant.selection_generation
        if source is None or not resumed:
            if source is None and len(session.sources) >= _WATCH_SOURCES:
                raise ReadFailure("overloaded")
            source = session.sources[grant.source_id] = _Source(grant.selection_generation)
        source.ids, source.held = ids, {uri: uri for uri in ids}
        source.notified = {source.held[uri] for uri in source.notified if uri in source.held}
        source.lease_ends = now + grant.lease_seconds
        try:
            await self._subscribe(session, source, deadline)
            await self._unsubscribe(session, deadline)
        except MCPSourceError:
            await self._end(session)
            if opened:
                raise
            # A session an earlier call opened can fail where this call's would not, as
            # with a token the connection has since replaced: start over on a session
            # opened with the credential this call resolved.
            return None
        # A caller past the deadline may have stopped waiting: the notices stay for the
        # source's next call.
        self._cut(deadline)
        changed = tuple(uri for uri in source.ids if uri in source.notified)
        answer = Watched(
            watching=True, resumed=resumed, changed=changed, list_changed=source.list_changed
        )
        source.notified.clear()
        source.list_changed = False
        return answer

    @staticmethod
    def _cut(deadline: float) -> None:
        """Stop between two requests once the deadline has passed: a request cut while
        in flight would end the session for every source."""
        if asyncio.get_running_loop().time() >= deadline:
            raise ReadFailure("timeout")

    async def _subscribe(self, session: _Session, source: _Source, deadline: float) -> None:
        """Subscribe each id of the calling source that is not subscribed, one request
        at a time. An id the server or the address rule refuses stays unsubscribed and
        is tried again at the source's next call: no other source's call sends it."""
        client = session.client
        assert client is not None
        for uri in source.ids:
            if uri not in session.subscribed:
                self._cut(deadline)
                if await client.subscribe(uri):
                    session.subscribed[uri] = None

    async def _unsubscribe(self, session: _Session, deadline: float) -> None:
        """Withdraw each subscription no source holds any longer. An id the server
        refuses to withdraw is forgotten too: its notices are dropped."""
        client = session.client
        assert client is not None
        held = {uri for source in session.sources.values() for uri in source.held}
        for uri in [uri for uri in session.subscribed if uri not in held]:
            self._cut(deadline)
            await client.unsubscribe(uri)
            del session.subscribed[uri]

    def _expire(self, session: _Session, now: float) -> None:
        for source_id in [
            key for key, source in session.sources.items() if source.lease_ends <= now
        ]:
            del session.sources[source_id]

    def _spent(self, session: _Session, now: float) -> bool:
        """Whether an open session failed or lived its hour."""
        client = session.client
        assert client is not None
        return client.failure is not None or now - session.opened >= MAX_WATCH_SECONDS

    async def _unwatch(self, session: _Session, now: float) -> None:
        """End a session whose server sends no notice, and do not ask a server of its
        profile again for an hour."""
        self._unwatched[session.binding.profile_digest] = now + _UNWATCHED_SECONDS
        await self._end(session)

    async def _end(self, session: _Session) -> None:
        """Close a session with everything it remembered. The caller holds its lock."""
        connection_id = session.binding.connection_id
        if self._sessions.get(connection_id) is session:
            del self._sessions[connection_id]
        client, session.client = session.client, None
        session.sources.clear()
        session.subscribed.clear()
        if client is not None:
            try:
                await client.__aexit__(None, None, None)
            except MCPSourceError:
                pass  # The session is closed whatever it failed with.

    def _start_keepalive(self) -> None:
        if self._keepalive_task is None or self._keepalive_task.done():
            self._keepalive_task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while self._sessions:
            await asyncio.sleep(_KEEPALIVE_SECONDS)
            await self.keepalive()

    async def keepalive(self) -> None:
        """One keep-alive of every session, each under its own lock: end the sources
        whose lease has passed, withdraw what no source holds, and ping. The client
        reads the connection's record before each request, so a revoked, replaced or
        expired record ends its session here at the latest."""
        await asyncio.gather(*(self._tick(session) for session in list(self._sessions.values())))

    async def _tick(self, session: _Session) -> None:
        """One session's keep-alive. It waits one period for the session and starts no
        withdrawal and no ping after it, so a slow server holds every session's next
        keep-alive back by one period and its requests in flight at most."""
        deadline = asyncio.get_running_loop().time() + _KEEPALIVE_SECONDS
        try:
            async with _held(session.lock, deadline):
                client = session.client
                if client is None:
                    return
                now = self._clock()
                self._expire(session, now)
                if not session.sources or self._spent(session, now):
                    await self._end(session)
                elif not client.notifies:
                    await self._unwatch(session, now)
                else:
                    try:
                        await self._unsubscribe(session, deadline)
                        self._cut(deadline)
                        await client.ping()
                    except ReadFailure:
                        # Only `_cut` raises it here, once the period has passed: the
                        # next keep-alive withdraws the rest and pings.
                        pass
                    except Exception:  # noqa: BLE001 — one session's failure must not stop the others' keep-alive
                        await self._end(session)
        except ReadFailure:
            # The session was held for the whole period: by a call, whose own requests
            # read the record, or by its closing.
            pass

    async def close(self, connection_id: UUID) -> None:
        """End the connection's session now, as a revocation does. A session a call
        opened for the connection while this one waited for the lock ends too."""
        while (session := self._sessions.get(connection_id)) is not None:
            async with session.lock:
                await self._end(session)

    async def aclose(self) -> None:
        """End every session at shutdown, all at the same time: a stop takes the slowest
        session's closing, not the sum of them."""
        task, self._keepalive_task = self._keepalive_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.gather(*(self.close(connection_id) for connection_id in list(self._sessions)))
