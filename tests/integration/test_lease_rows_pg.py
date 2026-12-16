"""Lease rows against Postgres, on a database of the test's own (LOOM_PG_DSN): of takers
racing for a free name one wins; a take refused by a live row draws no token and locks
nothing; a taker after the expiry gets the name with a larger token while the first
holder's renewal and release find nothing of theirs; the holder reads see a live row
only; the rows of a prefix renewed within a window are read, expired ones too, and a
presence take keeps the join time of a row renewed within its window; a takeover that
asked `may_take_over` replaces only the expired row it read; a wave lands every name or
none, and its release deletes only its own rows; the refusal fences and the ordered take
hold rows; a release by holder name deletes only that holder's row; two processes
contending for a lease, a claim or the provider configuration lock hold it one after the
other, and a fresh database holds that lock once its migrations applied; the sweep
deletes a dead holder's row; and the restore step empties the table and moves the token
sequence above every token drawn before the restore (server/core/leases.py, `RowLease`)."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from server.core import leases, pg
from server.core.schema import pg_migrate
from server.insights.store import provider_lock
from server.settings import settings
from tests.integration._pg_database import create_database, drop_database, own_database

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


async def _row(name: str) -> Any:
    return await pg.fetchrow(
        "SELECT holder, token, acquired_at, renewed_at, ttl_s FROM loom.leases WHERE name = $1",
        name,
    )


async def test_of_takers_racing_for_a_free_name_one_wins(dsn: str) -> None:
    taken = await asyncio.gather(
        *(leases.take("race", ttl_s=30, holder=f"taker-{i}") for i in range(8))
    )
    won = [lease for lease in taken if lease is not None]
    assert len(won) == 1 and isinstance(won[0], leases.RowLease)
    row = await _row("race")
    assert (row["holder"], row["token"], row["ttl_s"]) == (won[0].holder, won[0].token, 30.0)
    assert row["acquired_at"] == row["renewed_at"]
    await won[0].release()
    assert await _row("race") is None


async def test_a_take_refused_by_a_live_row_draws_no_token_and_locks_nothing(dsn: str) -> None:
    held = await leases.take("busy", ttl_s=30, holder="holder")
    assert held is not None
    drawn = await pg.fetchval("SELECT last_value FROM loom.lease_tokens")
    with pytest.raises(leases.LeaseBusy) as busy:
        await leases.take("busy", ttl_s=30, holder="other", raise_busy=True)
    assert busy.value.holder == "holder"
    assert await pg.fetchval("SELECT last_value FROM loom.lease_tokens") == drawn
    # no transaction locked the row: its xmax is still the insert's 0
    assert await pg.fetchval("SELECT xmax::text FROM loom.leases WHERE name = 'busy'") == "0"
    await held.release()


async def test_a_taker_after_the_expiry_gets_a_larger_token_and_the_first_loses(
    dsn: str,
) -> None:
    first = await leases.take("job", ttl_s=1, holder="first")
    assert first is not None and first.token is not None
    assert await leases.take("job", ttl_s=1, holder="second") is None
    assert await first.renew()
    await asyncio.sleep(1.2)  # past the expiry on the Postgres clock
    second = await leases.take("job", ttl_s=30, holder="first")
    assert second is not None and second.token is not None and second.token > first.token
    assert not await first.renew()  # the same holder name, another token
    await first.release()
    row = await _row("job")
    assert (row["holder"], row["token"], row["ttl_s"]) == ("first", second.token, 30.0)
    await second.release()
    assert await _row("job") is None


async def test_the_holder_reads_see_a_live_row_only(dsn: str) -> None:
    lease = await leases.take("entry", ttl_s=1, holder="ingest")
    assert lease is not None
    assert await leases.held_by("entry", "ingest")
    assert not await leases.held_by("entry", "other")
    assert await leases.has_live_holder("entry")
    await asyncio.sleep(1.2)  # past the expiry on the Postgres clock
    assert not await leases.held_by("entry", "ingest")
    assert not await leases.has_live_holder("entry")
    assert not await leases.has_live_holder("never taken")


async def _seed(
    name: str, holder: str, *, idle_s: float, ttl_s: float = 60, held_s: float = 0
) -> None:
    """A row of `holder`, taken `held_s` ago (at least `idle_s`) and last renewed `idle_s`
    ago on the Postgres clock."""
    await pg.execute(
        "INSERT INTO loom.leases (name, holder, nonce, token, acquired_at, renewed_at, ttl_s) "
        "VALUES ($1, $2, gen_random_uuid(), nextval('loom.lease_tokens'), "
        "now() - make_interval(secs => GREATEST($3::float8, $5::float8)), "
        "now() - make_interval(secs => $3), $4) "
        "ON CONFLICT (name) DO UPDATE SET holder = excluded.holder, nonce = excluded.nonce, "
        "token = excluded.token, acquired_at = excluded.acquired_at, "
        "renewed_at = excluded.renewed_at, ttl_s = excluded.ttl_s",
        name,
        holder,
        float(idle_s),
        float(ttl_s),
        float(held_s),
    )


async def test_the_rows_renewed_within_a_window_are_read_expired_ones_too(dsn: str) -> None:
    """The entry shards' members (server/code/app/index/shards.py): a row whose holder
    stopped renewing still counts within the window, and each says how long it was held."""
    await _seed("code_shard/live", "a", idle_s=0, held_s=400)
    await _seed("code_shard/expired", "b", idle_s=120)
    await _seed("code_shard/gone", "c", idle_s=700)
    await _seed("other/live", "d", idle_s=0)
    rows = await leases.rows_renewed_within("code_shard/", 600)
    assert sorted(rows) == ["code_shard/expired", "code_shard/live"]
    assert rows["code_shard/live"] == pytest.approx(400, abs=5)
    assert rows["code_shard/expired"] == pytest.approx(120, abs=5)


async def test_a_presence_take_keeps_the_join_time_of_a_row_renewed_within_its_window(
    dsn: str,
) -> None:
    """A restarted holder's presence still counts from when it began; a row renewed longer
    ago starts over, and so does every other take of an expired row."""
    await _seed("code_shard/restarted", "a:1", idle_s=120, held_s=900)
    await _seed("code_shard/returned", "b:1", idle_s=700, held_s=900)
    await _seed("plain", "c:1", idle_s=120, held_s=900)
    taken = [
        await leases.take_presence("code_shard/restarted", ttl_s=60, keeps_within_s=600),
        await leases.take_presence("code_shard/returned", ttl_s=60, keeps_within_s=600),
        await leases.take("plain", ttl_s=60),
    ]
    assert all(lease is not None for lease in taken)
    rows = await leases.rows_renewed_within("code_shard/", 600)
    assert rows["code_shard/restarted"] == pytest.approx(900, abs=5)
    assert rows["code_shard/returned"] == pytest.approx(0, abs=5)
    plain = await _row("plain")
    assert plain["acquired_at"] == plain["renewed_at"]
    for lease in taken:
        assert lease is not None
        await lease.release()


@pytest.mark.parametrize("meanwhile", ["replaced", "renewed", "unchanged"])
async def test_a_takeover_replaces_only_the_expired_row_it_read(dsn: str, meanwhile: str) -> None:
    """While `may_take_over` is asked, another take replaces the expired row with one that
    is expired too (only the nonce tells them apart), or its holder renews it: the
    takeover then changes nothing."""

    async def stopped(holder: str) -> bool:
        assert holder == "dead"
        if meanwhile == "replaced":
            await _seed("lock", "other", idle_s=120)
        elif meanwhile == "renewed":
            await pg.execute("UPDATE loom.leases SET renewed_at = now() WHERE name = 'lock'")
        return True

    await _seed("lock", "dead", idle_s=120)
    before = await _row("lock")
    lease = await leases.take("lock", ttl_s=30, holder="taker", may_take_over=stopped)
    row = await _row("lock")
    if meanwhile == "unchanged":
        assert lease is not None and lease.token is not None and lease.token > before["token"]
        assert (row["holder"], row["token"], row["ttl_s"]) == ("taker", lease.token, 30.0)
        await lease.release()
        assert await _row("lock") is None
        return
    assert lease is None
    assert row["holder"] == ("other" if meanwhile == "replaced" else "dead")
    assert row["token"] == (before["token"] + 1 if meanwhile == "replaced" else before["token"])


async def test_a_take_that_asks_inserts_a_free_name_once(dsn: str) -> None:
    async def never(holder: str) -> bool:
        raise AssertionError("a free name asks nobody")

    first = await leases.take("free", ttl_s=30, holder="a", may_take_over=never)
    assert first is not None and first.token is not None
    assert await leases.take("free", ttl_s=30, holder="b", may_take_over=never) is None
    await first.release()


@pytest.mark.parametrize("held", ["live", "stale"])
async def test_a_wave_that_meets_a_held_name_lands_nothing(dsn: str, held: str) -> None:
    """The wave's insert skips a name it finds held, live or stale, and its transaction
    rolls the others back."""
    await _seed("b", "other", idle_s=0 if held == "live" else 120)
    wave = await leases._store(None).insert_wave(["c", "a", "b"], 5, "me")
    assert wave is None
    names = await pg.fetch("SELECT name, holder FROM loom.leases ORDER BY name")
    assert [(r["name"], r["holder"]) for r in names] == [("b", "other")]


async def test_a_wave_lands_whole_and_its_release_deletes_only_its_rows(dsn: str) -> None:
    wave = await leases._store(None).insert_wave(["c", "a", "b"], 5, "me")
    assert wave is not None and all(isinstance(lease, leases.RowLease) for lease in wave)
    rows = {r["name"]: r for r in await pg.fetch("SELECT name, holder, token FROM loom.leases")}
    assert rows.keys() == {"a", "b", "c"} and {r["holder"] for r in rows.values()} == {"me"}
    assert {lease.name: lease.token for lease in wave} == {n: r["token"] for n, r in rows.items()}
    assert len({r["token"] for r in rows.values()}) == 3
    # "b" expired and another take replaced it: the wave's release leaves that row.
    await pg.execute("DELETE FROM loom.leases WHERE name = 'b'")
    await _seed("b", "me", idle_s=0)
    await wave[0].release()
    names = await pg.fetch("SELECT name FROM loom.leases")
    assert [r["name"] for r in names] == ["b"]


async def test_take_free_reads_a_live_name_first(dsn: str) -> None:
    await _seed("b", "other", idle_s=0)
    with pytest.raises(leases.LeaseBusy) as busy:
        await leases.take_free(["a", "b"], ttl_s=5)
    assert busy.value.name == "b"
    assert await leases.any_live(["a", "b"]) == "b"
    await _seed("b", "other", idle_s=120)
    assert await leases.take_free(["a", "b"], ttl_s=5) is None  # stale: key by key
    assert await leases.any_live(["a", "b"]) is None


async def test_the_refusal_fences_hold_rows(dsn: str) -> None:
    group = leases.SlotGroup(gate="gate", slots=("s1", "s2"))
    taken = await leases.take_one_of_each([group], ttl_s=30, fixed=["key"])
    assert taken is not None and all(isinstance(lease, leases.RowLease) for lease in taken)
    names = {r["name"] for r in await pg.fetch("SELECT name FROM loom.leases")}
    assert "key" in names and len(names & {"s1", "s2"}) == 1
    with pytest.raises(leases.LeaseBusy):
        await leases.take_one_of_each([], ttl_s=30, fixed=["key"])
    await leases._release_held(taken)
    assert await pg.fetch("SELECT name FROM loom.leases") == []
    await _seed("gate", "deletion", idle_s=0)
    with pytest.raises(leases.Gated):
        await leases.take_one_of_each([group], ttl_s=30)
    await _seed("s1", "dead", idle_s=120)
    await _seed("s2", "dead", idle_s=120)
    stale = await leases.take_one_of_each([group], ttl_s=30, defer_to_gates=False)
    assert stale is not None and len(stale) == 1  # a stale stripe, taken over
    row = await _row(stale[0].name)
    assert (row["holder"], row["token"]) == (stale[0].holder, stale[0].token)
    await leases._release_held(stale)


async def test_an_ordered_take_holds_rows_and_waits_for_a_name_left_to_expire(dsn: str) -> None:
    group = leases.SlotGroup(gate="gate", slots=("s1",))
    ordered = await leases.take_ordered(["x", group, "y"], ttl_s=30, wait_s=2.0)
    assert sorted(lease.name for lease in ordered) == ["s1", "x", "y"]
    assert all(isinstance(lease, leases.RowLease) for lease in ordered)
    await leases._release_held(ordered)
    assert await pg.fetch("SELECT name FROM loom.leases") == []
    # Idle past its block deadline (40% of 600 s, and the margin), not past its TTL.
    await _seed("x", "dead", idle_s=300, ttl_s=600)
    with pytest.raises(leases.LeaseLeftToExpire) as left:
        await leases.take_ordered(["x"], ttl_s=30, wait_s=1.0)
    assert left.value.name == "x" and 290 < left.value.until_s <= 300
    await _seed("x", "dead", idle_s=700, ttl_s=600)
    (taken,) = await leases.take_ordered(["x"], ttl_s=30, wait_s=1.0)  # stale: taken over
    assert (await _row("x"))["holder"] == taken.holder
    await leases._release_held([taken])


async def test_a_release_by_holder_name_deletes_only_that_holders_row(dsn: str) -> None:
    lease = await leases.take("turn", ttl_s=1, holder="worker-1")
    assert lease is not None
    found = await leases.holder_row("turn")
    assert found is not None and (found.holder, found.stale) == ("worker-1", False)
    await leases.release_as("turn", "worker-2")
    assert (await _row("turn"))["holder"] == "worker-1"
    await asyncio.sleep(1.2)  # past the expiry: still released by its holder name
    found = await leases.holder_row("turn")
    assert found is not None and found.stale
    await leases.release_as("turn", "worker-1")
    assert await _row("turn") is None and await leases.holder_row("turn") is None


_CONTENDER = """
import asyncio, sys, time
from server.core import leases, pg
from server.insights.store import provider_lock

