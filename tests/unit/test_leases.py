"""Deployment-wide leases (`server.core.leases`) against a fake of the Keeper lock
table: the key, the wait, renewal and loss."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import leases
from server.core.errors import BackendUnavailableError
from tests.unit.claims_fake import FakeLockTable
from tests.unit.clock_fake import ManualClock


class _ScheduledLockTable(FakeLockTable):
    """Run real renewals while the test controls both clocks and each wake."""

    def __init__(self) -> None:
        super().__init__()
        self.clock = ManualClock(t=1000.0)
        self.sleeps: asyncio.Queue[tuple[float, asyncio.Future[None]]] = asyncio.Queue()
        self.pending: tuple[float, asyncio.Future[None]] | None = None

    def now(self) -> float:
        return self.clock.monotonic() + self.offset

    async def sleep(self, delay: float) -> None:
        wake = asyncio.get_running_loop().create_future()
        self.sleeps.put_nowait((delay, wake))
        await wake

    async def wake(self, *, elapsed: float | None = None) -> None:
        delay, wake = self.pending or await self.sleeps.get()
        self.pending = None
        self.clock.advance(delay if elapsed is None else elapsed)
        wake.set_result(None)

    async def renew_once(self) -> None:
        before = self.sql.count(leases.LOCK_RENEW)
        await self.wake()
        # The next sleep starts only after the real renewal and ownership read finish.
        self.pending = await self.sleeps.get()
        assert self.sql.count(leases.LOCK_RENEW) == before + 1


@pytest.fixture
def scheduled_lock_table(monkeypatch: Any) -> _ScheduledLockTable:
    ch = _ScheduledLockTable()

    class LeaseAsyncio:
        sleep = staticmethod(ch.sleep)

        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

    # Patch module bindings, never the event loop's shared time or asyncio modules.
    monkeypatch.setattr(leases, "time", SimpleNamespace(monotonic=ch.clock.monotonic))
    monkeypatch.setattr(leases, "asyncio", LeaseAsyncio())
    return ch


def _inserts(ch: FakeLockTable) -> list[str]:
    return [s for s in ch.sql if s.startswith("INSERT")]


async def test_a_lease_is_one_key_taken_and_released() -> None:
    ch = FakeLockTable()
    lease = await leases.take("job", ttl_s=60, ch=ch)
    assert lease is not None and lease.held and ch.holder("job") == lease.holder
    await lease.release()
    assert ch.keys == {}


async def test_a_lease_left_to_expire_keeps_its_key_after_its_block() -> None:
    """A holder that cannot tell whether its last write lands stops renewing
    and leaves the key to its TTL: leaving the block deletes nothing."""
    ch = FakeLockTable()
    lease = await leases.take("job", ttl_s=60, ch=ch)
    assert lease is not None
    async with lease.renewed():
        lease.let_expire()
    assert ch.holder("job") == lease.holder


async def test_leases_held_together_are_taken_in_order_and_kept_past_a_raise() -> None:
    """Of two holders that share names, neither waits for one the other holds while
    holding one it waits for. A block that raises may have sent a statement that still
    lands, so its keys stay until their TTL."""
    ch = FakeLockTable()
    async with leases.cluster_leases(["b", "a"], ttl_s=60, ch=ch) as held:
        assert [lease.name for lease in held] == ["a", "b"]
        assert ch.keys.keys() == {"a", "b"}
    assert ch.keys == {}
    with pytest.raises(TimeoutError):
        async with leases.cluster_leases(["b", "a"], ttl_s=60, ch=ch) as held:
            raise TimeoutError
    assert {n: ch.holder(n) for n in ch.keys} == {lease.name: lease.holder for lease in held}
    # one name busy past the wait: LeaseBusy names it, and the one taken first is let go
    ch = FakeLockTable()
    ch.seed("b", "other")
    with pytest.raises(leases.LeaseBusy) as busy:
        async with leases.cluster_leases(["b", "a"], ttl_s=60, ch=ch):
            pass
    assert (busy.value.name, busy.value.holder) == ("b", "other")
    assert ch.keys.keys() == {"b"}


async def test_a_held_key_is_read_not_inserted_against() -> None:
    """An INSERT of a held key is a KEEPER_EXCEPTION in the server's log, every poll."""
    ch = FakeLockTable()
    ch.seed("job", "other")
    assert await leases.take("job", ttl_s=60, wait_s=0.3, poll_s=0.05, ch=ch) is None
    assert _inserts(ch) == [] and len(ch.sql) > 2
    assert ch.holder("job") == "other"


async def test_a_name_expected_free_is_inserted_without_a_read() -> None:
    ch = FakeLockTable()
    lease = await leases.take("idem:k", ttl_s=60, ch=ch, expect_free=True)
    assert lease is not None
    assert [s for s in ch.sql if "FROM loom._migration_lock" in s] == []
    ch.sql.clear()
    assert await leases.take("idem:k", ttl_s=60, ch=ch, expect_free=True) is None
    assert ch.sql[0].startswith("INSERT") and "FROM loom._migration_lock" in ch.sql[1]


