"""The Postgres source lock: how a source write takes it, waits, refuses and reuses its
session (`pg.lock_session`)."""

import asyncio
import contextlib
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from server.core import pg, rmt_carry
from server.core.errors import OverloadedError
from server.knowledge.app import sources
from server.knowledge.app.source_sync import SourceGone
from server.knowledge.store import pg_source_lock
from tests.unit.pg_lock_fake import LockConn, Opens, idle_stack, short, until
from tests.unit.pg_lock_fake import idle_locks as idle_locks


def _no_pool():
    raise AssertionError("the source lock never takes a pooled connection")


@pytest.fixture(autouse=True)
def _own_sessions(idle_locks, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "connection", _no_pool)


@pytest.mark.asyncio
async def test_a_busy_source_lock_is_overloaded_not_a_statement_timeout(monkeypatch):
    conn = LockConn(busy=True)
    Opens(monkeypatch, conn)
    with pytest.raises(OverloadedError, match="document sources of 'docs'"):
        async with pg_source_lock.exclusive("org", "docs", wait_s=2.5):
            pytest.fail("the lock was not held")
    (timeouts, timeout_args), (lock, lock_args) = conn.statements
    assert "lock_timeout" in timeouts and "statement_timeout" in timeouts
    # The statement timeout outlasts the lock wait, so lock_timeout decides.
    assert timeout_args == ("2500ms", "3500ms")
    assert "pg_advisory_lock(" in lock and lock_args == ("org", "docs")
    # The client timeout outlasts the lock wait too.
    assert conn.timeout == 3.5


@pytest.mark.asyncio
async def test_the_source_lock_is_held_for_the_block(monkeypatch):
    conn = LockConn(busy=False)
    Opens(monkeypatch, conn)
    async with pg_source_lock.exclusive("org", "docs", wait_s=0):
        assert len(conn.statements) == 2
    assert conn.statements[0][1] == ("1ms", "1001ms")


@pytest.mark.asyncio
# A failover can surface on the session's first statement or on the lock itself.
@pytest.mark.parametrize("statement", ["set_config(", "pg_advisory_lock("])
async def test_a_lost_connection_while_locking_is_a_postgres_outage(monkeypatch, statement):
    Opens(monkeypatch, LockConn(busy=False, lost=statement))
    with pytest.raises(pg.PostgresUnavailableError):
        async with pg_source_lock.exclusive("org", "docs", wait_s=1):
            pytest.fail("the lock was not held")


@pytest.mark.asyncio
async def test_a_source_write_holds_the_lock_within_its_lease_wait(monkeypatch):
    now = [100.0]
    held: list[float] = []
    inside = False

    @asynccontextmanager
    async def lease(name, *, ttl_s, wait_s, ch, **_kw):
        now[0] += 0.2  # the lease wait spends part of wait_s
        yield True

    @asynccontextmanager
    async def exclusive(org, namespace, *, wait_s):
        nonlocal inside
        held.append(wait_s)
        inside = True
        try:
            yield pg_source_lock.Hold()
        finally:
            inside = False

    monkeypatch.setattr(sources.pg, "enabled", lambda: True)
    monkeypatch.setattr(sources.leases, "holding", lease)
    monkeypatch.setattr(sources.pg_source_lock, "exclusive", exclusive)
    # Only this module's clock: the event loop keeps the real one.
    monkeypatch.setattr(sources, "time", SimpleNamespace(monotonic=lambda: now[0]))
    async with sources.sources_lease("org", "docs", wait_s=5.0):
        assert inside
    # The lock gets only what the lease wait left of the 5 s.
    assert held == [pytest.approx(4.8)] and not inside


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [True, False])
async def test_an_unanswered_source_write_keeps_the_lock_until_its_send_bound(
    monkeypatch, answered
):
    bound_s = 0.3
    conn = LockConn()
    released = conn.unlocked_at

    @asynccontextmanager
    async def lease(name, *, ttl_s, wait_s, ch, settle_writes):
        # As leases.holding: the block's sends are tracked, and an unanswered one keeps
        # the lease key and fails the block.
        with rmt_carry.claim_writes(time.monotonic() + ttl_s) as pending:
            yield True
        if pending:
            raise sources.leases.LeaseUnavailable("claim has unanswered writes")

    Opens(monkeypatch, conn)
    monkeypatch.setattr(sources.pg, "enabled", lambda: True)
    monkeypatch.setattr(sources.leases, "holding", lease)
    monkeypatch.setattr(sources.rmt_carry, "send_bound_s", lambda: bound_s)
    raised = pytest.raises(sources.leases.LeaseUnavailable)
    with contextlib.nullcontext() if answered else raised:
        async with sources.sources_lease("org", "docs", wait_s=1.0):
            rmt_carry.note_send("retire-insert")
            if answered:
                rmt_carry.note_ended("retire-insert")
    exited = time.monotonic()
    if answered:
        assert released and released[0] <= exited
        assert [entry.conn for entry in idle_stack()] == [conn]
        return
    # The insert can still land: a frame's shared request must not get the lock yet, and the
    # session is not free for another write.
    await asyncio.sleep(bound_s / 3)
    assert not released and not idle_stack()
    await until(idle_stack)
    assert released and released[0] - exited >= bound_s - 0.01
    assert [entry.conn for entry in idle_stack()] == [conn]


