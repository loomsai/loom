"""Requests that wait together share a proof, and each is answered only by a proof that
started after it arrived. The window is off here (`KEPT_SECONDS` 0), so no call takes a
kept answer; the window's own tests set it back.

Time is the manual clock of `clock_fake.idle_time`: a wait advances it to the next timer
at once, so a 3.5-second proof takes no wall time and a deadline expires only while every
task waits.
"""

from __future__ import annotations

import asyncio
import contextvars
import itertools
from typing import Any

import pytest

from server.core import ch
from server.core.ch import PROOF_SLOTS, current_query_tag, query_tag, quota_key_var
from server.core.logging_config import request_id_var
from server.core.traffic_context import traffic_class_var
from server.knowledge.store import mirror_latch as store
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.mirror_latch_fake import KeeperWorld

WINDOW = store.KEPT_SECONDS


@pytest.fixture(autouse=True)
def no_window(monkeypatch):
    monkeypatch.setattr(store, "KEPT_SECONDS", 0.0)


@pytest.fixture
async def clock():
    with idle_time(asyncio.get_running_loop(), ManualClock(t=1000.0)) as manual:
        yield manual


class TimedWorld(KeeperWorld):
    """A store whose proofs take `seconds`, spent at their first statement, or wait there
    for `hold`."""

    def __init__(self, seconds=0.0, **kwargs):
        super().__init__(**kwargs)
        self.seconds = seconds
        self.hold: asyncio.Event | None = None
        self.held = asyncio.Event()

    async def query_one(self, sql, params=None):
        if sql == store._HEAD:
            if self.hold is not None:
                self.held.set()
                await self.hold.wait()
            await asyncio.sleep(self.seconds)
        return await super().query_one(sql, params)


async def _at(seconds: float, world: KeeperWorld, operation=store.enabled) -> Any:
    await asyncio.sleep(seconds)
    try:
        return await operation(ch=world)
    except store.LatchUnavailable as refusal:
        return type(refusal)


async def _settled(world: KeeperWorld) -> None:
    """Every proof task has ended and reported it."""
    for _ in range(5):
        await asyncio.sleep(0)
    assert not world.proof_tasks and not world.proof_waiting
    assert world.slots._value == PROOF_SLOTS and world.running == 0


async def test_ten_a_second_with_a_half_second_proof_admits_every_call(clock):
    """Fails when each call runs a proof of its own (a hundred proofs, most of them
    waiting for a slot), when a call is refused, or when more proofs run at once than
    the gate has slots."""
    world = TimedWorld(0.5)
    answers = await asyncio.gather(*(_at(call / 10, world) for call in range(100)))
    assert answers == [False] * 100
    assert world.peak <= PROOF_SLOTS
    # At most `PROOF_SLOTS` proofs every half second for ten seconds, and one more.
    assert world.sessions == world.counts["barrier"] <= PROOF_SLOTS * 20 + 1 < 100
    assert not world.leases
    await _settled(world)


async def test_one_a_second_with_a_three_and_a_half_second_proof_admits_every_call(clock):
    """Fails when a call that arrives while a slot is free does not start its proof at
    once, or when a proof slower than two seconds is refused on the four slots such a
    proof keeps. At one call a second no call waits for a slot: the next test has one
    that does."""
    world = TimedWorld(3.5, slots=4)
    answers = await asyncio.gather(*(_at(call, world) for call in range(20)))
    assert answers == [False] * 20
    assert world.peak <= 4 and not world.leases


async def test_a_proof_that_waited_for_a_slot_has_its_whole_deadline(clock):
    """Fails when the wait for a slot counts inside the shared proof's deadline: the
    proof would expire with the call that began its group, and the one more proof of the
    call that joined later would end after that call's own deadline. Fails also when
    each call that waited runs a proof of its own (six sessions)."""
    world = TimedWorld(3.5, slots=4)
    began = clock.monotonic()
    ended = {}

    async def call(at):
        answer = await _at(at, world)
        ended[at] = clock.monotonic() - began
        return answer

    # Four proofs hold every slot until 3.5 s. The calls of 1.0 s and 3.0 s wait in one
    # group, whose proof runs from 3.5 s to 7.0 s.
    answers = await asyncio.gather(*(call(at) for at in (0, 0.1, 0.2, 0.3, 1.0, 3.0)))
    assert answers == [False] * 4 + [store.LatchUnreadable, False]
    # The call of 1.0 s is refused at its own deadline; the proof goes on for the other.
    assert ended[1.0] == pytest.approx(6.0) and ended[3.0] == pytest.approx(7.0)
    assert world.sessions == world.counts["barrier"] == 5
    assert world.peak == 4 and not world.leases
    await _settled(world)


