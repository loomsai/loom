"""A memory write takes one free refusal stripe of each scope its rows are in, whatever
its row count, and none while a deletion holds the scope's gate
(`refusals.fence_slots` through `lease_writes.fenced_many(slots=...)`).

Each test runs on a fake lock table and a fake clock (`tests/unit/claims_fake.py`):
`asyncio.sleep` advances the clock and records what it slept, and the table derives every
column `LOCK_HELD` reads from a key's renewal time and TTL, as the server does."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest

from server.core import background, leases
from server.core import lease_writes as writes
from server.memory.app import after_write
from server.memory.store import refusals
from tests.unit.claims_fake import ClockedLockTable, FenceClock, statement_kind, use_fence_clock

ORG = "o"
TTL = 141.7
GATED = "a deletion in this scope holds its writes"
SETTLING = "a previous leased write is still settling"
NESTED = "a refusal fence block takes no other refusal admission"
# Another holder's keys keep a TTL of 141 s (`ClockedLockTable.hold`): idle past its block
# deadline (0.4 of it) plus the 5 s margin, such a gate was left by a deletion that died.
LEFT_BY_A_DEAD_HOLDER_S = 0.4 * 141 + 5.1


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FenceClock:
    return use_fence_clock(monkeypatch, ttl_s=TTL)


@pytest.fixture
def store(clock: FenceClock) -> ClockedLockTable:
    return ClockedLockTable(clock)


def _rows(ns: str, n: int, *, org: str = ORG, prefix: str = "k") -> list[dict[str, Any]]:
    """`n` rows of one namespace at user id '-', each of its own key."""
    return [
        {
            "org": org,
            "namespace": ns,
            "agent": "agent",
            "user_id": "-",
            "session_id": "-",
            "memory_key": f"{prefix}{i}",
        }
        for i in range(n)
    ]


def _stripes(kind: str, value: str, org: str = ORG) -> set[str]:
    return set(refusals._stripes(refusals._scope(kind, org, value)))


def _stripe(kind: str, value: str, n: int) -> str:
    return refusals._name(refusals._scope(kind, ORG, value), n)


def _gate(kind: str, value: str) -> str:
    return refusals._gate(refusals._scope(kind, ORG, value))


def _key(n: int) -> str:
    """A value writer's key fence (`write_fence.lease_name`)."""
    return "memory_insert/" + hashlib.sha256(f"key {n}".encode()).hexdigest()


def _publication(
    store: ClockedLockTable,
    rows: Sequence[Mapping[str, Any]],
    *,
    keys: Sequence[str] = (),
    wait_s: float = 0.0,
) -> AbstractAsyncContextManager[Any]:
    """A publication's fence, as `refusals.publication` takes it, or with `keys` a value
    write's, as `write_fence.checked_write` takes it."""
    return writes.fenced_many(
        sorted(keys), slots=refusals.fence_slots(rows), ch=store, wait_s=wait_s
    )


def _scopes_held(store: ClockedLockTable, rows: Sequence[Mapping[str, Any]]) -> list[int]:
    """How many stripes of each of the rows' scopes the code under test holds."""
    return [len(store.mine() & set(g.slots)) for g in refusals.fence_slots(rows)]


@pytest.mark.asyncio
async def test_two_bulk_publications_of_one_org_are_admitted_together(store) -> None:
    """Both share the organization's scope and its user '-' scope; each takes a free stripe
    of them, so the second is admitted at once while the first holds its fence."""
    first, second = _rows("a", 36, prefix="a"), _rows("b", 36, prefix="b")
    entered, finish = asyncio.Event(), asyncio.Event()

    async def hold_first() -> None:
        try:
            async with _publication(store, first):
                entered.set()
                await finish.wait()
        finally:
            entered.set()  # a refused admission ends the wait too

    holder = asyncio.create_task(hold_first())
    await entered.wait()
    if holder.done():
        await holder  # the first publication was refused: its error
    async with _publication(store, second):  # no wait: admitted at once or refused
        # namespace b is its own; the organization and user '-' scopes hold one each
        assert _scopes_held(store, second) == [1, 2, 2] and len(store.mine()) == 6
    finish.set()
    await holder
    assert store.keys == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 16, 487])
async def test_a_publication_takes_one_stripe_of_each_scope_whatever_its_row_count(
    store, count
) -> None:
    rows = _rows("a", count)
    async with _publication(store, rows, wait_s=1):
        assert _scopes_held(store, rows) == [1, 1, 1]
        assert len(store.mine()) == 3
    assert store.keys == {}