class _LostConn:
    async def fetch(self, *args: Any) -> list[Any]:
        raise asyncpg.ConnectionDoesNotExistError("connection lost")


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["approval", "account", "link"])
async def test_plain_worker_authority_reads_answer_an_outage_with_503(monkeypatch, read):
    from uuid import UUID

    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts
    from server.knowledge.store import pg_mcp_worker_readers as readers

    @asynccontextmanager
    async def connection():
        yield _LostConn()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "connection", connection)
    worker, digest = UUID(int=1), "a" * 64
    calls = {
        "approval": lambda: approvals.current_generation(
            "org", "docs", worker, digest, "live", False
        ),
        "account": lambda: accounts.current_reader_account(
            "org", "docs", "alice", worker, UUID(int=2)
        ),
        "link": lambda: readers.current(readers.LinkKey("org", "docs", UUID(int=3), "alice")),
    }
    with pytest.raises(pg.PostgresUnavailableError):
        await calls[read]()


@pytest.mark.asyncio
async def test_a_lock_connection_that_never_opens_is_a_postgres_outage(monkeypatch):
    async def connect(*args: Any, **kwargs: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(pg.settings, "pg_dsn", "postgres://u@h/d")
    monkeypatch.setattr(pg.settings, "pg_statement_timeout_ms", 50)
    with pytest.raises(pg.PostgresUnavailableError):
        async with asyncio.timeout(5), pg_source_lock.exclusive("org", "docs", wait_s=0.05):
            pytest.fail("a lock was held without a connection")


@pytest.mark.asyncio(loop_scope="function")
async def test_a_busy_session_class_is_overloaded_not_an_outage(monkeypatch, pg_clock):
    # Every short place of the process taken: the lock waits for one within the task's
    # bound, then answers OVERLOADED, never POSTGRES_UNAVAILABLE.
    monkeypatch.setattr(pg.settings, "pg_dedicated_max_sessions", 1)
    monkeypatch.setattr(pg.settings, "pg_statement_timeout_ms", 100)
    monkeypatch.setattr(pg, "_class_places_by_loop", type(pg._class_places_by_loop)())
    monkeypatch.setattr(pg, "_overloaded", dict.fromkeys(("pool", "short", "long", "proof"), 0))
    assert await pg._class_places("short").enter(0)
    started = pg_clock()
    with pytest.raises(pg.PgSessionBusyError):
        async with pg_source_lock.exclusive("org", "docs", wait_s=0.05):
            pytest.fail("a lock was held without a session place")
    assert pg_clock() - started == pytest.approx(0.1)
    assert pg.pool_reading()["overloaded_total"]["short"] == 1


@pytest.mark.asyncio
async def test_a_lock_session_that_stops_answering_is_a_postgres_outage(monkeypatch):
    class _Silent(LockConn):
        async def execute(self, sql: str, *args: Any, **options: Any) -> str:
            # As asyncpg does: no reply ever comes, and the client timeout ends the wait.
            if options.get("timeout") is None:
                await asyncio.Event().wait()
            await asyncio.sleep(options["timeout"])
            raise TimeoutError

    monkeypatch.setattr(pg.settings, "pg_statement_timeout_ms", 50)
    Opens(monkeypatch, _Silent(busy=False))
    started = time.monotonic()
    with pytest.raises(pg.PostgresUnavailableError):
        async with asyncio.timeout(5), pg_source_lock.exclusive("org", "docs", wait_s=0.05):
            pytest.fail("a lock was held on a session that never answered")
    assert time.monotonic() - started < 1  # let go within the statement bound


async def _write(org: str = "org", namespace: str = "docs") -> None:
    async with pg_source_lock.exclusive(org, namespace, wait_s=1):
        pass


@pytest.mark.asyncio
async def test_consecutive_source_writes_reuse_one_lock_session(monkeypatch):
    opens = Opens(monkeypatch)
    await _write()
    await _write()
    (conn,) = opens.opened
    # The second write's statements follow the first's unlock, on the same session.
    assert conn.kinds() == ["timeouts", "lock", "unlock"] * 2 and not conn.is_closed()
    assert [entry.conn for entry in idle_stack()] == [conn]
    assert short()["in_use"] == 1 and short()["idle_locks"] == 1


@pytest.mark.asyncio
async def test_writes_of_two_namespaces_take_turns_on_one_session(monkeypatch):
    opens = Opens(monkeypatch)
    await _write("org", "a")
    await _write("org", "b")
    (conn,) = opens.opened
    assert conn.kinds() == ["timeouts", "lock", "unlock"] * 2
    locks = [args for sql, args in conn.statements if "advisory_lock(" in sql]
    assert locks == [("org", "a"), ("org", "b")]


@pytest.mark.asyncio
@pytest.mark.parametrize("unlock", ["lost", "hangs"])
async def test_a_failed_unlock_terminates_the_session(monkeypatch, unlock):
    monkeypatch.setattr(pg, "_RELEASE_TIMEOUT_S", 0.05)
    lost = asyncpg.ConnectionDoesNotExistError("connection lost")
    first = LockConn(effects={"unlock_all": lost if unlock == "lost" else "hang"})
    opens = Opens(monkeypatch, first)
    await _write()
    await asyncio.sleep(0)  # the place comes back once the release task is done
    assert first.kinds() == ["timeouts", "lock", "unlock"] and first.timeout == 0.05
    assert first.terminated and not idle_stack() and short()["in_use"] == 0
    await _write()
    assert len(opens.opened) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError, SourceGone, OverloadedError, asyncio.CancelledError])