async def test_a_stale_key_that_names_me_is_renewed_before_it_counts_as_mine() -> None:
    """Another process could take over a stale key at once: it is renewed back first."""
    ch = FakeLockTable()
    ch.seed("job", "me", stale=True)
    lease = await leases.take("job", ttl_s=60, ch=ch, holder="me")
    assert lease is not None
    assert any(" UPDATE renewed_at = " in s for s in ch.sql)
    assert not ch._stale(ch.keys["job"])


async def test_holding_yields_whether_the_claim_is_mine_and_releases_it() -> None:
    ch = FakeLockTable()
    async with leases.holding("x", ttl_s=5, ch=ch) as held:
        assert held and ch.holder("x") is not None
        async with leases.holding("x", ttl_s=5, ch=ch) as again:
            assert not again
    assert ch.keys == {}


async def test_an_expired_key_is_taken_over_unless_its_holder_may_still_run() -> None:
    ch = FakeLockTable()
    ch.seed("job", "crashed", stale=True)

    async def still_running(holder: str) -> bool:
        return False

    assert await leases.take("job", ttl_s=60, ch=ch, may_take_over=still_running) is None
    lease = await leases.take("job", ttl_s=60, ch=ch)
    assert lease is not None and ch.holder("job") == lease.holder


async def test_a_busy_take_names_the_taker_that_won_the_takeover_race() -> None:
    """Two takers race for an expired key: the one that loses names the winner, not the
    holder whose key expired."""

    class Raced(FakeLockTable):
        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
            if " UPDATE holder = " in sql and params is not None:  # the other takeover lands first
                self.keys[params["name"]] = {"holder": "winner", "renewed": self.now(), "ttl": 60}
            await super().execute(sql, params, **kw)

    ch = Raced()
    ch.seed("job", "crashed", stale=True)
    with pytest.raises(leases.LeaseBusy) as busy:
        await leases.take("job", ttl_s=60, ch=ch, raise_busy=True)
    assert busy.value.holder == "winner" and ch.holder("job") == "winner"


async def test_an_attempt_that_finds_the_key_released_after_its_insert_names_no_holder() -> None:
    """A key held at one attempt; at the next, another taker's insert lands before this
    one's and is released before its read. That attempt names no holder, not the one the
    earlier attempt read."""

    class Released(FakeLockTable):
        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
            if sql.startswith("INSERT INTO loom._migration_lock"):
                self.sql.append(sql)  # another taker's key, released before the read
                raise RuntimeError(
                    "Code: 999. Transaction failed (Node exists). (KEEPER_EXCEPTION)"
                )
            await super().execute(sql, params, **kw)

    ch = Released()
    ch.seed("job", "other")
    lease = leases.Lease("job", ttl_s=60, ch=ch)
    assert not await lease.attempt() and lease.blocker == "other"
    ch.keys.clear()  # "other" lets go
    assert not await lease.attempt() and lease.blocker is None
    assert _inserts(ch) != []  # the second attempt inserted, then read the key gone


async def test_a_wait_takes_the_lease_once_its_holder_releases() -> None:
    ch = FakeLockTable()
    ch.seed("job", "other")
    asyncio.get_running_loop().call_later(0.2, ch.keys.clear)
    lease = await leases.take("job", ttl_s=60, wait_s=3, poll_s=0.05, ch=ch)
    assert lease is not None and ch.holder("job") == lease.holder


async def test_no_attempt_starts_after_the_wait() -> None:
    ch = FakeLockTable()
    ch.seed("job", "other")
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await leases.take("job", ttl_s=60, wait_s=0.5, poll_s=0.2, ch=ch) is None
    assert loop.time() - started < 0.8
    reads = len(ch.sql)
    await asyncio.sleep(0.3)
    assert len(ch.sql) == reads


async def test_a_take_cancelled_after_its_insert_landed_releases_the_key() -> None:
    class SlowReply(FakeLockTable):
        def __init__(self) -> None:
            super().__init__()
            self.landed = asyncio.Event()

        async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
            await super().execute(sql, params, **kw)
            if sql.startswith("INSERT"):
                self.landed.set()
                await asyncio.sleep(5)

    ch = SlowReply()
    taking = asyncio.create_task(leases.take("job", ttl_s=60, ch=ch))
    await ch.landed.wait()
    assert ch.keys
    taking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await taking
    assert ch.keys == {}


async def test_a_block_cancelled_while_its_release_is_sent_still_gives_the_key_up() -> None:
    """A deadline that lands on the release (a refresh's link recheck cut at the end of
    its wait) must not leave the name held, unrenewed, until its TTL."""

    class SlowRelease(FakeLockTable):
        def __init__(self) -> None:
            super().__init__()
            self.sent = asyncio.Event()
            self.answer = asyncio.Event()

        async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
            if sql == leases.LOCK_RELEASE:
                self.sent.set()
                await self.answer.wait()
            await super().execute(sql, params, **kw)

    ch = SlowRelease()

    async def block() -> None:
        async with leases.cluster_lease("job", ttl_s=60, ch=ch):
            pass

    running = asyncio.create_task(block())
    await ch.sent.wait()
    assert ch.keys
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    ch.answer.set()
    await asyncio.gather(*leases._releases)
    assert ch.keys == {}


