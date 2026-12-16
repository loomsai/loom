"""A memory deletion takes its scope's gate, then every stripe in one sorted order,
holding what it has while it waits for the rest (`leases.take_ordered` through
`lease_writes.fenced_many(gates=...)`).

Each test runs on a fake lock table and a fake clock: `asyncio.sleep` advances the clock
and records what it slept, and the table derives every column `LOCK_HELD` reads from a
key's `renewed` time and TTL on the same clock, as the server does."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core import lease_writes as writes
from server.core import leases
from server.memory.store import refusals
from tests.unit.claims_fake import (
    ClockedLockTable,
    FakeLockTable,
    FenceClock,
    statement_kind,
    use_fence_clock,
)

ORG = "o"
TTL = 141.7  # every deletion lease's TTL here: a pass's cap is 0.2 · TTL = 28.34 s
CAP = 0.2 * TTL
OTHER = ClockedLockTable.OTHER
KEY = "memory_insert/" + hashlib.sha256(b"k").hexdigest()
LEFT_TO_EXPIRE = (
    "another write in this scope may still land, so the deletion stopped this time;"
    " it is safe to retry once that write's hold expires"
)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FenceClock:
    return use_fence_clock(monkeypatch, ttl_s=TTL)


@pytest.fixture
def store(clock: FenceClock) -> ClockedLockTable:
    return ClockedLockTable(clock)


def _scope(kind: str, value: str) -> str:
    return refusals._scope(kind, ORG, value)


def _stripe(kind: str, value: str, n: int) -> str:
    return refusals._name(_scope(kind, value), n)


def _gate(kind: str, value: str) -> str:
    return refusals._gate(_scope(kind, value))


def _id(name: str) -> str:
    return writes.fence_id(name)


async def _drain(
    store: FakeLockTable,
    *,
    wait_s: float,
    kind: str = "namespace",
    value: str = "n",
    body: Callable[[Callable[[bool], None]], Awaitable[None]] | None = None,
) -> None:
    """An erasure's drain of a scope, as `erasure/store/refusals._drain` takes it."""
    fence = refusals.erasure_fence(ORG, kind, value)
    async with writes.fenced_many(
        list(fence.names), gates=fence.gates, ch=store, wait_s=wait_s
    ) as mark:
        if body is not None:
            await body(mark)


async def _forget(
    store: ClockedLockTable,
    *,
    user: str,
    ns: str = "n",
    wait_s: float = 60,
    body: Callable[[Callable[[bool], None]], Awaitable[None]] | None = None,
) -> None:
    """A forget of one row, as `write_fence.checked_write(refuse_values=True)` takes it."""
    fence = refusals.forget_fence([{"org": ORG, "namespace": ns, "user_id": user}])
    async with writes.fenced_many(
        sorted({KEY, *fence.names}),
        gates=fence.gates,
        slots=fence.slots,
        ch=store,
        wait_s=wait_s,
    ) as mark:
        if body is not None:
            await body(mark)


def _before(name: str) -> set[str]:
    """The names a namespace drain of `n` takes before `name`: its gate, then the stripes
    sorted before it."""
    stripes = refusals.erasure_fence(ORG, "namespace", "n").names
    return {_gate("namespace", "n"), *(s for s in stripes if s < name)}


@pytest.mark.asyncio
async def test_a_deletion_keeps_what_it_took_while_it_waits_in_order(clock, store) -> None:
    waited = _stripe("namespace", "n", 17)
    store.hold(waited, until=clock.t + 0.5)
    holding: list[set[str]] = []
    waiting = asyncio.Event()

    def at_statement(sql: str, params: dict[str, Any]) -> None:
        if "idle_ms" in sql and params["names"] == [waited] and not holding:
            holding.append(store.mine())
            waiting.set()

    store.on_statement = at_statement
    inside: list[set[str]] = []

    async def body(mark: Callable[[bool], None]) -> None:
        inside.append(store.mine())

    drain = asyncio.create_task(_drain(store, wait_s=60, body=body))
    await asyncio.wait(
        [drain, asyncio.create_task(waiting.wait())], return_when=asyncio.FIRST_COMPLETED
    )
    # Meanwhile a new write of the namespace defers to the drain's gate.
    write = refusals.fence_slots([{"org": ORG, "namespace": "n", "user_id": "u"}])
    with pytest.raises(writes.FenceUnavailableError) as refused:
        async with writes.fenced_many([], slots=write, ch=store):
            pytest.fail("a write was admitted while the drain held its gate")
    assert refused.value.fence == _id(_gate("namespace", "n"))
    await drain
    # While stripe 17 was held, the drain kept the gate and every stripe before it.
    assert holding == [_before(waited)]
    # The wave read that found it held is not repeated from it: it is then read alone.
    wave_reads = [p["names"] for _, sql, p in store.timeline if statement_kind(sql) == "held"]
    assert not [names for names in wave_reads if names[0] == waited and len(names) > 1]
    fence = refusals.erasure_fence(ORG, "namespace", "n")
    assert inside == [{*fence.gates, *fence.names}]
    assert store.keys == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["stripe", "gate"])
