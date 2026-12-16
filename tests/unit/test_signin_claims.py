"""claims.swap when the request is cancelled between Keeper committing the
write and the read-back that would report it: the write is undone, so the
credential is left as the request found it. claims.advance keeps it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import claims
from server.core import shielded

pytestmark = pytest.mark.asyncio


class _Keeper:
    """Takes writes at once; the first read-back answers only once `answer` is set."""

    def __init__(self, value: str | None) -> None:
        self.value = value
        self.writes: list[str] = []
        self.reading = asyncio.Event()
        self.answer = asyncio.Event()
        self._hung = False

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.writes.append(sql.split()[0])
        if sql.startswith("INSERT"):
            self.value = params["v"]
        elif "DELETE" in sql:
            if self.value == params["v"]:
                self.value = None
        elif self.value == params["old"]:
            self.value = params["v"]

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if not self._hung:
            self._hung = True
            self.reading.set()
            await self.answer.wait()  # the read-back the cancellation lands in
        return {"value": self.value} if self.value is not None else None


async def _cancel_during_read_back(ch: _Keeper, old: str | None) -> None:
    task = asyncio.create_task(claims.swap(ch, "family:f", old, "mine", 2_000_000_000))
    await ch.reading.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert ch.writes[-1] in ("INSERT", "ALTER") and len(ch.writes) == 1  # no undo yet
    ch.answer.set()  # the write's own read-back comes back after the cancellation
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_new_key_cancelled_before_its_read_back_is_dropped() -> None:
    ch = _Keeper(None)
    await _cancel_during_read_back(ch, None)
    assert ch.value is None and ch.writes == ["INSERT", "ALTER"]


async def test_a_change_cancelled_before_its_read_back_is_undone() -> None:
    ch = _Keeper("0:token")
    await _cancel_during_read_back(ch, "0:token")
    assert ch.value == "0:token"


async def test_an_advance_cancelled_before_its_read_back_is_kept() -> None:
    # Ending a session is one-way: another request may already act on the new value.
    ch = _Keeper("0:token")
    task = asyncio.create_task(claims.advance(ch, "family:f", "0:token", "1:ended", 2_000_000_000))
    await ch.reading.wait()
    task.cancel()
    ch.answer.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await shielded.drain() == []  # the shielded write ran to its end
    assert ch.value == "1:ended" and ch.writes == ["ALTER"]


async def test_an_advance_whose_read_back_fails_is_kept_and_busy() -> None:
    class _Unreadable(_Keeper):
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
            raise RuntimeError("Keeper connection loss")

    ch = _Unreadable("0:token")
    with pytest.raises(claims.Busy):
        await claims.advance(ch, "family:f", "0:token", "1:ended", 2_000_000_000)
    assert ch.value == "1:ended" and ch.writes == ["ALTER"]


class _Table:
    """Holds every even-numbered key; reads after `fail_from` reads fail."""

    def __init__(self, fail_from: int | None = None) -> None:
        self.reads: list[list[str]] = []
        self.fail_from = fail_from

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.fail_from is not None and len(self.reads) >= self.fail_from:
            raise RuntimeError("Keeper connection loss")
        self.reads.append(params["keys"])
        return [{"claim_key": k, "value": f"v{k}"} for k in params["keys"] if int(k) % 2 == 0]


_KEYS = [str(i) for i in range(1001)]


async def test_get_many_reads_500_keys_at_a_time_and_merges_what_it_finds() -> None:
    ch = _Table()
    found = await claims.get_many(ch, _KEYS)
    assert [len(keys) for keys in ch.reads] == [500, 500, 1]
    assert found == {k: f"v{k}" for k in _KEYS if int(k) % 2 == 0}


async def test_get_many_is_busy_when_a_later_read_fails() -> None:
    ch = _Table(fail_from=1)
    with pytest.raises(claims.Busy):
        await claims.get_many(ch, _KEYS)
    assert len(ch.reads) == 1