async def test_a_store_that_cannot_answer_is_unavailable_not_busy() -> None:
    ch = FakeLockTable()
    ch.down = True
    with pytest.raises(leases.LeaseUnavailable):
        await leases.take("job", ttl_s=60, ch=ch)
    assert issubclass(leases.LeaseUnavailable, BackendUnavailableError)
    assert not issubclass(leases.LeaseUnavailable, leases.LeaseBusy)


async def test_a_lease_is_renewed_while_its_block_runs(scheduled_lock_table) -> None:
    ch = scheduled_lock_table
    async with leases.cluster_lease("job", ttl_s=0.6, ch=ch) as lease:
        initial = dict(ch.keys["job"])
        ch.advance(0.4)
        for _ in range(8):
            await ch.renew_once()
        assert ch._stale(initial) and ch.keys["job"]["renewed"] > initial["renewed"]
        assert lease.held and not ch._stale(ch.keys["job"])
    assert ch.keys == {}


async def test_a_delayed_renewal_wake_still_cancels_the_block(scheduled_lock_table) -> None:
    ch = scheduled_lock_table
    with pytest.raises(leases.LeaseLost):
        async with leases.cluster_lease("job", ttl_s=0.6, ch=ch):
            await ch.wake(elapsed=0.31)
            await asyncio.Future()
    assert leases.LOCK_RENEW not in ch.sql and ch.keys == {}


async def test_a_lease_taken_over_cancels_its_block() -> None:
    ch = FakeLockTable()
    ran_on = False
    with pytest.raises(leases.LeaseLost):
        async with leases.cluster_lease("job", ttl_s=0.6, ch=ch):
            ch.keys["job"]["holder"] = "other"
            await asyncio.sleep(2)
            ran_on = True
    assert not ran_on and ch.holder("job") == "other"


async def test_a_lease_whose_renewals_fail_is_lost_at_half_its_ttl() -> None:
    ch = FakeLockTable()
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(leases.LeaseLost):
        async with leases.cluster_lease("job", ttl_s=0.6, ch=ch) as lease:
            ch.down = True
            await asyncio.sleep(2)
    # at half the TTL, before another process may take the key over (at the TTL)
    assert 0.25 <= loop.time() - started < 0.6 and not lease.held


async def test_a_renewal_that_recovers_before_half_the_ttl_keeps_the_lease() -> None:
    ch = FakeLockTable()
    async with leases.cluster_lease("job", ttl_s=1.2, ch=ch) as lease:
        ch.down = True  # the renewal at a sixth of the TTL fails
        await asyncio.sleep(0.25)
        ch.down = False  # the retry a twelfth later lands
        await asyncio.sleep(1.0)
        assert lease.held


async def test_a_pause_past_half_the_ttl_counts_as_lost_without_a_call() -> None:
    ch = FakeLockTable()
    lease = await leases.take("job", ttl_s=60, ch=ch)
    assert lease is not None and lease.held
    lease._renewed -= 31  # stopped (SIGSTOP, a VM pause) past the bound
    assert not lease.held


async def test_a_renewed_claim_outlives_its_ttl_until_released(scheduled_lock_table) -> None:
    ch = scheduled_lock_table
    lease = await leases.take("idem:k", ttl_s=0.6, renew=True, ch=ch)
    assert lease is not None
    initial = dict(ch.keys["idem:k"])
    ch.advance(0.4)
    for _ in range(8):
        await ch.renew_once()
    assert ch._stale(initial) and ch.keys["idem:k"]["renewed"] > initial["renewed"]
    assert lease.held and not ch._stale(ch.keys["idem:k"])
    await lease.release()
    assert ch.keys == {}


async def test_the_sweep_deletes_only_keys_long_past_their_expiry() -> None:
    ch = FakeLockTable()
    ch.seed("live", "a")
    ch.seed("dead", "b", ttl=60)
    ch.keys["dead"]["renewed"] -= 4000
    assert await leases.sweep_dead_keys(ch) == 2
    assert list(ch.keys) == ["live"]


async def test_the_keeper_sweep_worker_sweeps_on_the_leader(monkeypatch) -> None:
    from server.workers import keeper_sweep, registry

    ch = FakeLockTable()
    ch.seed("dead", "b")
    ch.keys["dead"]["renewed"] -= 4000
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert await keeper_sweep.run_pass() == 2 and ch.keys == {}
    assert "keeper_sweep" in {w.name for w in registry._WORKERS}