async def test_a_deletion_takes_over_a_stale_stripe_in_its_first_pass(
    clock, store, caplog, which
) -> None:
    stale = _stripe("namespace", "n", 5) if which == "stripe" else _gate("namespace", "n")
    store.hold(stale, idle_s=141 + 1)  # past its TTL
    caplog.set_level(logging.WARNING, logger="server.core.lease_writes")
    await _drain(store, wait_s=60)
    assert "takeover" in store.kinds(stale)
    assert clock.naps == [] and store.keys == {}
    assert "lease_writes:" not in caplog.text  # one pass, nothing to report


@pytest.mark.asyncio
async def test_a_deletion_meeting_a_stripe_left_to_expire_within_its_wait_releases_and_retakes(
    clock, store
) -> None:
    left = _stripe("namespace", "n", 5)
    store.hold(left, idle_s=140.7)  # left to expire, stale in 0.3 s
    held_while_asleep: list[set[str]] = []
    clock.on_sleep = lambda: held_while_asleep.append(store.mine())
    await _drain(store, wait_s=5)
    # The drain released everything, slept once until the stripe was stale, and took it
    # over in its second pass.
    assert held_while_asleep == [set()]
    assert len(clock.naps) == 1 and 0.4 <= clock.naps[0][1] <= 1.3
    assert store.kinds(left).count("takeover") == 1
    assert store.keys == {}


@pytest.mark.asyncio
async def test_a_deletion_meeting_a_stripe_left_to_expire_past_its_wait_fails_at_once(
    clock, store
) -> None:
    left = _stripe("namespace", "n", 5)
    store.hold(left, idle_s=66)  # 66 s > 0.4 · 141 + 5 s: left to expire, 75 s to go
    with pytest.raises(writes.FenceUnavailableError) as refused:
        await _drain(store, wait_s=60, body=lambda mark: pytest.fail("the drain ran"))
    error = refused.value
    assert (error.kind, error.fence) == ("left_to_expire", _id(left))
    assert str(error) == LEFT_TO_EXPIRE
    detail = error.to_detail()
    assert detail["retry_after_s"] == 60 and detail["outcome_unknown"] is False
    assert store.mine() == set() and clock.naps == []


@pytest.mark.asyncio
async def test_a_deletion_capped_with_wait_left_starts_a_new_pass(clock, store) -> None:
    started = clock.t
    waited = _stripe("namespace", "n", 5)
    gate = _gate("namespace", "n")
    store.hold(waited, until=started + 40)
    entered: list[float] = []

    async def body(mark: Callable[[bool], None]) -> None:
        entered.append(clock.t - store.keys[gate]["renewed"])

    await _drain(store, wait_s=60, body=body)
    # The first pass ended at its cap: it released every name it held, then took its gate
    # again, and its block kept at least 0.2 · TTL of its work time.
    gate_inserts = [
        t - started
        for t, sql, params in store.timeline
        if statement_kind(sql) == "insert_wave" and gate in params["names"]
    ]
    assert gate_inserts[0] == 0 and gate_inserts[1] == pytest.approx(CAP)
    released = {
        name
        for t, sql, params in store.timeline
        if statement_kind(sql) == "release_wave" and t - started == pytest.approx(CAP)
        for name in params["names"]
    }
    assert released == _before(waited)
    assert entered and entered[0] <= CAP
    assert clock.t - started >= 40 and store.keys == {}


@pytest.mark.asyncio
async def test_a_deletion_held_up_past_its_wait_releases_at_each_cap_and_answers_deadline(
    clock, store
) -> None:
    started = clock.t
    waited = _stripe("namespace", "n", 5)
    store.hold(waited)  # live throughout
    with pytest.raises(writes.FenceUnavailableError) as refused:
        await _drain(store, wait_s=60, body=lambda mark: pytest.fail("the drain ran"))
    assert (refused.value.kind, refused.value.fence) == ("admission_deadline", _id(waited))
    releases = sorted(
        {
            round(t - started, 6)
            for t, sql, _ in store.timeline
            if statement_kind(sql) == "release_wave"
        }
    )
    assert releases == [pytest.approx(CAP), pytest.approx(2 * CAP), pytest.approx(60)]
    assert store.mine() == set() and store.keys.keys() == {waited}