@pytest.mark.asyncio
async def test_a_zero_wait_publication_takes_its_stripes(store) -> None:
    rows = _rows("a", 36)
    async with _publication(store, rows, wait_s=0):
        assert _scopes_held(store, rows) == [1, 1, 1] and len(store.mine()) == 3


@pytest.mark.asyncio
async def test_a_publication_is_admitted_in_two_statements_and_released_in_one(store) -> None:
    rows = _rows("a", 36)
    groups = refusals.fence_slots(rows)
    async with _publication(store, rows):
        admitted = list(store.timeline)
    assert [statement_kind(sql) for _, sql, _ in admitted] == ["held", "insert_wave"]
    read = admitted[0][2]["names"]
    # One read names every stripe of its three scopes and their gates.
    assert sorted(read) == sorted({g.gate for g in groups} | {s for g in groups for s in g.slots})
    assert store.kinds()[2:] == ["release_wave"]


@pytest.mark.asyncio
async def test_a_publisher_defers_to_a_live_gate(store) -> None:
    gate = _gate("namespace", "a")
    store.hold(gate)  # a deletion of namespace a holds its gate
    with pytest.raises(writes.FenceUnavailableError) as refused:
        async with _publication(store, _rows("a", 3)):
            pytest.fail("a gated publication was admitted")
    assert (str(refused.value), refused.value.fence) == (GATED, writes.fence_id(gate))
    assert refused.value.fence.endswith("/gate")
    assert store.kinds() == ["held"] and store.mine() == set()


@pytest.mark.asyncio
async def test_a_stale_gate_does_not_hold_back_a_publisher(store) -> None:
    store.hold(_gate("namespace", "a"), idle_s=141 + 1)  # past its TTL
    async with _publication(store, _rows("a", 3)):
        assert len(store.mine()) == 3


@pytest.mark.asyncio
async def test_a_gate_past_its_block_deadline_does_not_hold_back_a_publisher(store) -> None:
    gate = _gate("namespace", "a")
    store.hold(gate, idle_s=LEFT_BY_A_DEAD_HOLDER_S)  # not stale: its TTL has 30 s left
    async with _publication(store, _rows("a", 3)):
        assert len(store.mine()) == 3
    assert store.holder(gate) == ClockedLockTable.OTHER


@pytest.mark.asyncio
async def test_a_publisher_takes_another_stripe_when_its_pick_is_held(store, monkeypatch) -> None:
    """The stripe is drawn among the free ones only: a held stripe is never a candidate."""
    candidates: list[list[str]] = []

    def first(names: list[str]) -> str:
        candidates.append(list(names))
        return names[0]

    monkeypatch.setattr(leases.random, "choice", first)
    for n in range(31):  # every organization stripe but the last is held
        store.hold(_stripe("org", "", n))
    store.hold(_stripe("namespace", "a", 0))
    store.hold(_stripe("user_id", "-", 0))
    async with _publication(store, _rows("a", 3)):
        assert store.mine() == {
            _stripe("org", "", 31),
            _stripe("namespace", "a", 1),
            _stripe("user_id", "-", 1),
        }
    # in the order of the scopes: namespace a, the organization, user '-'
    assert [len(names) for names in candidates] == [31, 1, 31]
    assert not any(store.holder(name) for names in candidates for name in names)


@pytest.mark.asyncio
async def test_a_stale_stripe_is_taken_over_when_no_stripe_of_its_scope_is_free(store) -> None:
    stale = _stripe("org", "", 9)
    for n in range(32):
        store.hold(_stripe("org", "", n), idle_s=141 + 1 if n == 9 else 0.0)
    async with _publication(store, _rows("a", 3)):
        assert store.mine() & _stripes("org", "") == {stale}
    assert store.kinds(stale).count("takeover") == 1

    store.hold(stale)  # all 32 held live: the scope is full
    with pytest.raises(writes.FenceUnavailableError) as refused:
        async with _publication(store, _rows("a", 3)):
            pytest.fail("a publication was admitted to a full scope")
    assert str(refused.value) == SETTLING
    assert refused.value.fence == writes.fence_id(_stripe("org", "", 0))