async def main():
    if sys.argv[1] == "lease":
        block = leases.cluster_lease("contended", ttl_s=10, wait_s=30, poll_s=0.05)
    elif sys.argv[1] == "claim":
        block = leases.holding("contended", ttl_s=10, wait_s=30)
    else:
        block = provider_lock.configuration_lock(wait_s=30)
    async with block as held:
        assert held
        start = time.time()
        await asyncio.sleep(0.5)
        token = (await pg.fetchrow("SELECT token FROM loom.leases"))["token"]
        print(token, start, time.time(), flush=True)
    await pg.close_pool()

asyncio.run(main())
"""


@pytest.mark.parametrize("block", ["lease", "claim", "provider_lock"])
async def test_two_processes_contending_for_one_name_hold_it_one_after_the_other(
    dsn: str, block: str
) -> None:
    """A lease, a claim and the provider configuration lock, which fences the ClickHouse
    migrations: each a row, held by one process and then by the other."""
    env = {
        **os.environ,
        "LOOM_PG_DSN": dsn,
        "LOOM_STORAGE_AUTHORITY": "postgres",
        "PYTHONPATH": str(ROOT),
    }
    procs = [
        await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _CONTENDER,
            block,
            env=env,
            cwd=ROOT,
            stdout=asyncio.subprocess.PIPE,
        )
        for _ in range(2)
    ]
    outs = await asyncio.wait_for(asyncio.gather(*(p.communicate() for p in procs)), 60)
    assert [p.returncode for p in procs] == [0, 0]
    held = sorted(
        (float(start), float(end), int(token))
        for token, start, end in (out.decode().split() for out, _ in outs)
    )
    (_, first_end, first_token), (second_start, _, second_token) = held
    assert first_end <= second_start and second_token > first_token
    assert await pg.fetch("SELECT name FROM loom.leases") == []


async def test_a_fresh_postgres_holds_the_migrations_fence_once_its_files_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The boot and `loom migrate` apply Postgres's files before they take the provider
    configuration lock: on a database with none, there is no table to take it in."""
    admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    name, target = await create_database(admin)
    monkeypatch.setattr(settings, "pg_dsn", target)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    try:
        with pytest.raises(provider_lock.ConfigurationLockUnavailable):
            async with provider_lock.configuration_lock(wait_s=0):
                pytest.fail("a lock taken in no table")
        await pg_migrate.migrate()
        async with provider_lock.configuration_lock(wait_s=0) as lease:
            row = await _row(provider_lock.LOCK_NAME)
            assert (row["holder"], row["token"]) == (lease.holder, lease.token)
        assert await _row(provider_lock.LOCK_NAME) is None
    finally:
        await pg.close_pool()
        await drop_database(admin, name)