@pytest.mark.asyncio
@pytest.mark.parametrize("released", [False, True])
async def test_a_deletion_on_the_real_clocks_names_the_stripe_it_waited_for(
    caplog, released
) -> None:
    """Without the fake clock the event loop's time reaches the wait too: a deletion
    refused at its deadline, and one admitted after a wait, name the stripe it waited for."""
    store = FakeLockTable()
    waited = _stripe("namespace", "n", 5)
    store.seed(waited, OTHER, ttl=141)
    caplog.set_level(logging.WARNING, logger="server.core.lease_writes")

    async def release_soon() -> None:
        await asyncio.sleep(0.1)
        del store.keys[waited]

    with writes.counting_admission() as waits:
        if released:
            other = asyncio.create_task(release_soon())
            await _drain(store, wait_s=5)
            await other
        else:
            with pytest.raises(writes.FenceUnavailableError) as refused:
                await _drain(store, wait_s=0.3)
            assert (refused.value.kind, refused.value.fence) == ("admission_deadline", _id(waited))
            assert f"kind=admission_deadline fence={_id(waited)} " in caplog.text
    assert [fence for _, fence in waits] == [_id(waited)]
    assert store.keys.keys() == (set() if released else {waited})


@pytest.mark.asyncio
async def test_a_long_single_name_wait_polls_about_once_a_second(clock, store) -> None:
    started = clock.t
    waited = "lease-test/b"
    store.hold(waited, until=started + 10)
    taken = await leases.take_ordered(["lease-test/a", waited], ttl_s=141, wait_s=60, ch=store)
    assert [lease.name for lease in taken] == ["lease-test/a", waited]
    late = [seconds for at, seconds in clock.naps if at - started >= 2]
    assert late and min(late) >= 0.5
    last_8_s = [t for t, sql, params in store.timeline if waited in str(params) and t > started + 2]
    assert len(last_8_s) <= 20


@pytest.mark.asyncio
async def test_an_ordered_take_refuses_a_zero_wait(clock, store) -> None:
    with pytest.raises(ValueError, match="positive wait_s"):
        await leases.take_ordered(["lease-test/a"], ttl_s=141, wait_s=0, ch=store)
    fence = refusals.erasure_fence(ORG, "namespace", "n")
    with pytest.raises(ValueError, match="positive wait_s"):
        async with writes.fenced_many(list(fence.names), gates=fence.gates, ch=store):
            pytest.fail("the drain ran")
    assert store.statements == []


@pytest.mark.asyncio
async def test_an_ordered_take_whose_insert_races_pauses_and_stays_bounded(clock, store) -> None:
    store.refuse_inserts = 2  # "Node exists" twice: once for the wave, once for its first name
    names = ["lease-test/a", "lease-test/b", "lease-test/c"]
    taken = await leases.take_ordered(names, ttl_s=141, wait_s=5, ch=store)
    assert sorted(lease.name for lease in taken) == names
    assert len(store.statements) <= 10 and any(seconds > 0 for _, seconds in clock.naps)


@pytest.mark.asyncio
async def test_a_forget_takes_a_free_stripe_of_its_other_scopes_when_its_turn_comes(
    clock, store
) -> None:
    for n in range(31):  # every organization stripe but the last is held
        store.hold(_stripe("org", "", n))
    org_held: list[set[str]] = []

    async def body(mark: Callable[[bool], None]) -> None:
        org_held.append(store.mine() & set(refusals._stripes(_scope("org", ""))))

    await _forget(store, user="u", body=body)
    assert org_held == [{_stripe("org", "", 31)}] and clock.naps == []

    store.keys.clear()
    store.hold(_stripe("org", "", 7), idle_s=66)  # left to expire; the others free
    for _ in range(20):  # whichever free stripe it picks, it never waits for that one
        await _forget(store, user="u")
    assert clock.naps == [] and store.mine() == set()


@pytest.mark.asyncio
async def test_two_forgets_that_share_names_in_opposite_scopes_both_finish(clock, store) -> None:
    """A forget of user u1 takes its user's scope whole and one stripe of namespace n; a
    forget at user id '-' takes namespace n whole. Both hold what they took while they
    wait for the rest."""
    done: list[str] = []

    async def hold_a_while(mark: Callable[[bool], None]) -> None:
        await asyncio.sleep(0.2)

    async def forget(user: str) -> None:
        await _forget(store, user=user, body=hold_a_while)
        done.append(user)

    await asyncio.gather(*(forget(user) for user in ("u1", "-", "u1", "-")))
    assert sorted(done) == ["-", "-", "u1", "u1"] and store.keys == {}