async def test_a_call_refused_while_it_waited_logs_its_own_request(clock, caplog):
    """Fails when a call refused at its own deadline, or by a proof task that ended
    without a decision, leaves no line under its request id: the proof's own line is
    written in a context that has none."""

    async def call(world, request):
        request_id_var.set(request)
        return await _at(0, world)

    def lines(request):
        return [
            (record.args[1], record.args[2], record.args[6])
            for record in caplog.records
            if record.msg.startswith("Session protection proof refused")
            and record.args[0] == request
        ]

    world = TimedWorld(9.0)
    with caplog.at_level("WARNING", logger=store.__name__):
        answers = await asyncio.gather(call(world, "waited-a"), call(world, "waited-b"))
        assert answers == [store.LatchUnreadable] * 2
        # One line a call, with the stage, the exception and whether its deadline expired.
        assert lines("waited-a") == lines("waited-b") == [("enabled.wait", "TimeoutError", True)]
        await asyncio.sleep(5)
        await _settled(world)

        world = TimedWorld()
        world.hold = asyncio.Event()
        lost = asyncio.create_task(call(world, "lost-a"))
        await world.held.wait()
        (proof,) = world.proof_tasks
        proof.cancel()
        assert await lost is store.LatchUnreadable
        assert lines("lost-a") == [("enabled.lost", "LatchUnreadable", False)]
        await _settled(world)

        # An admitted call adds no line.
        world = TimedWorld()
        assert await call(world, "admitted") is False
        assert lines("admitted") == []


async def test_no_call_is_admitted_by_a_proof_that_began_before_it_arrived(clock, monkeypatch):
    """Fails when a call joins a proof that has sent a statement. Arrivals and barrier
    writes take numbers from one counter: every call a proof answered has a number below
    that proof's barrier, whatever the schedule."""
    numbers = itertools.count()
    arrival: contextvars.ContextVar[int] = contextvars.ContextVar("arrival")
    groups = []

    class Numbered(store._Group):
        def __init__(self):
            self.joined: list[int] = []
            self.first_statement = self.barrier = None
            super().__init__()
            groups.append(self)

        @property
        def members(self):
            return self._members

        @members.setter
        def members(self, count):
            if count > getattr(self, "_members", 0):
                self.joined.append(arrival.get())
            self._members = count

    def proving():
        return next(group for group in groups if group.task is asyncio.current_task())

    class World(TimedWorld):
        async def query_one(self, sql, params=None):
            group = proving()
            if group.first_statement is None:
                group.first_statement = next(numbers)
            return await super().query_one(sql, params)

        async def execute(self, sql, params=None):
            if sql.startswith("INSERT INTO loom._migration_lock"):
                proving().barrier = next(numbers)
            return await super().execute(sql, params)

    monkeypatch.setattr(store, "_Group", Numbered)
    world = World(0.3)

    async def call(seconds):
        await asyncio.sleep(seconds)
        arrival.set(next(numbers))
        return await store.enabled(ch=world)

    # 300 arrivals over about 12 seconds in bursts and gaps, from a fixed sequence.
    times, at = [], 0.0
    for index in range(300):
        at += (index * 7919 % 13) / 150
        times.append(at)
    answers = await asyncio.gather(*(call(at) for at in times))
    assert answers == [False] * 300
    assert sorted(number for group in groups for number in group.joined) == sorted(
        set(range(next(numbers)))
        - {g.barrier for g in groups}
        - {g.first_statement for g in groups}
    )
    for group in groups:
        assert group.answer.result() == "absent" and group.joined
        assert max(group.joined) < group.first_statement < group.barrier
    assert 1 < len(groups) < 300 and world.peak <= PROOF_SLOTS


