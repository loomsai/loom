"""A wave of leases on the Keeper lock table (server/core/leases.py `take_free`).

The batched path relies on two server behaviours: a strict multi-row insert into the
KeeperMap table lands every key or none, and a holder-scoped delete removes only that
holder's keys. Each test uses names of its own and deletes them at the end.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from server.core import leases
from server.core.ch import CHClient

pytestmark = pytest.mark.usefixtures("ch_target_required")

HOLDERS = f"SELECT name, holder FROM {leases.LOCK_TABLE} WHERE name IN {{names:Array(String)}}"


def _names(n: int) -> list[str]:
    prefix = f"lease_wave_test/{uuid.uuid4().hex[:12]}"
    return [f"{prefix}/{i}" for i in range(n)]


async def _holders(c: CHClient, names: list[str]) -> dict[str, str]:
    return {r["name"]: r["holder"] for r in await c.query_all(HOLDERS, {"names": names})}


@pytest.mark.asyncio
async def test_a_free_wave_is_taken_by_one_holder_and_released_in_one_delete() -> None:
    c = CHClient()
    await c.connect()
    names = _names(5)
    try:
        wave = await leases.take_free(names, ttl_s=60, ch=c)
        assert wave is not None
        held = await _holders(c, names)
        assert set(held) == set(names) and len(set(held.values())) == 1
        await wave[2].release()  # any member releases the whole wave
        assert await _holders(c, names) == {}
    finally:  # a key a failed run left behind expires by its TTL
        await c.disconnect()


@pytest.mark.asyncio
async def test_a_wave_over_a_live_key_is_refused_and_inserts_none_of_its_keys() -> None:
    c = CHClient()
    await c.connect()
    names = _names(4)
    other = await leases.take(names[1], ttl_s=60, ch=c)
    assert other is not None
    try:
        with pytest.raises(leases.LeaseBusy) as busy:
            await leases.take_free(names, ttl_s=60, ch=c)
        assert str(busy.value) == names[1]
        assert await _holders(c, names) == {names[1]: other.holder}
    finally:
        await other.release()
        await c.disconnect()


@pytest.mark.asyncio
async def test_a_wave_over_a_stale_key_is_left_to_the_key_by_key_takeover() -> None:
    c = CHClient()
    await c.connect()
    names = _names(3)
    other = await leases.take(names[0], ttl_s=1, ch=c)
    assert other is not None
    try:
        await asyncio.sleep(2.5)  # its holder stopped renewing: the key is stale
        assert await leases.take_free(names, ttl_s=60, ch=c) is None
        assert await _holders(c, names) == {names[0]: other.holder}
    finally:
        await other.release()
        await c.disconnect()


@pytest.mark.asyncio
async def test_a_live_key_refuses_a_wave_over_a_stale_key_too() -> None:
    """The holder read sorts a live holder ahead of a stale one: one row decides."""
    c = CHClient()
    await c.connect()
    names = _names(4)
    stale = await leases.take(names[0], ttl_s=1, ch=c)
    assert stale is not None
    live = None
    try:
        await asyncio.sleep(2.5)
        live = await leases.take(names[2], ttl_s=60, ch=c)
        assert live is not None
        with pytest.raises(leases.LeaseBusy) as busy:
            await leases.take_free(names, ttl_s=60, ch=c)
        assert str(busy.value) == names[2]
        # refused before any insert or takeover: both holders keep their keys
        assert await _holders(c, names) == {names[0]: stale.holder, names[2]: live.holder}
    finally:
        await stale.release()
        if live is not None:
            await live.release()
        await c.disconnect()


@pytest.mark.asyncio
async def test_a_strict_insert_over_a_taken_key_lands_none_and_releases_only_its_own() -> None:
    """The read saw the wave free, then another holder took one key before the insert."""
    c = CHClient()
    await c.connect()
    names = _names(4)
    other = await leases.take(names[3], ttl_s=60, ch=c)
    assert other is not None
    real_query_one = c.query_one

    async def reads_free(sql: str, params: dict) -> None:
        return None

    c.query_one = reads_free  # type: ignore[method-assign]
    try:
        assert await leases.take_free(names, ttl_s=60, ch=c) is None
        # none of the wave's keys landed, and its release left the other holder's key
        assert await _holders(c, names) == {names[3]: other.holder}
    finally:
        c.query_one = real_query_one  # type: ignore[method-assign]
        await other.release()
        await c.disconnect()


@pytest.mark.asyncio
async def test_a_wave_member_left_to_expire_is_not_deleted() -> None:
    c = CHClient()
    await c.connect()
    names = _names(3)
    try:
        wave = await leases.take_free(names, ttl_s=60, ch=c)
        assert wave is not None
        wave[0].let_expire()
        await wave[1].release()
        assert set(await _holders(c, names)) == {names[0]}
        await c.execute(leases.LOCK_RELEASE_WAVE, params={"names": names, "me": wave[0].holder})
    finally:  # a key a failed run left behind expires by its TTL
        await c.disconnect()