class _NoKeeper:
    """The ClickHouse side of the sweep, which this test does not cover."""

    async def execute(self, sql: str, **_: Any) -> None:
        return None


async def test_the_sweep_deletes_a_dead_holders_row_only(dsn: str) -> None:
    live = await leases.take("live", ttl_s=30)
    assert live is not None
    await pg.execute(
        "INSERT INTO loom.leases (name, holder, nonce, token, acquired_at, renewed_at, ttl_s) "
        "VALUES ('dead', 'gone', gen_random_uuid(), nextval('loom.lease_tokens'), "
        "now() - interval '2 hours', now() - interval '2 hours', 60), "
        "('recent', 'gone', gen_random_uuid(), nextval('loom.lease_tokens'), "
        "now() - interval '10 minutes', now() - interval '10 minutes', 60)"
    )
    assert await leases.sweep_dead_keys(_NoKeeper()) == len(leases.DEAD_KEYS) + 1
    names = await pg.fetch("SELECT name FROM loom.leases ORDER BY name")
    assert [r["name"] for r in names] == ["live", "recent"]


async def test_the_restore_step_empties_the_table_and_tokens_continue_above(dsn: str) -> None:
    held = await leases.take("held", ttl_s=30)
    assert held is not None and held.token is not None
    # A restore to an earlier point: the sequence has gone back below the token drawn.
    await pg.fetchrow("SELECT setval('loom.lease_tokens', 1)")
    before = await pg.fetchval("SELECT (extract(epoch FROM clock_timestamp()) * 1000000)::bigint")
    await leases.forget_rows_after_restore()
    assert await pg.fetch("SELECT name FROM loom.leases") == []
    after = await leases.take("held", ttl_s=30)
    assert after is not None and after.token is not None
    assert after.token > held.token and after.token > before