async def test_a_claim_whose_reply_came_after_its_ttl_never_opens_its_block() -> None:
    """The insert landed but its reply was held past the TTL; a successor took the
    expired key over and is inside its block. The late claimant's budget ran from
    when its attempt was sent, so it gets none: one block runs, not two."""

    class LateReply(FakeLockTable):
        first = True

        async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
            await super().execute(sql, params, **kw)
            if sql.startswith("INSERT") and self.first:
                self.first = False
                await asyncio.sleep(0.6)

    ch = LateReply()
    entered: list[str] = []

    async def claim(who: str, wait_s: float) -> None:
        async with leases.holding("signup:x", ttl_s=0.5, wait_s=wait_s, ch=ch) as held:
            assert held
            entered.append(who)
            await asyncio.sleep(0.05)

    late = asyncio.create_task(claim("late", 0))
    await asyncio.sleep(0.05)
    successor = asyncio.create_task(claim("successor", 2))
    with pytest.raises(leases.ClaimExpired):
        await late
    await successor
    assert entered == ["successor"]


async def test_one_renewal_that_hangs_is_retried_before_the_lease_counts_as_lost() -> None:
    """A renewal whose ClickHouse call hangs is cut short and retried, so one hung call
    well inside the window does not lose the lease."""

    class HangsOnce(FakeLockTable):
        def __init__(self) -> None:
            super().__init__()
            self.renewals = 0

        async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
            if sql == leases.LOCK_RENEW:
                self.renewals += 1
                if self.renewals == 1:
                    await asyncio.sleep(10)  # the first renewal's call never answers in time
            await super().execute(sql, params, **kw)

    ch = HangsOnce()
    lease = await leases.take("job", ttl_s=1.2, renew=True, ch=ch)
    assert lease is not None
    try:
        await asyncio.sleep(1.0)  # past half the TTL from the take
        # the first hung and a later one was sent; held means one landed
        assert lease.held and ch.renewals >= 2
    finally:
        await lease.release()


async def test_renewals_that_all_hang_still_lose_the_lease_at_half_its_ttl() -> None:
    """Cutting each attempt short never stretches the window: a lease whose every
    renewal hangs is lost half the TTL after its last landed renewal."""

    class AlwaysHangs(FakeLockTable):
        async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
            if sql == leases.LOCK_RENEW:
                await asyncio.sleep(10)
            await super().execute(sql, params, **kw)

    ch = AlwaysHangs()
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(leases.LeaseLost):
        async with leases.cluster_lease("job", ttl_s=0.6, ch=ch):
            await asyncio.sleep(2)
    # at half the TTL, before another process may take the key over (at the TTL)
    assert 0.25 <= loop.time() - started < 0.6