async def test_a_block_that_raises_after_the_lock_keeps_its_session(monkeypatch, error):
    opens = Opens(monkeypatch)
    inside = asyncio.Event()

    async def write() -> None:
        async with pg_source_lock.exclusive("org", "docs", wait_s=1):
            inside.set()
            if error is asyncio.CancelledError:
                await asyncio.Event().wait()  # a client that disconnects mid-write
            raise error("in the block")

    task = asyncio.create_task(write())
    await until(inside.is_set)
    if error is asyncio.CancelledError:
        task.cancel()
    with pytest.raises(error):
        await task
    (conn,) = opens.opened
    assert conn.kinds() == ["timeouts", "lock", "unlock"] and not conn.is_closed()
    assert [entry.conn for entry in idle_stack()] == [conn]
    await _write()
    assert len(opens.opened) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["cancel in set_config", "cancel in lock", "lock refused"])
async def test_a_hold_cut_off_in_its_own_statements_terminates_its_session(monkeypatch, cut):
    effects = {
        "cancel in set_config": {"set_config": "block"},
        "cancel in lock": {"advisory_lock(": "block"},
    }
    conn = LockConn(busy=cut == "lock refused", effects=effects.get(cut))
    Opens(monkeypatch, conn)
    task = asyncio.create_task(_write())
    if cut == "lock refused":
        with pytest.raises(OverloadedError):
            await task
    else:
        await until(lambda: conn.running)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(0)
    # The session may hold the lock: no unlock is trusted, it is ended.
    assert "unlock" not in conn.kinds() and conn.terminated
    assert not idle_stack() and short()["in_use"] == 0


@pytest.mark.asyncio
async def test_a_cancel_during_release_never_closes_under_the_unlock(monkeypatch):
    conn = LockConn(effects={"unlock_all": 0.2})
    Opens(monkeypatch, conn)
    task = asyncio.create_task(_write())
    await until(lambda: "unlock" in conn.kinds())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not idle_stack()  # still unlocking
    await asyncio.sleep(0.3)
    assert conn.unlocked_at and [entry.conn for entry in idle_stack()] == [conn]
    assert not conn.ended_mid_statement and not conn.is_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["lost", "hangs"])