@pytest.mark.asyncio
async def test_a_stale_key_fence_is_taken_over_in_the_same_admission(clock, store) -> None:
    """A value write of 3 keys, one of whose key fences another holder left past its TTL:
    one read, one insert of the free key fences and the stripes, one takeover of the stale
    key. When the takeover loses to another holder, the admission releases what it took and
    takes it all again after 0.1 s."""
    rows, keys = _rows("a", 3), [_key(n) for n in range(3)]
    stale = keys[1]
    store.hold(stale, idle_s=141 + 1)
    async with _publication(store, rows, keys=keys, wait_s=1):
        admitted = store.kinds()
        inserted = next(p["names"] for _, sql, p in store.timeline if "arrayJoin" in sql)
    assert admitted == ["held", "insert_wave", "holder", "takeover", "holder"]
    assert set(inserted) & set(keys) == {keys[0], keys[2]} and len(inserted) == 5
    assert store.keys == {}

    store.timeline.clear()
    store.hold(stale, idle_s=141 + 1)
    lost: list[bool] = []

    def another_holder_first(sql: str, params: dict[str, Any]) -> None:
        if statement_kind(sql) == "takeover" and not lost:
            lost.append(True)
            store.hold(stale, until=clock.t + 0.05)  # took it over first, then let it go

    store.on_statement = another_holder_first
    held_while_asleep: list[set[str]] = []
    clock.on_sleep = lambda: held_while_asleep.append(store.mine())
    async with _publication(store, rows, keys=keys, wait_s=1):
        assert set(keys) <= store.mine()
    assert held_while_asleep == [set()]
    assert [seconds for _, seconds in clock.naps] == [pytest.approx(0.1)]
    reads = [p["names"] for _, sql, p in store.timeline if statement_kind(sql) == "held"]
    assert len(reads) == 2 and set(keys) <= set(reads[1])  # the whole take, read again


@pytest.mark.asyncio
async def test_a_gated_publisher_takes_no_key_fence(store) -> None:
    """A value write of 20 keys while a forget holds its namespace's gate: refused at its
    one read, before it takes any key fence a waiting forget may need."""
    store.hold(_gate("namespace", "a"))
    keys = [_key(n) for n in range(20)]
    with pytest.raises(writes.FenceUnavailableError, match=GATED):
        async with _publication(store, _rows("a", 20), keys=keys):
            pytest.fail("a gated write was admitted")
    assert store.kinds() == ["held"] and store.mine() == set()


@pytest.mark.asyncio
async def test_a_publication_without_a_stripe_of_a_scope_never_sends(store, monkeypatch) -> None:
    take_one_of_each = leases.take_one_of_each

    async def one_scope_short(groups: Sequence[leases.SlotGroup], **kw: Any) -> Any:
        return await take_one_of_each(groups[:-1], **kw)

    monkeypatch.setattr(leases, "take_one_of_each", one_scope_short)
    with pytest.raises(RuntimeError, match="a stripe of each of its scopes"):
        async with _publication(store, _rows("a", 3)):
            pytest.fail("the publication sent")
    assert store.keys == {}


@pytest.mark.asyncio
async def test_a_refused_publication_logs_its_kind_and_fence(store, caplog) -> None:
    gate = _gate("namespace", "a")
    store.hold(gate)
    caplog.set_level(logging.WARNING, logger=writes.__name__)
    with pytest.raises(writes.FenceUnavailableError) as refused:
        async with _publication(store, _rows("a", 3), wait_s=1):
            pytest.fail("a gated publication was admitted")
    assert (refused.value.kind, refused.value.fence) == (
        "admission_deadline",
        writes.fence_id(gate),
    )
    assert (
        f"lease_writes: admission refused: kind=admission_deadline fence={writes.fence_id(gate)}"
        " waited_s=1.00 side=publish" in caplog.text
    )

    caplog.clear()
    store.hold("definition.writer/o")
    with pytest.raises(writes.FenceUnavailableError):
        async with writes.fenced_many(["definition.writer/o"], ch=store, wait_s=1):
            pytest.fail("a held writer mutex was admitted")
    assert "admission refused" not in caplog.text  # a writer mutex logs nothing


@pytest.mark.asyncio
async def test_a_gated_publisher_retries_with_growing_jitter(clock, store) -> None:
    store.hold(_gate("namespace", "a"), until=clock.t + 3)  # a forget releases it at 3 s
    async with _publication(store, _rows("a", 3), wait_s=60):
        assert len(store.mine()) == 3
    naps = [seconds for _, seconds in clock.naps]
    assert 0.025 <= naps[0] <= 0.05
    assert all(nap <= min(0.05 * 1.5**i, 1.0) for i, nap in enumerate(naps))
    assert max(naps) > 0.1 and clock.t - 1000.0 >= 3


@pytest.mark.asyncio
async def test_a_full_scope_retries_with_growing_jitter(clock, store) -> None:
    """A scope with all 32 stripes held is saturated: its writers back off as from a gate."""
    for n in range(32):
        store.hold(_stripe("org", "", n), until=clock.t + 3)
    async with _publication(store, _rows("a", 3), wait_s=60):
        assert len(store.mine()) == 3
    naps = [seconds for _, seconds in clock.naps]
    assert 0.025 <= naps[0] <= 0.05
    assert all(nap <= min(0.05 * 1.5**i, 1.0) for i, nap in enumerate(naps))
    assert max(naps) > 0.1 and clock.t - 1000.0 >= 3