async def test_a_waiting_take_reports_each_new_holder_once() -> None:
    """One report per holder a take waits on, the hand-on from one to the next included."""
    ch = FakeLockTable()
    ch.seed("job", "first")
    seen: list[str] = []
    reads = 0
    real_query_one = ch.query_one

    async def query_one(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        nonlocal reads
        reads += 1
        if reads == 3:  # the first holder hands the key on
            ch.seed("job", "second")
        return await real_query_one(sql, params, **kw)

    ch.query_one = query_one  # type: ignore[method-assign]
    lease = await leases.take(
        "job", ttl_s=60, ch=ch, wait_s=0.6, poll_s=0.05, poll_max_s=0.05, on_wait=seen.append
    )
    assert lease is None and seen == ["first", "second"]


async def test_a_take_reports_the_holder_its_only_attempt_finds() -> None:
    ch = FakeLockTable()
    seen: list[str] = []
    lease = await leases.take("job", ttl_s=60, ch=ch, wait_s=1, on_wait=seen.append)
    assert lease is not None
    await lease.release()
    ch.seed("job", "other")
    assert seen == []  # it won at once
    assert await leases.take("job", ttl_s=60, ch=ch, wait_s=0, on_wait=seen.append) is None
    assert seen == ["other"]


class _Pauses:
    """`leases`' clock and sleep: each sleep is recorded and moves the clock on."""

    def __init__(self, monkeypatch: Any) -> None:
        self.t = 0.0
        self.pauses: list[float] = []

        async def sleep(seconds: float) -> None:
            self.pauses.append(seconds)
            self.t += seconds

        class LeaseAsyncio:
            def __getattr__(self, name: str) -> Any:
                return sleep if name == "sleep" else getattr(asyncio, name)

        monkeypatch.setattr(leases, "time", SimpleNamespace(monotonic=lambda: self.t))
        monkeypatch.setattr(leases, "asyncio", LeaseAsyncio())


async def test_take_jitter_pauses_in_upper_half(monkeypatch: Any) -> None:
    """Fails when a jittered wait pauses outside the upper half of the pause it would
    take unjittered, or takes exactly that pause every time: contenders that started
    together would poll in step."""
    import random

    clock = _Pauses(monkeypatch)
    monkeypatch.setattr(leases, "random", random.Random(7))
    ch = FakeLockTable()
    ch.seed("job", "other-holder")
    lease = await leases.take(
        "job", ttl_s=60, wait_s=1.0, poll_s=0.1, poll_max_s=0.4, jitter=True, ch=ch
    )
    assert lease is None and len(clock.pauses) > 3
    t, poll = 0.0, 0.1
    for pause in clock.pauses:
        nominal = min(poll, 1.0 - t)
        assert nominal / 2 <= pause <= nominal
        t, poll = t + pause, min(poll * 1.5, 0.4)
    assert any(p < min(0.1 * 1.5**i, 0.4) for i, p in enumerate(clock.pauses))


def _wave_inserts(ch: FakeLockTable) -> int:
    return sum(s == leases.LOCK_INSERT_WAVE for s in ch.sql)


async def test_holding_all_takes_names_sorted_in_waves_and_releases_them() -> None:
    ch = FakeLockTable()
    names = [f"n{i:03d}" for i in range(5)]
    async with leases.holding_all(names[::-1] + names[:2], ttl_s=60, wave_max=2, ch=ch) as held:
        assert held and sorted(ch.keys) == names
    assert ch.keys == {}
    assert _wave_inserts(ch) == 2  # n000-n001, n002-n003; n004 alone is a single take


async def test_holding_all_takes_stale_wave_key_by_key() -> None:
    """A wave with a stale key is taken key by key, in order, which takes it over."""
    ch = FakeLockTable()
    ch.seed("b", "dead-holder", stale=True)
    async with leases.holding_all(["c", "a", "b"], ttl_s=60, ch=ch) as held:
        assert held and sorted(ch.keys) == ["a", "b", "c"] and ch.holder("b") != "dead-holder"
        assert _wave_inserts(ch) == 0
        inserted = [s for s in ch.sql if s in (leases.LOCK_INSERT, leases.LOCK_TAKEOVER)]
        assert inserted == [leases.LOCK_INSERT, leases.LOCK_TAKEOVER, leases.LOCK_INSERT]
    assert ch.keys == {}


async def test_holding_all_waits_on_busy_wave() -> None:
    ch = FakeLockTable()
    ch.seed("b", "other-holder")

    async def other_releases() -> None:
        await asyncio.sleep(0.05)
        del ch.keys["b"]

    releasing = asyncio.create_task(other_releases())
    async with leases.holding_all(["a", "b"], ttl_s=60, wait_s=2, poll_s=0.01, ch=ch) as held:
        assert held and sorted(ch.keys) == ["a", "b"] and ch.holder("b") != "other-holder"
    await releasing
    assert ch.keys == {}


async def test_holding_all_times_out_and_releases() -> None:
    """A later wave busy past the wait: none is held, and the waves taken are released."""
    ch = FakeLockTable()
    ch.seed("d", "other-holder")
    entered = False
    async with leases.holding_all(
        ["a", "b", "c", "d"], ttl_s=60, wait_s=0.1, poll_s=0.01, wave_max=2, ch=ch
    ) as held:
        entered = held
    assert not entered
    assert ch.keys.keys() == {"d"} and ch.holder("d") == "other-holder"


async def test_holding_all_block_deadline_from_earliest_wave() -> None:
    """The block ends `_WORK_SHARE` of the TTL after the first wave was taken, however
    long a later wave waited: the first wave's keys expire first."""
    ch = FakeLockTable()
    ch.seed("c", "other-holder")

    async def other_releases() -> None:
        await asyncio.sleep(0.3)
        del ch.keys["c"]

    releasing = asyncio.create_task(other_releases())
    with pytest.raises(leases.ClaimExpired):
        async with leases.holding_all(
            ["a", "b", "c"], ttl_s=1.0, wait_s=2, poll_s=0.01, wave_max=2, ch=ch
        ) as held:
            assert held
            await asyncio.sleep(0.2)  # 0.5 s after the first wave, 0.2 s after the last
    await releasing
    assert ch.keys == {}


async def test_holding_all_of_no_names_holds_nothing() -> None:
    ch = FakeLockTable()
    async with leases.holding_all([], ttl_s=60, ch=ch) as held:
        assert held
    assert ch.sql == []


async def test_held_reads_live_then_left_to_expire_then_stale_with_no_overlap() -> None:
    """A held name is live, then left to expire once idle past its holder's block deadline
    plus the margin, then stale past its TTL: never left to expire and stale at once, so
    a deletion takes a stale name over instead of waiting for an expiry already past."""
    rows = {
        "live": {"stale": 0, "idle_ms": 1_000, "left_ms": 140_000, "ttl_s": 141},
        "left": {"stale": 0, "idle_ms": 70_000, "left_ms": 71_000, "ttl_s": 141},
        "stale": {"stale": 1, "idle_ms": 150_000, "left_ms": -9_000, "ttl_s": 141},
    }

    class Store:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert sql == leases.LOCK_HELD
            return [{"name": name, **rows[name]} for name in params["names"]]

    held = await leases._held(leases._Keys(Store()), ["live", "left", "stale"])
    assert held == {
        "live": leases.Held(stale=False, expiring=False, left_s=140.0),
        "left": leases.Held(stale=False, expiring=True, left_s=71.0),
        "stale": leases.Held(stale=True, expiring=False, left_s=0.0),
    }
    assert [held[name].live for name in rows] == [True, False, False]


async def test_held_answers_lease_unavailable_when_the_store_does_not() -> None:
    class Down:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            raise RuntimeError("connection refused")

    with pytest.raises(leases.LeaseUnavailable):
        await leases._held(leases._Keys(Down()), ["a"])


class _BlockingKeeper:
    """The synchronous client the renewal thread sends from, over the same table.
    `slow_s` makes the next renewal take that long, and `inflight` counts the renewals
    being sent now — the shape a release must not race."""

    def __init__(self, table: FakeLockTable) -> None:
        self.table = table
        self.refuse = False
        self.renewals = 0
        self.slow_s = 0.0
        self.inflight = 0

    def command(self, sql: str, parameters: dict[str, Any]) -> None:
        assert sql == leases.LOCK_RENEW
        if self.refuse:
            raise RuntimeError("Code: 999. Coordination error: connection loss (KEEPER_EXCEPTION)")
        self.inflight += 1
        try:
            if self.slow_s:
                time.sleep(self.slow_s)  # the renewal thread's own client blocks here
                self.slow_s = 0.0
            key = self.table.keys.get(parameters["name"])
            if key and key["holder"] == parameters["me"]:
                key["renewed"] = self.table.now()
                self.renewals += 1
        finally:
            self.inflight -= 1

    def query(self, sql: str, parameters: dict[str, Any]) -> Any:
        key = self.table.keys.get(parameters["name"])
        row = [] if key is None else [(key["holder"], None, key["ttl"], self.table._stale(key))]
        return SimpleNamespace(result_rows=row)

    def close(self) -> None:
        pass


@pytest.fixture
def keeper(monkeypatch: Any) -> Iterator[_BlockingKeeper]:
    """The default client is the fake table; the renewal thread's is `_BlockingKeeper`."""
    table = FakeLockTable()
    blocking = _BlockingKeeper(table)
    monkeypatch.setattr("server.core.ch.get_client", lambda: table)
    monkeypatch.setattr("server.core.schema.migrate.client", lambda **kw: blocking)
    yield blocking


async def test_an_event_loop_stalled_past_half_the_ttl_does_not_cancel_the_holder(
    keeper: _BlockingKeeper,
) -> None:
    """A process stall holds every renewal the loop would send past half the TTL while
    Keeper accepts them: the renewals sent from a thread of their own keep the lease,
    so the holder is not cancelled."""
    async with leases.cluster_lease("job", ttl_s=0.6) as lease:
        await asyncio.sleep(0.05)
        time.sleep(0.5)  # noqa: ASYNC251 — the loop is held past half the TTL
        await asyncio.sleep(0.1)
        assert lease.held and not lease.lost
    assert keeper.renewals >= 2
    assert keeper.table.keys == {}


async def test_leases_held_together_survive_a_stalled_event_loop(
    keeper: _BlockingKeeper,
) -> None:
    async with leases.cluster_leases(["a", "b"], ttl_s=0.6) as held:
        await asyncio.sleep(0.05)
        time.sleep(0.5)  # noqa: ASYNC251 — the loop is held past half the TTL
        await asyncio.sleep(0.1)
        assert all(lease.held for lease in held)
    assert keeper.table.keys == {}


async def test_a_stalled_loop_with_renewals_refused_still_loses_the_lease(
    keeper: _BlockingKeeper,
) -> None:
    """Keeper refusing the renewals is a lost lease whatever sends them."""
    keeper.refuse = True
    keeper.table.down = False
    with pytest.raises(leases.LeaseLost):
        async with leases.cluster_lease("job", ttl_s=0.6):
            await asyncio.sleep(0.05)
            keeper.table.down = True
            time.sleep(0.5)  # noqa: ASYNC251 — the loop is held past half the TTL
            await asyncio.sleep(1)


async def test_a_renewal_that_loses_the_keeper_race_is_not_held_against_the_holder(
    keeper: _BlockingKeeper, caplog: pytest.LogCaptureFixture
) -> None:
    """The renewal thread is the lease's only sender while it runs, so no second write
    contends for the key's version: the event loop's own renewal would lose that
    compare-and-set and be logged as a failure of the holder."""
    execute = keeper.table.execute

    async def execute_losing_the_race(sql: str, params: Any = None, **kw: Any) -> None:
        if sql == leases.LOCK_RENEW:
            raise RuntimeError("Code: 999. Transaction failed (Bad version). (KEEPER_EXCEPTION)")
        await execute(sql, params, **kw)

    keeper.table.execute = execute_losing_the_race  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        async with leases.cluster_lease("job", ttl_s=0.6) as lease:
            await asyncio.sleep(0.9)  # past half the TTL: only the thread's renewals hold it
            assert lease.held and not lease.lost
    assert keeper.renewals >= 3
    assert not [r for r in caplog.records if "renewal failed" in r.getMessage()]


async def test_a_key_taken_by_another_holder_loses_the_lease_at_the_deadline(
    keeper: _BlockingKeeper,
) -> None:
    with pytest.raises(leases.LeaseLost):
        async with leases.cluster_lease("job", ttl_s=0.6):
            keeper.table.keys["job"]["holder"] = "other"
            await asyncio.sleep(2)


async def test_a_client_without_a_blocking_twin_keeps_loop_renewal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit client whose kind has no blocking twin stays on the event loop."""
    ch = FakeLockTable()

    def no_thread_client(**_: Any) -> Any:
        raise AssertionError("a client without a blocking twin built a thread client")

    monkeypatch.setattr("server.core.schema.migrate.client", no_thread_client)
    async with leases.cluster_lease("job", ttl_s=0.6, ch=ch) as lease:
        assert not lease._on_thread
        await asyncio.sleep(0.45)  # past half the TTL: the loop's own renewals hold it
        assert lease.held and not lease.lost
    assert ch.keys == {}
    assert ch.sql.count(leases.LOCK_RENEW) >= 2


async def test_a_hung_renewal_of_one_lease_does_not_hold_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each threaded lease has its own renewal thread and client: one hung renewal does
    not head-of-line-block another lease past its deadline."""
    table = FakeLockTable()
    hang = threading.Event()
    clients: list[Any] = []
    timeouts: list[int] = []

    class Blocking:
        def __init__(self) -> None:
            self.renewals = 0
            self.closed = False

        def command(self, sql: str, parameters: dict[str, Any]) -> None:
            assert sql == leases.LOCK_RENEW
            if parameters["name"] == "long" and not hang.is_set():
                hang.wait(5)
            key = table.keys.get(parameters["name"])
            if key and key["holder"] == parameters["me"]:
                key["renewed"] = table.now()
                self.renewals += 1

        def query(self, sql: str, parameters: dict[str, Any]) -> Any:
            key = table.keys.get(parameters["name"])
            row = [] if key is None else [(key["holder"], None, key["ttl"], table._stale(key))]
            return SimpleNamespace(result_rows=row)

        def close(self) -> None:
            self.closed = True

    def make_client(**kw: Any) -> Blocking:
        timeouts.append(kw["receive_timeout_s"])
        blocking = Blocking()
        clients.append(blocking)
        return blocking

    monkeypatch.setattr("server.core.ch.get_client", lambda: table)
    monkeypatch.setattr("server.core.schema.migrate.client", make_client)
    long = await leases.take("long", ttl_s=0.6)
    short = await leases.take("short", ttl_s=0.6)
    assert long is not None and short is not None
    long.keep_renewed()
    short.keep_renewed()
    await asyncio.sleep(0.45)  # past half the TTL of both
    assert short.held and not short.lost
    await short.release()
    hang.set()
    await long.release()
    for _ in range(100):
        if all(client.closed for client in clients) and len(clients) == 2:
            break
        await asyncio.sleep(0.01)
    assert len(clients) == 2 and len(set(map(id, clients))) == 2
    assert timeouts == [1, 1] and all(client.closed for client in clients)
    assert any(client.renewals for client in clients)


@pytest.mark.parametrize(("ttl_s", "timeout_s"), [(30.0, 2), (900.0, 75), (0.6, 1)])
def test_each_lease_times_its_renewal_client_from_its_own_ttl(ttl_s: float, timeout_s: int) -> None:
    assert leases._renewal_timeout_s(ttl_s) == timeout_s


async def _wait_for_renewals(keeper: _BlockingKeeper, at_least: int = 1) -> None:
    """Bounded wait until the renewal thread has landed `at_least` renewals: a fixed
    sleep would read zero renewals on a loaded runner and leave its thread running."""
    for _ in range(200):
        if keeper.renewals >= at_least:
            return
        await asyncio.sleep(0.01)
    assert keeper.renewals >= at_least


def _renewal_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "lease-renewals" and t.is_alive()]