def _user_after_org() -> str:
    """A user id whose scope's gate sorts after the organization's: a user erasure then
    takes the organization's gate first."""
    org = _gate("org", "")
    return next(u for u in (f"u{i}" for i in range(100)) if _gate("user_id", u) > org)


@pytest.mark.asyncio
async def test_a_forget_and_a_user_erasure_of_its_user_both_finish(clock, store) -> None:
    """The forget holds its user's gate and waits for an organization stripe; the erasure
    holds the organization's gate and waits for the user's. The forget's organization
    step does not defer to the erasure's gate, so neither waits on the other in a cycle."""
    user = _user_after_org()
    for n in range(32):  # every organization stripe held for a moment
        store.hold(_stripe("org", "", n), until=clock.t + 1)
    done: list[str] = []

    async def forget() -> None:
        await _forget(store, user=user)
        done.append("forget")

    async def erasure() -> None:
        await asyncio.sleep(0.1)  # after the forget took its user's gate
        await _drain(store, wait_s=60, kind="user_id", value=user)
        done.append("erasure")

    await asyncio.gather(forget(), erasure())
    assert done == ["forget", "erasure"] and store.keys == {}


@pytest.mark.asyncio
async def test_an_uncertain_forget_leaves_its_stripes_and_releases_its_gates(clock, store) -> None:
    async def uncertain(mark: Callable[[bool], None]) -> None:
        mark(True)

    await _forget(store, user="u", body=uncertain)
    fence = refusals.forget_fence([{"org": ORG, "namespace": "n", "user_id": "u"}])
    left = store.mine()
    # every stripe and key stays until its TTL; the gate guards no send and is released
    assert {KEY, *fence.names} <= left and not left & set(fence.gates)
    assert len(left & set(refusals._stripes(_scope("org", "")))) == 1
    assert len(left & set(refusals._stripes(_scope("namespace", "n")))) == 1


@pytest.mark.asyncio
async def test_one_of_each_defers_to_a_live_gate_and_takes_over_a_stale_fixed_name(
    clock, store
) -> None:
    group = refusals._group(_scope("org", ""))
    store.hold(group.gate)
    with pytest.raises(leases.Gated):
        await leases.take_one_of_each([group], ttl_s=141, ch=store)
    assert (
        len(await leases.take_one_of_each([group], ttl_s=141, ch=store, defer_to_gates=False)) == 1
    )

    store.keys.clear()
    store.hold(KEY)
    with pytest.raises(leases.LeaseBusy) as busy:
        await leases.take_one_of_each([group], ttl_s=141, fixed=[KEY], ch=store)
    assert busy.value.name == KEY
    store.hold(KEY, idle_s=142)  # past its TTL
    taken = await leases.take_one_of_each([group], ttl_s=141, fixed=[KEY], ch=store)
    assert taken is not None and KEY in {lease.name for lease in taken}
    assert store.kinds(KEY).count("takeover") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["one pass", "left to expire", "waited out", "capped"])
async def test_a_deletion_logs_its_refusal_and_its_restarts(clock, store, caplog, case) -> None:
    waited = _stripe("namespace", "n", 5)
    caplog.set_level(logging.WARNING, logger="server.core.lease_writes")
    if case == "one pass":
        await _drain(store, wait_s=60)
        assert "lease_writes:" not in caplog.text
        return
    if case == "waited out":
        store.hold(waited, idle_s=140.7)
        await _drain(store, wait_s=5)
        assert (
            "lease_writes: deletion waited again: passes=2 slept_s=" in caplog.text
            and f"restarts=left_to_expire:{_id(waited)}" in caplog.text
        )
        return
    store.hold(waited, idle_s=66 if case == "left to expire" else 0.0)
    with pytest.raises(writes.FenceUnavailableError):
        await _drain(store, wait_s=60)
    if case == "left to expire":
        assert (
            f"lease_writes: admission refused: kind=left_to_expire fence={_id(waited)} "
            in caplog.text
        )
        assert "side=delete passes=1 slept_s=0.00 restarts=none" in caplog.text
    else:
        assert (
            f"lease_writes: admission refused: kind=admission_deadline fence={_id(waited)} "
            "waited_s=60.00 side=delete passes=3 slept_s=0.00 "
            f"restarts=cap:{_id(waited)},cap:{_id(waited)}" in caplog.text
        )
