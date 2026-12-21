"""The retention stamps a writer puts on each row (`server/identity/app/retention_stamp.py`)
and the row stamper `ch.insert` calls (`server/core/retention_stamps.py`)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.core import pg, retention_stamps
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import retention_stamp
from server.identity.app.namespace import registry_row
from server.settings import settings
from server.storage import retention_overrides
from tests.unit.ch_fake import RecordingCH

NS_READ = "FROM loom.namespaces FINAL WHERE (org, namespace) IN"
ORG_READ = "FROM loom.org_retention FINAL WHERE org IN"


def _ch(own: dict[tuple[str, str], tuple[int, int]], orgs: dict[str, int]) -> RecordingCH:
    def namespaces(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "org": o,
                "namespace": n,
                "retention_days": own[(o, n)][0],
                "warm_days": own[(o, n)][1],
            }
            for o, n in params["keys"]
            if (o, n) in own
        ]

    def org_rows(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"org": o, "retention_days": orgs[o]} for o in params["orgs"] if o in orgs]

    return RecordingCH().on(NS_READ, namespaces).on(ORG_READ, org_rows)


@pytest.mark.asyncio
async def test_each_row_gets_its_own_namespace_and_org_stamps() -> None:
    ch = _ch({("o", "a"): (30, 7)}, {"o": 90})
    rows = [
        {"org": "o", "namespace": "a"},
        {"org": "o", "namespace": "b"},
        {"org": "p", "namespace": "c"},
    ]
    await retention_stamp.stamp_rows(ch, "loom.agent_events", rows)
    stamps = [(r["retention_days"], r["org_retention_days"], r["warm_days"]) for r in rows]
    assert stamps == [(30, 90, 7), (0, 90, 0), (0, 0, 0)]
    # one read per batch, sequentially consistent, whatever the number of rows
    assert len(ch.statements(NS_READ)) == len(ch.statements(ORG_READ)) == 1
    assert all("select_sequential_consistency = 1" in s.sql for s in ch.calls)


@pytest.mark.asyncio
async def test_a_cached_stamp_needs_no_read_and_a_forgotten_one_is_read_again() -> None:
    ch = _ch({("o", "a"): (30, 0)}, {})
    await retention_stamp.stamps({("o", "a")}, ch=ch)
    await retention_stamp.stamps({("o", "a")}, ch=ch)
    assert len(ch.statements(NS_READ)) == 1
    retention_stamp.forget("o", "a")
    await retention_stamp.stamps({("o", "a")}, ch=ch)
    assert len(ch.statements(NS_READ)) == 2


_FORGETS = {
    "namespace": lambda: retention_stamp.forget("o", "a"),
    "org": lambda: retention_stamp.forget_org("o"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("forget", sorted(_FORGETS))
async def test_a_read_under_way_across_a_forget_keeps_no_entry(forget: str) -> None:
    own = {("o", "a"): (30, 0)}
    ch = _ch(own, {})
    real = ch.query_all

    async def across(sql: str, params: Any = None, **kw: Any) -> Any:
        rows = await real(sql, params)
        if NS_READ in sql and len(ch.statements(NS_READ)) == 1:
            own[("o", "a")] = (7, 0)  # a register lands after the first read saw the row
            _FORGETS[forget]()
        return rows

    ch.query_all = across  # type: ignore[method-assign]
    assert (await retention_stamp.stamps({("o", "a")}, ch=ch))[("o", "a")].retention_days == 30
    # The next write stamps what the register wrote, not what was read before it.
    assert (await retention_stamp.stamps({("o", "a")}, ch=ch))[("o", "a")].retention_days == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("forget", sorted(_FORGETS))
async def test_a_stamp_asked_after_a_forget_does_not_wait_on_a_read_begun_before_it(
    forget: str,
) -> None:
    own = {("o", "a"): (30, 0)}
    ch = _ch(own, {})
    real = ch.query_all
    gates = [asyncio.Event(), asyncio.Event()]  # one per namespace read, in order

    async def held(sql: str, params: Any = None, **kw: Any) -> Any:
        rows = await real(sql, params)
        if NS_READ in sql:
            await gates[len(ch.statements(NS_READ)) - 1].wait()
        return rows

    ch.query_all = held  # type: ignore[method-assign]
    before = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    await asyncio.sleep(0)
    own[("o", "a")] = (7, 0)
    _FORGETS[forget]()
    after = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    await asyncio.sleep(0)
    gates[0].set()
    assert (await before)[("o", "a")].retention_days == 30
    # The read begun before the forget ended without taking the later one's place: a third
    # stamp waits on that one.
    third = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    await asyncio.sleep(0)
    gates[1].set()
    assert (await after)[("o", "a")].retention_days == 7
    assert (await third)[("o", "a")].retention_days == 7
    assert len(ch.statements(NS_READ)) == 2


@pytest.mark.asyncio
async def test_an_entry_ages_from_the_start_of_its_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read that took longer than the TTL serves its batch and is not cached, so a
    change is never served past the TTL however slow the read was."""
    clock = [1000.0]
    monkeypatch.setattr(retention_stamp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr("server.core.ttl_cache.time.monotonic", lambda: clock[0])
    ttl = settings.namespace_retention_cache_ttl_s
    ch = _ch({("o", "a"): (30, 0)}, {})
    real = ch.query_all

    async def slow(sql: str, params: Any = None, **kw: Any) -> Any:
        clock[0] += ttl + 1
        return await real(sql, params)

    ch.query_all = slow  # type: ignore[method-assign]
    got = await retention_stamp.stamps({("o", "a")}, ch=ch)
    assert got[("o", "a")].retention_days == 30
    await retention_stamp.stamps({("o", "a")}, ch=ch)
    assert len(ch.statements(NS_READ)) == 2


@pytest.mark.asyncio
async def test_a_failed_read_fails_the_write_and_caches_nothing() -> None:
    class Down(RecordingCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            raise ConnectionError("down")

    rows = [{"org": "o", "namespace": "a"}]
    with pytest.raises(ConnectionError):
        await retention_stamp.stamp_rows(Down(), "loom.memory", rows)
    assert "retention_days" not in rows[0]
    assert len(retention_stamp._CACHE) == 0 and not retention_stamp._INFLIGHT


@pytest.mark.asyncio
async def test_concurrent_misses_for_one_key_share_one_read() -> None:
    gate = asyncio.Event()
    ch = _ch({("o", "a"): (30, 0)}, {})
    real = ch.query_all

    async def held(sql: str, params: Any = None, **kw: Any) -> Any:
        await gate.wait()
        return await real(sql, params)

    ch.query_all = held  # type: ignore[method-assign]
    first = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    await asyncio.sleep(0)
    second = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    await asyncio.sleep(0)
    gate.set()
    assert (await first) == (await second)
    assert len(ch.statements(NS_READ)) == 1


@pytest.mark.asyncio
async def test_a_cancelled_waiter_leaves_the_shared_read_to_the_others() -> None:
    gate = asyncio.Event()
    ch = _ch({("o", "a"): (30, 0), ("o", "b"): (7, 0)}, {})
    real = ch.query_all

    async def held(sql: str, params: Any = None, **kw: Any) -> Any:
        await gate.wait()
        return await real(sql, params)

    ch.query_all = held  # type: ignore[method-assign]
    first = asyncio.ensure_future(retention_stamp.stamps({("o", "a"), ("o", "b")}, ch=ch))
    await asyncio.sleep(0)
    second = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    third = asyncio.ensure_future(retention_stamp.stamps({("o", "b")}, ch=ch))
    await asyncio.sleep(0)
    second.cancel()
    await asyncio.sleep(0)
    gate.set()
    got = await first
    assert got[("o", "a")].retention_days == 30
    assert (await third)[("o", "b")].retention_days == 7
    with pytest.raises(asyncio.CancelledError):
        await second
    assert len(ch.statements(NS_READ)) == 1


@pytest.mark.asyncio
async def test_a_waiter_reads_for_itself_when_the_leader_is_cancelled() -> None:
    gate = asyncio.Event()
    ch = _ch({("o", "a"): (30, 0)}, {})
    real = ch.query_all

    async def held(sql: str, params: Any = None, **kw: Any) -> Any:
        await gate.wait()
        return await real(sql, params)

    ch.query_all = held  # type: ignore[method-assign]
    leader = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    await asyncio.sleep(0)
    waiter = asyncio.ensure_future(retention_stamp.stamps({("o", "a")}, ch=ch))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    gate.set()
    assert (await waiter)[("o", "a")].retention_days == 30
    assert not retention_stamp._INFLIGHT
    # the cancelled leader never sent its read; this is the waiter's
    assert len(ch.statements(NS_READ)) == 1


@pytest.mark.asyncio
async def test_long_keys_are_read_in_lists_that_fit_one_form_field() -> None:
    keys = {("o" * 2048, f"ns{i}") for i in range(600)}
    ch = _ch({}, {})
    await retention_stamp.stamps(keys, ch=ch)
    reads = ch.statements(NS_READ)
    assert len(reads) > 1
    assert sum(len(s.params["keys"]) for s in reads) == len(keys)


@pytest.mark.asyncio
async def test_an_insert_into_a_stamped_table_without_a_stamper_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retention_stamps, "_stamper", None)
    with pytest.raises(RuntimeError, match="no retention stamper"):
        await retention_stamps.stamp_rows(None, "loom.conversations", [{"org": "o"}])
    await retention_stamps.stamp_rows(None, "loom.audit_log", [{"org": "o"}])  # not stamped


async def test_inserts_inside_read_ahead_take_its_stamps_and_send_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A block that holds a pooled Postgres connection through its inserts reads their
    stamps first: an insert of a namespace it read reads nothing, and its attempts start
    by that read plus the cap. Another namespace is read as before."""
    reads: list[list[tuple[str, str]]] = []

    async def stamper(_ch: Any, _table: str, rows: list[dict[str, Any]]) -> float:
        reads.append([(r["org"], r["namespace"]) for r in rows])
        for r in rows:
            r.update(retention_days=7, org_retention_days=30, warm_days=len(reads))
        return 100.0 * len(reads)

    monkeypatch.setattr(retention_stamps, "_stamper", stamper)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    cap = retention_stamps.cache_cap_s()
    async with retention_stamps.read_ahead(None, [{"org": "o", "namespace": "n"}] * 2):
        rows = [{"org": "o", "namespace": "n", "memory_key": k} for k in "ab"]
        assert await retention_stamps.stamp_rows(None, "loom.memory_embeddings", rows) == 100 + cap
        other = [{"org": "o", "namespace": "m"}]
        assert await retention_stamps.stamp_rows(None, "loom.memory", other) == 200 + cap
    assert reads == [[("o", "n")], [("o", "m")]]
    stamps = {"retention_days": 7, "org_retention_days": 30, "warm_days": 1}
    assert rows == [{"org": "o", "namespace": "n", "memory_key": k, **stamps} for k in "ab"]
    assert other == [{"org": "o", "namespace": "m", **stamps, "warm_days": 2}]
    after = [{"org": "o", "namespace": "n"}]
    assert await retention_stamps.stamp_rows(None, "loom.memory", after) == 300 + cap


def test_the_stamped_tables_are_the_managed_tables_but_the_audit_log() -> None:
    managed = {t.table for t in retention_overrides.TARGETS if t.per_namespace}
    assert retention_stamps.STAMPED_TABLES == managed - {"loom.audit_log"}


async def test_the_usage_events_take_no_stamps(monkeypatch: pytest.MonkeyPatch) -> None:
    """One global window: no stamp to backfill or read, and an insert with no stamper
    registered sends no stamp column."""
    table = "loom.memory_usage_events"
    assert not retention_overrides.namespace_retention_applies(table)
    assert retention_overrides.stamp_targets(table, frozenset({table})) == frozenset()
    monkeypatch.setattr(retention_stamps, "_stamper", None)
    rows = [{"org": "o", "namespace": "n"}]
    await retention_stamps.stamp_rows(None, table, rows)
    assert rows == [{"org": "o", "namespace": "n"}]


def test_namespace_retention_follows_the_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    applies = retention_overrides.namespace_retention_applies
    assert not applies("loom.audit_log")
    assert applies("loom.memory") and applies("loom.conversations") and applies("loom.chunks")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert not applies("loom.memory") and not applies("loom.chunks")
    assert applies("loom.agent_events") and applies("loom.conversations")


def test_a_table_name_in_the_configured_database_is_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_database", "loom_prod")
    assert retention_stamps.stamped("loom_prod.conversations")
    assert retention_stamps.stamped("loom.conversations") and retention_stamps.stamped("chunks")
    assert not retention_stamps.stamped("loom_prod.audit_log")


def test_a_lowering_is_judged_against_the_org_and_table_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lowers = retention_overrides.lowers_retention
    assert lowers(settings, 0, 30, 0)  # forever to 30 days
    assert not lowers(settings, 30, 0, 0)  # back to forever
    assert not lowers(settings, 30, 365, 0)
    assert not lowers(settings, 0, 30, 30)  # the org default already kept 30 days
    assert lowers(settings, 0, 30, 90)
    monkeypatch.setattr(settings, "retention_conversations_days", 10)
    assert lowers(settings, 30, 0, 0)  # the cleared override falls back to 10 days


def _register(**fields: Any) -> NamespaceRegisterInput:
    return NamespaceRegisterInput(org="o", namespace="team", owner_email="a@example.com", **fields)


def test_a_change_of_retention_records_when_and_whether_it_lowered() -> None:
    now = datetime(2026, 1, 1)
    later = datetime(2026, 1, 2)
    fresh = registry_row(_register(), None, now)
    assert fresh["retention_changed_at"] == fresh["retention_lowered_at"] == retention_stamps.EPOCH
    lowered = registry_row(_register(retention_days=30), fresh, now, retention_lowered=True)
    assert lowered["retention_changed_at"] == lowered["retention_lowered_at"] == now
    stored = {**fresh, **lowered}
    longer = registry_row(_register(retention_days=365), stored, later)
    assert longer["retention_changed_at"] == later
    assert longer["retention_lowered_at"] == now
    stored = {**stored, **longer}
    same = registry_row(_register(retention_days=365, title="t"), stored, datetime(2026, 1, 3))
    assert same["retention_changed_at"] == later
    warm = registry_row(_register(warm_days=7), stored, datetime(2026, 1, 4))
    assert warm["retention_changed_at"] == datetime(2026, 1, 4)
    assert warm["retention_lowered_at"] == now