async def test_release_stops_the_renewal_thread_and_sends_no_more_renewals(
    keeper: _BlockingKeeper,
) -> None:
    lease = await leases.take("job", ttl_s=0.6)
    assert lease is not None
    try:
        before = set(_renewal_threads())
        lease.keep_renewed()
        started = set(_renewal_threads()) - before
        assert len(started) == 1  # this test's own thread, kept renewed on it
        await _wait_for_renewals(keeper)
        await lease.release()
        after = keeper.renewals
        await asyncio.sleep(0.3)
        assert keeper.renewals == after
        assert lease not in leases._thread_renewals._held
        assert not [t for t in _renewal_threads() if t in started]
    finally:
        await lease.release()


async def test_let_expire_stops_the_renewal_thread_and_sends_no_more_renewals(
    keeper: _BlockingKeeper,
) -> None:
    lease = await leases.take("job", ttl_s=0.6)
    assert lease is not None
    try:
        before = set(_renewal_threads())
        lease.keep_renewed()
        started = set(_renewal_threads()) - before
        assert len(started) == 1  # this test's own thread, kept renewed on it
        await _wait_for_renewals(keeper)
        lease.let_expire()
        after = keeper.renewals
        await asyncio.sleep(0.3)
        assert keeper.renewals == after
        assert lease not in leases._thread_renewals._held
        assert not [t for t in _renewal_threads() if t in started]
    finally:
        await lease.release()