async def test_a_dead_reused_session_is_replaced_once(monkeypatch, first):
    monkeypatch.setattr(pg, "_LOCK_FIRST_STATEMENT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(pg.settings, "pg_statement_timeout_ms", 5000)
    opens = Opens(monkeypatch)
    leave = asyncio.Event()

    async def hold() -> None:
        async with pg_source_lock.exclusive("org", "docs", wait_s=1):
            await leave.wait()

    # Two writes at once leave two idle sessions.
    holders = [asyncio.create_task(hold()) for _ in range(2)]
    await until(lambda: len(opens.opened) == 2)
    leave.set()
    await asyncio.gather(*holders)
    other, dead = (entry.conn for entry in idle_stack())  # the one used last is taken
    dead.effects["set_config"] = (
        asyncpg.ConnectionDoesNotExistError("connection lost") if first == "lost" else "hang"
    )
    started = time.monotonic()
    await _write()
    await asyncio.sleep(0)
    assert time.monotonic() - started < 1  # not the 5 s statement timeout
    assert dead.timeout == 0.05 and dead.terminated
    # Every session from before the failover is ended too, and gives its place back.
    assert other.terminated and other.kinds() == ["timeouts", "lock", "unlock"]
    fresh = opens.opened[2]
    assert len(opens.opened) == 3 and fresh.kinds() == ["timeouts", "lock", "unlock"]
    assert [entry.conn for entry in idle_stack()] == [fresh] and short()["in_use"] == 1
    # Replaced once: a fresh session that fails too is an outage.
    fresh.effects["set_config"] = dead.effects["set_config"]
    opens.queued.append(LockConn(lost="set_config("))
    with pytest.raises(pg.PostgresUnavailableError):
        await _write()
    assert len(opens.opened) == 4


@pytest.mark.asyncio(loop_scope="function")
async def test_a_replaced_session_waits_only_for_what_is_left(monkeypatch, pg_clock):
    monkeypatch.setattr(pg_source_lock, "time", pg_clock)
    monkeypatch.setattr(pg, "_LOCK_FIRST_STATEMENT_TIMEOUT_S", 0.4)
    opens = Opens(monkeypatch)
    await _write()
    opens.opened[0].effects["set_config"] = "hang"
    await _write()
    # The dead session spent 0.4 s of the 1 s wait, so the fresh one's lock waits 0.6 s.
    assert opens.opened[1].statements[0][1] == ("600ms", "1600ms")


@pytest.mark.asyncio
async def test_a_take_drops_a_session_ended_before_its_listener_ran(monkeypatch):
    opens = Opens(monkeypatch)
    await _write()
    (entry,) = idle_stack()
    # Taken in the same loop turn as the end, before the termination listener runs.
    entry.conn.server_end()
    await _write()
    dead, fresh = opens.opened
    assert dead.kinds() == ["timeouts", "lock", "unlock"] and dead.terminated
    assert [entry.conn for entry in idle_stack()] == [fresh] and short()["in_use"] == 1


@pytest.mark.asyncio
async def test_a_failed_connect_ends_the_sessions_that_went_idle_meanwhile(monkeypatch):
    opens = Opens(monkeypatch)
    leave, refuse = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with pg_source_lock.exclusive("org", "a", wait_s=1):
            await leave.wait()

    async def refused(**_: Any) -> LockConn:
        await refuse.wait()
        raise ConnectionRefusedError("the server is failing over")

    holder = asyncio.create_task(hold())
    await until(lambda: opens.opened)
    monkeypatch.setattr(pg, "connect_dedicated", refused)
    writer = asyncio.create_task(_write("org", "b"))
    await until(lambda: short()["in_use"] == 2)  # the second write is connecting
    leave.set()
    await holder
    (idle,) = idle_stack()
    refuse.set()
    with pytest.raises(pg.PostgresUnavailableError):
        await writer
    # A failed connect is a failover signal: the session from before it is not reused.
    assert idle.conn.terminated and not idle_stack() and short()["in_use"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_an_idle_lock_session_ends_after_its_lifetime_with_no_further_take(
    monkeypatch, pg_clock
):
    opens = Opens(monkeypatch)
    await _write()
    (conn,) = opens.opened
    await asyncio.sleep(pg._LOCK_IDLE_LIFETIME_S - 1)
    assert not conn.is_closed() and short() == {
        "in_use": 1,
        "max": pg.settings.pg_dedicated_max_sessions,
        "idle_locks": 1,
    }
    await asyncio.sleep(2)
    assert conn.terminated and short()["in_use"] == 0 and short()["idle_locks"] == 0


@pytest.mark.asyncio
async def test_a_server_ended_idle_session_gives_its_place_back_at_once(monkeypatch):
    Opens(monkeypatch)
    await _write()
    (entry,) = idle_stack()
    entry.conn.server_end()
    await asyncio.sleep(0)
    assert not idle_stack() and entry.timer.cancelled() and short()["in_use"] == 0


@pytest.mark.asyncio
async def test_a_reused_session_leaves_its_timer_and_listener_behind(monkeypatch):
    opens = Opens(monkeypatch)
    await _write()
    (first,) = idle_stack()
    async with pg_source_lock.exclusive("org", "docs", wait_s=1):
        assert not idle_stack() and first.timer.cancelled() and not first.conn.listeners
        first.conn.server_end()  # mid-hold: nothing gives the hold's place back
        await asyncio.sleep(0)
        assert short()["in_use"] == 1
    await asyncio.sleep(0)
    # The unlock found the session gone: ended, and its place given back once.
    assert first.conn.terminated and not idle_stack() and short()["in_use"] == 0
    assert len(opens.opened) == 1