async def test_a_latch_set_while_a_proof_runs_refuses_every_call_that_arrived_after_the_set(clock):
    """Fails when a call that arrives after the latch is set is answered by the proof
    that was already running, which read the latch absent before the set."""
    world = TimedWorld()
    release = asyncio.Event()
    query_one = world.query_one
    read = asyncio.Event()

    async def held_after_the_ordered_read(sql, params=None):
        if sql == store._TAIL and not read.is_set():
            read.set()
            await release.wait()
        return await query_one(sql, params)

    world.query_one = held_after_the_ordered_read
    before = [asyncio.create_task(_at(0, world)) for _ in range(3)]
    await read.wait()
    assert world.calls == ["head", "barrier", "ordered", "release"]
    # Another process sets the latch, acknowledged, while the first proof is past its read.
    world.enabled = True
    after = [asyncio.create_task(_at(0, world)) for _ in range(5)]
    assert await asyncio.gather(*after) == [True] * 5
    release.set()
    # The calls that arrived before the set are answered by the proof ordered before it.
    assert await asyncio.gather(*before) == [False] * 3
    assert world.sessions == 2 and not world.leases
    await _settled(world)


async def test_a_latch_set_between_the_head_and_the_barrier_refuses_every_member(clock):
    """Fails when the head's unordered latch read decides an absence: a latch set after
    the head and before the barrier is seen by the ordered read, and every call the
    proof answers is refused."""
    world = TimedWorld()
    release, read = asyncio.Event(), asyncio.Event()
    query_one = world.query_one

    async def held_after_the_head(sql, params=None):
        row = await query_one(sql, params)
        if sql == store._HEAD:
            read.set()
            await release.wait()
        return row

    world.query_one = held_after_the_head
    calls = [asyncio.create_task(_at(0, world)) for _ in range(3)]
    await read.wait()
    assert world.calls == ["head"]
    # Another process sets the latch, acknowledged; this backend has not seen it.
    world.enabled = True
    release.set()
    assert await asyncio.gather(*calls) == [True] * 3
    # One proof for the three, which released its own key and sent its tail.
    assert world.calls == ["head", "barrier", "ordered", "release", "tail"]
    assert world.sessions == 1 and not world.leases
    await _settled(world)


async def test_a_set_latch_is_final_and_an_unreadable_proof_gives_one_more(clock):
    """Fails when a set latch is asked again, when a proof that reached no decision or
    distrusted what it read refuses a call that has time for another, or when a call
    takes a third proof."""
    world = TimedWorld(enabled=True, visible=True)
    assert await asyncio.gather(*(_at(0, world) for _ in range(4))) == [True] * 4
    assert world.sessions == 1

    class Failing(TimedWorld):
        failures = 1
        error: Exception = TimeoutError("private timeout")

        async def query_one(self, sql, params=None):
            if sql == store._HEAD and self.sessions <= self.failures:
                await asyncio.sleep(self.seconds)
                raise self.error
            return await super().query_one(sql, params)

    world = Failing()
    assert await asyncio.gather(*(_at(0, world) for _ in range(4))) == [False] * 4
    assert world.sessions == 2 and world.counts["barrier"] == 1

    world = Failing()
    world.error = RuntimeError("private backend detail")
    assert await _at(0, world) is False
    assert world.sessions == 2

    for error, refusal in (
        (TimeoutError("private timeout"), store.LatchUnreadable),
        (RuntimeError("private backend detail"), store.LatchUnavailable),
    ):
        world = Failing()
        world.failures, world.error = 5, error
        assert await asyncio.gather(*(_at(0, world) for _ in range(4))) == [refusal] * 4
        assert world.sessions == 2 and not world.counts["barrier"]

    # A call whose first proof used its five seconds has no time for another.
    world = Failing(4.9)
    world.failures = 5
    began = clock.monotonic()
    assert await _at(0, world) is store.LatchUnreadable
    assert clock.monotonic() - began == pytest.approx(5.0)
    assert world.sessions == 2
    # The second proof ends on its own, inside its own five seconds.
    await asyncio.sleep(5)
    await _settled(world)


