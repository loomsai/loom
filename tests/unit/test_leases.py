"""Deployment-wide leases (`server.core.leases`) against a fake of the Keeper lock
table: the key, the wait, renewal and loss."""

from __future__ import annotations

import asyncio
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