async def test_release_waits_for_the_renewal_in_flight_before_it_deletes(
    keeper: _BlockingKeeper,
) -> None:
    """`release` must not send LOCK_RELEASE while LOCK_RENEW is still being sent: under
    strict KeeperMap mode the version conflict can fail the delete and leave the key
    held until its TTL after the caller already left `cluster_lease`."""
    lease = await leases.take("job", ttl_s=0.6)
    assert lease is not None
    table = keeper.table
    release_inflight: list[int] = []
    real_execute = table.execute

    async def execute_while_renewing(sql: str, params: Any = None, **kw: Any) -> None:
        if sql == leases.LOCK_RELEASE:
            release_inflight.append(keeper.inflight)
        await real_execute(sql, params, **kw)

    table.execute = execute_while_renewing  # type: ignore[method-assign]
    try:
        lease.keep_renewed()
        await _wait_for_renewals(keeper)
        keeper.slow_s = 0.3  # the next renewal is being sent for 0.3 s
        for _ in range(100):
            if keeper.inflight:
                break
            await asyncio.sleep(0.01)
        assert keeper.inflight == 1
        await asyncio.wait_for(lease.release(), 5)
        assert release_inflight == [0]  # the delete never raced the renewal
        assert table.keys == {}
    finally:
        table.execute = real_execute  # type: ignore[method-assign]
        await lease.release()


