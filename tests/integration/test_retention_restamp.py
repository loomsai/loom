"""The ClickHouse + Postgres mode's retention TTL against a live ClickHouse: the backfill
sets the stamps of rows written before stamping, the clause that reads the stamps then
deletes a namespace's expired rows and keeps the others, a lengthening is held until its
restamp, and the restamp writes the new value onto the rows written before the change.

The test switches only the retention modules to the Postgres mode (`pg.enabled`); every
statement it sends goes to ClickHouse. A retention pass sets the TTL of every table it
plans, `loom.conversations` among them, and each is removed again at the end. Every row belongs to a fresh org (`unique_org`), purged at session end.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.retention_stamps import EPOCH
from server.erasure.store import retention_backfill as backfill_store
from server.erasure.workers import retention_backfill, retention_restamp
from server.settings import settings
from server.storage import retention_overrides, retention_state
from server.storage.retention_state import RETENTION, TableState
from tests.integration._resources import unique_org

pytestmark = pytest.mark.destructive

TABLE = "loom.conversations"


@pytest.fixture
async def ch(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core import pg
    from server.core.ch import get_client

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(retention_state, "eligibility_delay_s", lambda: 0)
    c = get_client()
    await c.connect()
    # Each run backfills again: a marker an earlier run finished starts over.
    await backfill_store.write_marker(backfill_store.Marker(TABLE, RETENTION), ch=c)
    yield c
    await _remove_ttls(c)
    await c.disconnect()


async def _remove_ttls(ch: Any) -> None:
    """The TTL of every table a pass plans goes, not only TABLE's: a clause naming this
    test's orgs left on another table is what a later test of that table reads."""
    for target in retention_overrides.TARGETS:
        if await retention_overrides.current_ttl(ch, target.table):
            await ch.execute(f"ALTER TABLE {target.table} REMOVE TTL")


async def _directory(ch: Any, org: str, namespace: str, days: int, **times: Any) -> None:
    at = naive_utc_now() - timedelta(minutes=10)
    await ch.execute(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, retention_days,"
        " retention_changed_at, retention_lengthened_at, updated_at)"
        " VALUES ({org:String}, {ns:String}, 'a@example.com', {d:UInt16},"
        " {changed:DateTime64(3)}, {lengthened:DateTime64(3)}, now64(3))",
        params={
            "org": org,
            "ns": namespace,
            "d": days,
            "changed": times.get("changed", at),
            "lengthened": times.get("lengthened", EPOCH),
        },
        settings={"async_insert": 0},
    )


async def _old_turns(ch: Any, org: str, namespace: str, stamp: int) -> None:
    """Two turns two days old, inserted with `stamp` as a build before stamping did."""
    for i in range(2):
        await ch.execute(
            "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
            " content, ts, retention_days) VALUES ({org:String}, {ns:String}, 'a', 't',"
            " {m:String}, 'user', 'turn', now64(3) - INTERVAL 2 DAY, {s:UInt16})",
            params={"org": org, "ns": namespace, "m": f"m{i}", "s": stamp},
            settings={"async_insert": 0},
        )


async def _stamps(ch: Any, org: str) -> dict[str, set[int]]:
    rows = await ch.query_all(
        "SELECT namespace, groupUniqArray(retention_days) AS s FROM loom.conversations"
        " WHERE org = {org:String} GROUP BY namespace",
        params={"org": org},
    )
    return {str(r["namespace"]): set(r["s"]) for r in rows}


async def _backfill(ch: Any) -> None:
    marker = backfill_store.Marker(TABLE, RETENTION)
    for _ in range(120):
        found = (await backfill_store.markers(ch=ch)).get((TABLE, RETENTION), marker)
        if found.finished:
            return
        await retention_backfill.backfill_step(ch, found)
        await asyncio.sleep(0.5)
    raise AssertionError("the backfill did not finish")


async def _install_and_merge(ch: Any) -> str:
    """Install the planned clause, then merge the rows by it; returns the clause.

    The server under test reconciles this table from its own directory reads, so
    the parts' recorded expiry can come from its clause: MATERIALIZE TTL records
    the installed one first. A clause of the server's that lands meanwhile is
    installed over again."""
    for _ in range(5):
        applied = await retention_overrides.apply(settings, ch=ch, leader=True)
        assert applied >= 1
        installed = await retention_overrides.current_ttl(ch, TABLE)
        await ch.execute(f"ALTER TABLE {TABLE} MATERIALIZE TTL", settings={"mutations_sync": 2})
        await ch.execute(f"OPTIMIZE TABLE {TABLE} FINAL", settings={"optimize_throw_if_noop": 1})
        if await retention_overrides.current_ttl(ch, TABLE) == installed:
            return installed
    raise AssertionError("the server's reconcile kept replacing the clause")


@pytest.mark.asyncio
async def test_the_backfilled_clause_deletes_by_stamp_and_holds_a_lengthening(ch: Any) -> None:
    org = unique_org("restamp")
    await _directory(ch, org, "short", 1)
    await _directory(ch, org, "plain", 0)
    await _directory(ch, org, "longer", 1)
    for namespace in ("short", "plain", "longer"):
        await _old_turns(ch, org, namespace, 0)

    await _backfill(ch)
    assert await _stamps(ch, org) == {"short": {1}, "plain": {0}, "longer": {1}}
    assert TABLE in await retention_overrides.reading_stamps(settings, ch, fresh=True)

    # "longer" goes from 1 day to 30: held at the next pass, before any restamp.
    now = naive_utc_now()
    await _directory(ch, org, "longer", 30, changed=now, lengthened=now)
    await _install_and_merge(ch)
    assert await _stamps(ch, org) == {"plain": {0}, "longer": {1}}

    # The hold restamp writes 30 onto the rows written before the change, and the
    # entry leaves the hold list.
    outcome = await retention_restamp.restamp_table(
        ch,
        TABLE,
        frozenset({RETENTION}),
        TableState(TABLE),
        lightweight=frozenset({TABLE}),
        gauges=defaultdict(dict),
    )
    assert outcome.get("restamped"), outcome
    assert await _stamps(ch, org) == {"plain": {0}, "longer": {30}}
    holds = await retention_state.holds(ch, [TABLE])
    assert org not in {p.org for p in holds[TABLE].pairs}


@pytest.mark.asyncio
async def test_a_clickhouse_only_deployment_keeps_the_clause_that_names_each_namespace() -> None:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    try:
        org = unique_org("chonly")
        await _directory(c, org, "short", 1)
        await _old_turns(c, org, "short", 1)
        await _old_turns(c, org, "plain", 0)
        assert "skipped" in await retention_backfill.run_pass()
        assert "skipped" in await retention_restamp.run_pass()
        installed = await _install_and_merge(c)
        assert "multiIf" in installed and org in installed
        assert set(await _stamps(c, org)) == {"plain"}
    finally:
        await _remove_ttls(c)
        await c.disconnect()
