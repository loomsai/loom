"""A fence over many keys takes each wave of free keys in one insert and releases it
in one delete (`leases.take_free`), is refused when another holder keeps a key live,
and goes key by key when a held key is stale."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.core import lease_writes as writes


def _waves_of_16(monkeypatch) -> None:
    """Fix the wave size the wave tests count statements by (`_wave_size`)."""
    monkeypatch.setattr(writes.settings, "ch_write_fence_concurrency", 16)
    monkeypatch.setattr(writes.settings, "ch_pool_maxsize", 64)


class _WaveStore:
    """The lock table as the batched path sees it: which names are held, and the kind
    of every statement sent (`holders`, `insert`, `release`)."""

    def __init__(
        self, held: Iterable[str] = (), insert_error: str = "", stale: Iterable[str] = ()
    ) -> None:
        self.held = set(held)
        self.stale = set(stale)  # held keys whose holder stopped renewing
        self.insert_error = insert_error
        self.sent: list[str] = []

    async def query_one(self, sql: str, params: dict) -> dict | None:
        self.sent.append("holders")
        held = sorted(self.held & set(params["names"]), key=lambda n: (n in self.stale, n))
        return {"name": held[0], "stale": held[0] in self.stale} if held else None

    async def execute(self, sql: str, params: dict) -> None:
        if sql.startswith("INSERT"):
            self.sent.append("insert")
            self.held |= set(params["names"])
            if self.insert_error:  # the insert landed, and its retry found the keys
                raise RuntimeError(self.insert_error)
        else:
            self.sent.append("release")
            self.held -= set(params["names"])


@pytest.mark.asyncio
async def test_a_wave_of_free_keys_is_taken_and_released_in_three_statements(monkeypatch):
    store = _WaveStore()
    take = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(16)]
    async with writes.fenced_many(names, ch=store):
        assert store.held == set(names)
    # one read and one insert take the wave, one delete releases it; no per-key take
    assert store.sent == ["holders", "insert", "release"] and store.held == set()
    take.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "insert_error", "statements"),
    [
        ({"memory_insert/3"}, "", ["holders"]),
        (set(), "Node exists", ["holders", "insert", "release"]),
    ],
    ids=["a key is stale", "the insert's retry found its own keys"],
)
async def test_a_wave_the_batched_insert_cannot_take_goes_key_by_key(
    monkeypatch, held, insert_error, statements
):
    store = _WaveStore(held=held, insert_error=insert_error, stale=held)
    taken: list[str] = []

    async def take(name: str, **kw):
        taken.append(name)
        return SimpleNamespace()

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24.0)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(4)]
    async with writes.fenced_many(names, ch=store):
        pass
    # every key goes through take; keys the wave's insert may have landed are deleted
    assert sorted(taken) == names and store.sent == statements
    assert store.held == held


@pytest.mark.asyncio
async def test_a_wave_over_a_live_key_is_refused_without_taking_a_key(monkeypatch):
    store = _WaveStore(held={"memory_insert/3"})
    take = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(4)]
    with pytest.raises(writes.FenceUnavailableError):
        async with writes.fenced_many(names, ch=store):
            pytest.fail("the fence was entered")
    # one read answers it: no key is taken only to be released
    assert store.sent == ["holders"] and store.held == {"memory_insert/3"}
    take.assert_not_awaited()


class _ReleasedAfterOneRead(_WaveStore):
    """Another holder keeps a key live for the first holder read, then releases it."""

    async def query_one(self, sql: str, params: dict) -> dict | None:
        row = await super().query_one(sql, params)
        self.held -= {"memory_insert/3"}
        return row


@pytest.mark.asyncio
async def test_admission_retries_a_refused_wave_until_the_key_is_released(monkeypatch):
    store = _ReleasedAfterOneRead(held={"memory_insert/3"})
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(4)]
    async with writes.fenced_many(names, ch=store, wait_s=1):
        assert store.held == set(names)
    # refused once, then the whole wave in one insert
    assert store.sent == ["holders", "holders", "insert", "release"]


@pytest.mark.asyncio
async def test_a_refused_later_wave_releases_the_waves_taken_before_it(monkeypatch):
    store = _WaveStore(held={"memory_insert/18"})
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(20)]  # a wave of 16, then one of 4
    with pytest.raises(writes.FenceUnavailableError):
        async with writes.fenced_many(names, ch=store):
            pytest.fail("the fence was entered")
    assert store.sent == ["holders", "insert", "holders", "release"]
    assert store.held == {"memory_insert/18"}


class _SecondWaveFails(_WaveStore):
    """The first wave's insert lands; the second's raises `error` once sent."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    async def execute(self, sql: str, params: dict) -> None:
        await super().execute(sql, params)
        if sql.startswith("INSERT") and "memory_insert/0" not in params["names"]:
            raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (RuntimeError("Timeout exceeded"), writes.leases.LeaseUnavailable),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
    ids=["the store fails", "the caller is cancelled"],
)
async def test_a_wave_insert_that_fails_releases_every_wave(monkeypatch, error, raised):
    store = _SecondWaveFails(error)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(20)]  # a wave of 16, then one of 4
    with pytest.raises(raised):
        async with writes.fenced_many(names, ch=store):
            pytest.fail("the fence was entered")
    # the failed wave deletes what it may have landed; the first wave is released too
    assert store.sent.count("release") == 2 and store.held == set()


@pytest.mark.asyncio
async def test_a_wave_whose_send_is_uncertain_is_left_to_expire(monkeypatch):
    store = _WaveStore()
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(4)]
    async with writes.fenced_many(names, ch=store) as mark_uncertain:
        mark_uncertain(True)
    # a write that may still land keeps every key fenced until its TTL
    assert store.sent == ["holders", "insert"] and store.held == set(names)


class _ReleaseFails(_WaveStore):
    async def execute(self, sql: str, params: dict) -> None:
        if not sql.startswith("INSERT"):
            self.sent.append("release")
            raise RuntimeError("Timeout exceeded")
        await super().execute(sql, params)


@pytest.mark.asyncio
async def test_a_failed_wave_release_is_logged_once_and_leaves_the_keys_to_expire(
    monkeypatch, caplog
):
    store = _ReleaseFails()
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(4)]
    async with writes.fenced_many(names, ch=store):
        pass
    # one delete for the wave, which failed: the keys stay until their TTL, no error
    assert store.sent == ["holders", "insert", "release"] and store.held == set(names)
    assert len([r for r in caplog.records if "release failed" in r.getMessage()]) == 1


@pytest.mark.asyncio
async def test_a_one_key_fence_takes_its_key_alone(monkeypatch):
    take_free = AsyncMock()
    monkeypatch.setattr(writes.leases, "take_free", take_free)
    taken: list[str] = []

    async def take(name: str, **kw):
        taken.append(name)
        return SimpleNamespace()

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24.0)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    async with writes.fenced_many(["memory_insert/0"], ch=_WaveStore()):
        pass
    assert taken == ["memory_insert/0"]
    take_free.assert_not_awaited()