async def test_a_hung_renewal_loses_the_lease_without_holding_the_loop(
    keeper: _BlockingKeeper,
) -> None:
    """A renewal hung on a statement is the usual reason the deadline just fired: the
    discard that finds the lease lost must not `join` that thread on the event loop —
    the loop keeps running and the holder is cancelled at the deadline, not when the
    hang ends — while the release's delete still waits for the renewal in flight."""
    lease = await leases.take("job", ttl_s=0.6)
    assert lease is not None
    keeper.slow_s = 0.8  # the first renewal is being sent for 0.8 s: past half the TTL
    lost: list[bool] = []
    lease.keep_renewed(on_lost=lambda: lost.append(True))
    table = keeper.table
    release_inflight: list[int] = []
    real_execute = table.execute

    async def execute_while_renewing(sql: str, params: Any = None, **kw: Any) -> None:
        if sql == leases.LOCK_RELEASE:
            release_inflight.append(keeper.inflight)
        await real_execute(sql, params, **kw)

    table.execute = execute_while_renewing  # type: ignore[method-assign]
    gaps: list[float] = []

    async def heartbeat() -> None:
        while True:
            tick = time.monotonic()
            await asyncio.sleep(0.01)
            gaps.append(time.monotonic() - tick)

    beat = asyncio.create_task(heartbeat())
    started = time.monotonic()
    try:
        for _ in range(100):
            if keeper.inflight:
                break
            await asyncio.sleep(0.01)
        assert keeper.inflight == 1  # the renewal thread is hung on a statement
        for _ in range(500):
            if lost:
                break
            await asyncio.sleep(0.01)
        lost_after = time.monotonic() - started
        assert lost and lease.lost
        max_gap = max(gaps)
        # The hung renewal ends at 0.8 s while the deadline fired near half the TTL:
        # a loop held by the old on-loop join could not tick through that wait, and
        # the holder was cancelled only once that wait ended.
        assert max_gap < 0.15 and lost_after < 0.7
        await asyncio.wait_for(lease.release(), 5)
        assert release_inflight == [0]  # the delete never raced the renewal
        assert table.keys == {}
    finally:
        beat.cancel()
        table.execute = real_execute  # type: ignore[method-assign]
        await lease.release()


async def test_a_renewal_thread_that_fails_to_start_leaves_no_key_and_no_registration(
    keeper: _BlockingKeeper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`worker.start()` raising must unwind the registration, the monitor task and the
    acquired key: neither the context entry nor `take(renew=True)` may leave the key
    held or the lease registered with no renewal behind it."""

    def broken_start(self: leases._ThreadRenewal) -> None:
        raise RuntimeError("no thread")

    monkeypatch.setattr(leases._ThreadRenewal, "start", broken_start)
    with pytest.raises(RuntimeError, match="no thread"):
        async with leases.cluster_lease("job", ttl_s=0.6):
            pass
    assert keeper.table.keys == {}
    assert not leases._thread_renewals._held
    with pytest.raises(RuntimeError, match="no thread"):
        await leases.take("job", ttl_s=0.6, renew=True)
    assert keeper.table.keys == {}
    assert not leases._thread_renewals._held