async def test_a_cancelled_member_neither_cancels_the_proof_nor_leaks_a_slot(clock):
    """Fails when a call that stops waiting cancels the proof the others wait for, when
    its slot or its group is kept, or when a group nobody waits in still runs a proof."""
    world = TimedWorld()
    world.hold = asyncio.Event()
    leaving = asyncio.create_task(_at(0, world))
    staying = [asyncio.create_task(_at(0, world)) for _ in range(2)]
    await world.held.wait()
    leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving
    world.hold.set()
    assert await asyncio.gather(*staying) == [False] * 2
    assert world.sessions == 1
    await _settled(world)

    # Every slot is held by a proof: the next call waits in a group that has not started.
    world = TimedWorld()
    world.hold = asyncio.Event()
    running = []
    for _ in range(PROOF_SLOTS):
        running.append(asyncio.create_task(_at(0, world)))
        world.held.clear()
        await world.held.wait()
    waiting = asyncio.create_task(_at(0, world))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(world.proof_tasks) == PROOF_SLOTS + 1 and "enabled" in world.proof_waiting
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    world.hold.set()
    assert await asyncio.gather(*running) == [False] * PROOF_SLOTS
    # The group it left ran no proof and took no slot.
    assert world.counts["head"] == PROOF_SLOTS
    await _settled(world)

    # The only call of a running proof leaves: the proof ends on its own and answers nobody.
    world = TimedWorld()
    world.hold = asyncio.Event()
    alone = asyncio.create_task(_at(0, world))
    await world.held.wait()
    alone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await alone
    late = asyncio.create_task(_at(0, world))
    world.hold.set()
    assert await late is False
    # The later call got a proof of its own, not the answer of the one that was running.
    assert world.sessions == 2 and world.counts["barrier"] == 2
    await _settled(world)


async def test_a_cancelled_proof_task_answers_503_to_its_members(clock, caplog):
    """Fails when a proof task that ends without a decision admits a call, leaves it
    waiting for its own deadline, answers the 409 of a set latch, or keeps a slot."""
    world = TimedWorld()
    world.hold = asyncio.Event()
    calls = [asyncio.create_task(_at(0, world)) for _ in range(3)]
    await world.held.wait()
    began = clock.monotonic()
    (proof,) = world.proof_tasks
    proof.cancel()
    assert await asyncio.gather(*calls) == [store.LatchUnreadable] * 3
    assert clock.monotonic() == began and world.sessions == 1
    await _settled(world)

    # A proof task that fails outside the proof's own refusals is lost the same way.
    class Lost(BaseException):
        pass

    class Broken(TimedWorld):
        async def query_one(self, sql, params=None):
            raise Lost("private detail")

    world = Broken()
    with caplog.at_level("WARNING", logger=store.__name__):
        answers = await asyncio.gather(*(_at(0, world) for _ in range(2)))
    assert answers == [store.LatchUnreadable] * 2 and world.sessions == 1
    lost = [record for record in caplog.records if record.msg.endswith("was lost: %s")]
    assert [record.getMessage() for record in lost] == ["Session protection proof was lost: Lost"]
    # Each of the five calls of this test logged its own refusal, and nothing else did.
    refused = [record for record in caplog.records if record not in lost]
    assert [record.args[1:3] for record in refused] == [("enabled.lost", "LatchUnreadable")] * 5
    assert "private detail" not in caplog.text
    await _settled(world)


async def test_a_proof_whose_session_reports_no_slot_is_refused(clock):
    """Fails when a proof runs without the report that starts its deadline and closes
    its group: it would have no time limit, and a call could join it after a statement."""

    class Silent(KeeperWorld):
        def report(self, stage, name):
            if name == "gate":
                super().report(stage, name)

    world = Silent()
    assert await _at(0, world) is store.LatchUnavailable
    assert world.calls == [] and world.sessions == 2
    await _settled(world)


class _Driver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.closed = False

    async def query(self, sql: str, **_kwargs: Any) -> Any:
        self.calls.append(sql)
        if self.release is not None:
            self.entered.set()
            await self.release.wait()
        raise AssertionError("no statement of this test is answered")

    async def close(self) -> None:
        self.closed = True

    def _force_close(self) -> None:
        self.closed = True


@pytest.fixture
def client(monkeypatch):
    connection = ch.CHClient()
    connection._client = _Driver()  # type: ignore[assignment]
    connection._connection_config = ch.connection_kwargs()
    channels: list[_Driver] = []
    connection.__dict__["channels"] = channels

    async def create(**_kwargs: Any) -> _Driver:
        driver = _Driver()
        driver.release = asyncio.Event()
        channels.append(driver)
        return driver

    monkeypatch.setattr(ch.clickhouse_connect, "get_async_client", create)
    return connection