@pytest.mark.asyncio
async def test_a_busy_key_fence_past_the_first_wave_releases_what_it_took(clock, store) -> None:
    """A value write of 20 keys whose 18th key is held: it takes its first wave of 16 keys
    with its stripes, meets the held key in the next wave, releases everything it took,
    and takes it all again every 0.1 s until the key frees."""
    keys = [_key(n) for n in range(20)]
    store.hold(sorted(keys)[17], until=clock.t + 0.35)
    held_while_asleep: list[set[str]] = []
    clock.on_sleep = lambda: held_while_asleep.append(store.mine())
    rows = _rows("a", 3)
    async with _publication(store, rows, keys=keys, wait_s=1):
        assert set(keys) <= store.mine() and len(store.mine()) == 23
        assert _scopes_held(store, rows) == [1, 1, 1]
    assert held_while_asleep and all(held == set() for held in held_while_asleep)
    assert [seconds for _, seconds in clock.naps] == [pytest.approx(0.1)] * 4
    assert store.keys == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["writer mutex", "key fence of a value write"])
async def test_a_held_name_is_retried_every_100_ms(clock, store, case) -> None:
    """A held name admits one waiter when it is released, so it is polled at the fixed
    0.1 s, never with a pause that grows while newcomers poll fast."""
    if case == "writer mutex":
        name = "working_memory/" + hashlib.sha256(b"wm").hexdigest() + "/0"
        fence = writes.fenced_many([name], ch=store, wait_s=1)
    else:
        name = _key(0)
        fence = _publication(store, _rows("a", 1), keys=[name], wait_s=1)
    store.hold(name, until=clock.t + 0.35)
    async with fence:
        assert name in store.mine()
    assert [seconds for _, seconds in clock.naps] == [pytest.approx(0.1)] * 4


@pytest.mark.asyncio
async def test_a_refusal_block_refuses_a_nested_refusal_admission(store) -> None:
    drain = refusals.erasure_fence(ORG, "namespace", "b")

    async def gated_admission() -> None:
        async with writes.fenced_many(list(drain.names), gates=drain.gates, ch=store, wait_s=1):
            pytest.fail("a nested deletion was admitted")

    async with _publication(store, _rows("a", 1)):
        sent = len(store.statements)
        with pytest.raises(RuntimeError, match=NESTED):
            async with _publication(store, _rows("b", 1)):
                pytest.fail("a nested publication was admitted")
        with pytest.raises(RuntimeError, match=NESTED):
            await gated_admission()
        with pytest.raises(RuntimeError, match=NESTED):
            await asyncio.gather(gated_admission())  # a task of the block's, gathered there
        assert len(store.statements) == sent
        # A writer mutex is no refusal admission: no deletion takes it.
        async with writes.fenced_many(["definition.writer/o"], ch=store, wait_s=1):
            pass
    async with _publication(store, _rows("a", 1)):
        assert len(store.mine()) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["after the block", "during its release", "deferred task", "after-write task"]
)
async def test_a_task_its_refusal_block_does_not_wait_for_is_admitted(store, case) -> None:
    """A task the block started and does not wait for takes its own refusal admission: one
    that runs once the block body has ended, also while the block's release is still in
    flight, and a deferred task, which starts outside any refusal block."""
    other = _rows("a", 1, org="another-org")  # scopes of its own: its stripes alone
    releasing, admitted, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    if case == "during its release":
        execute = store.execute

        async def release_after_the_task(sql: str, params: Any = None, **kw: Any) -> None:
            if statement_kind(sql) == "release_wave" and not releasing.is_set():
                releasing.set()
                await admitted.wait()
            await execute(sql, params, **kw)

        store.execute = release_after_the_task  # type: ignore[method-assign]

    async def take_its_own() -> list[int]:
        if case == "after the block":
            await exited.wait()
        elif case == "during its release":
            await releasing.wait()
        try:
            async with _publication(store, other):
                admitted.set()
                return _scopes_held(store, other)
        finally:
            admitted.set()  # a refused admission lets the release go on too

    async with _publication(store, _rows("a", 1)):
        if case == "deferred task":
            task = background.create_deferred_task(take_its_own())
        elif case == "after-write task":
            task = after_write.schedule(take_its_own(), name="refusal-fence-test")
        else:
            task = asyncio.create_task(take_its_own())
        if case in ("deferred task", "after-write task"):
            assert await task == [1, 1, 1]  # while the block is still open
    exited.set()
    assert await task == [1, 1, 1]
    assert store.keys == {}