@pytest.mark.parametrize("operation", [store.enabled, store.ensure])
async def test_an_analyst_identity_or_a_nested_session_is_refused_before_joining(
    client, operation, caplog
):
    """Fails when a call under an analyst identity, or inside a coordination session,
    starts or joins a proof: the proof's task carries no caller's context, so it would
    run as the service and admit what the client refuses today."""
    with caplog.at_level("WARNING", logger=store.__name__):
        with ch.as_analyst("analyst", "secret", {}):
            with pytest.raises(store.LatchUnavailable) as refused:
                await operation(ch=client)
        assert type(refused.value) is store.LatchUnavailable
        assert not client.proof_tasks and not client.proof_waiting and not client.channels

        async def nested():
            token = ch._coordination_session.set(
                ch._CoordinationSession(client, client.client, client.generation, "outer")
            )
            try:
                return await operation(ch=client)
            finally:
                ch._coordination_session.reset(token)

        with pytest.raises(store.LatchUnavailable) as refused:
            await nested()
        assert type(refused.value) is store.LatchUnavailable
    assert not client.proof_tasks and not client.proof_waiting and not client.channels
    assert client._proof_slots._value == PROOF_SLOTS
    assert [record.args[2] for record in caplog.records] == ["CoordinationSessionLost"] * 2
    assert "secret" not in caplog.text


async def test_disconnect_cancels_a_running_proof(client):
    """Fails when a proof outlives the client it runs on, when its calls wait out their
    deadline or are admitted, or when its slot or its channel is kept."""
    calls = [asyncio.create_task(_at(0, client)) for _ in range(3)]
    for _ in range(20):
        await asyncio.sleep(0)
    (channel,) = client.channels
    await channel.entered.wait()
    (proof,) = client.proof_tasks
    await client.disconnect()
    assert proof.cancelled() and channel.closed
    assert await asyncio.gather(*calls) == [store.LatchUnreadable] * 3
    assert not client.proof_tasks and not client.proof_waiting
    assert client._proof_slots._value == PROOF_SLOTS
    # A call on the disconnected client starts nothing.
    assert await _at(0, client) is store.LatchUnavailable
    assert not client.proof_tasks and len(client.channels) == 1


async def test_disconnect_forgets_the_kept_answer(client, monkeypatch):
    """Fails when an answer decided before a disconnect outlives it: `connect` may
    reach another server or database, which that answer says nothing about."""
    # A stopped clock: every call is inside the window.
    monkeypatch.setattr(store, "KEPT_SECONDS", WINDOW)
    monkeypatch.setattr(store, "monotonic", ManualClock(t=1000).monotonic)
    world = KeeperWorld()
    monkeypatch.setattr(client, "query_one", world.query_one)
    monkeypatch.setattr(client, "execute", world.execute)
    assert not await store.enabled(ch=client)
    assert not await store.enabled(ch=client)
    assert world.counts["head"] == 1 and len(client.channels) == 1
    await client.disconnect()
    # What `connect` does for this test: a driver, and sessions allowed again.
    client._client = _Driver()  # type: ignore[assignment]
    client._disconnecting = False
    assert not await store.enabled(ch=client)
    assert world.counts["head"] == 2 and len(client.channels) == 2


async def test_the_proof_task_carries_no_callers_traffic_class(clock):
    """Fails when the proof runs in a copy of the first caller's context: its statements
    would take that caller's traffic class, quota key, query tag and request id, for
    every call the proof answers."""
    seen = []

    class World(KeeperWorld):
        async def query_one(self, sql, params=None):
            seen.append(
                (
                    traffic_class_var.get(),
                    quota_key_var.get(),
                    request_id_var.get(),
                    current_query_tag(),
                    len(contextvars.copy_context()),
                )
            )
            return await super().query_one(sql, params)

    world = World()

    async def call():
        traffic_class_var.set(("bench", "header"))
        quota_key_var.set("org:caller")
        request_id_var.set("caller-request")
        with query_tag("knowledge.search caller-request"):
            answer = await store.enabled(ch=world)
            assert current_query_tag() == "knowledge.search caller-request"
        return answer

    assert await asyncio.gather(call(), call()) == [False, False]
    # The three reads of the one proof the two calls shared.
    assert world.sessions == 1 and len(seen) == 3
    # Only the proof's own tag is set in its context.
    assert set(seen) == {(("", ""), "", None, "knowledge.mirror.latch", 1)}
