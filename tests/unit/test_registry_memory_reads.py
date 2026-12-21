"""The memory plane's reads of the namespace settings: under the Postgres authority each
reads the registry's Postgres head and sends no ClickHouse statement on its mirror; under
ClickHouse-only each sends its ClickHouse statement and opens no Postgres connection. The
SQL itself runs in tests/integration/test_registry_settings_pg.py."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.core import ch, grant_cache, pg
from server.core.registry_snapshots import NamedEntries
from server.core.ttl_cache import TtlCache
from server.memory.app import (
    classify,
    coverage_sweep_gate,
    namespace_retrieval_defaults,
    proposals,
    rerank,
)
from server.memory.store import code_links, conflicts, curator, reminders, review_gate
from tests.unit._registry_seams import Seams, install
from tests.unit.clock_fake import ManualClock

# review_gate.read is the real read here, not the suite's all-off stand-in.
pytestmark = pytest.mark.review_gate

ORG = "acme"


def _clear_caches() -> None:
    namespace_retrieval_defaults.clear_cache()
    coverage_sweep_gate.invalidate()
    proposals._POLICY_CACHE.clear()


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seams]:
    out = install(monkeypatch)
    _clear_caches()
    yield out
    _clear_caches()


def _reads() -> dict[str, Callable[[], Awaitable[Any]]]:
    client = ch.get_client()
    return {
        "classify.get_namespace_classify_config": lambda: classify.get_namespace_classify_config(
            ORG, "ns"
        ),
        "rerank.get_namespace_rerank_config": lambda: rerank.get_namespace_rerank_config(ORG, "ns"),
        "namespace_retrieval_defaults.resolve": lambda: namespace_retrieval_defaults.resolve(
            ORG, "ns"
        ),
        "proposals.policy_for": lambda: proposals.policy_for(ORG, "ns"),
        "coverage_sweep_gate.resolve": lambda: coverage_sweep_gate.resolve(ORG, "ns"),
        "review_gate.read": lambda: review_gate.read(client, ORG, ["ns"]),
        "conflicts.namespace_write_row": lambda: conflicts.namespace_write_row(ORG, "ns"),
        "code_links.code_change_policies": lambda: code_links.code_change_policies(ORG, ["ns"]),
        "curator.opted_in": lambda: curator.opted_in(limit=10, refused=["gone"]),
        "curator.pass_mode": lambda: curator.pass_mode(ORG, "ns"),
        "reminders.named_inboxes": lambda: reminders.named_inboxes(("", ""), 10),
        "reminders.reminder_inbox": lambda: reminders.reminder_inbox(ORG, "ns"),
    }


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_postgres_each_read_asks_the_head(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    await _reads()[name]()
    assert seams.registry_reads() == []
    assert any("FROM loom.namespaces" in sql for sql in seams.pg), seams.pg


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_clickhouse_only_each_read_sends_its_statement(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await _reads()[name]()
    assert seams.pg == []
    assert seams.registry_reads(), seams.ch


async def test_the_scheduled_passes_read_the_head_rows_they_select(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"org": ORG, "namespace": "ns", "curator_mode": "assist"}]
    assert await curator.opted_in(limit=10, refused=[]) == [
        {"org": ORG, "namespace": "ns", "mode": "assist"}
    ]
    assert await curator.pass_mode(ORG, "ns") == "assist"
    seams.rows = [{"org": ORG, "namespace": "ns", "reminder_inbox": "ops"}]
    assert await reminders.named_inboxes(("", ""), 10) == [(ORG, "ns", "ops")]
    assert await reminders.reminder_inbox(ORG, "ns") == "ops"
    seams.rows = []
    assert await curator.pass_mode(ORG, "ns") == curator.MODE_OFF
    assert await reminders.reminder_inbox(ORG, "ns") == ""
    assert seams.registry_reads() == []


async def test_the_review_rule_of_a_name_the_head_lacks_is_empty(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"namespace": "ns", "review_policy": "required"}]
    rules = await review_gate.read(ch.get_client(), ORG, ["ns", "other"])
    assert rules == {"ns": "required", "other": ""}
    assert seams.registry_reads() == []


# Each cached setting: its read, a head row and the row a write in another process left.
_CACHED: dict[str, tuple[Callable[[], Awaitable[Any]], dict[str, Any], dict[str, Any]]] = {
    "retrieval_defaults": (
        lambda: namespace_retrieval_defaults.resolve(ORG, "ns"),
        {"retrieval_defaults": '{"top_k":5}'},
        {"retrieval_defaults": '{"top_k":9}'},
    ),
    "coverage_sweep": (
        lambda: coverage_sweep_gate.resolve(ORG, "ns"),
        {"coverage_sweep": True},
        {"coverage_sweep": False},
    ),
    "proposal_policy": (
        lambda: proposals.policy_for(ORG, "ns"),
        {"proposal_policy": '{"mode":"auto"}'},
        {"proposal_policy": '{"mode":"manual"}'},
    ),
}


@pytest.mark.parametrize("name", sorted(_CACHED))
async def test_a_cached_setting_a_notice_names_is_read_again(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    read, before, after = _CACHED[name]
    seams.rows = [before]
    first = await read()
    seams.rows = [after]
    assert await read() == first  # cached
    grant_cache._namespace_changed("another-org", "ns")
    assert await read() == first
    grant_cache._namespace_changed(ORG, "ns")
    changed = await read()
    assert changed != first
    seams.rows = [before]
    grant_cache._namespace_changed(ORG, None)  # a move that names no row
    assert await read() == first


@pytest.mark.parametrize("name", sorted(_CACHED))
async def test_a_cached_read_that_heard_a_change_keeps_nothing(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    read, before, after = _CACHED[name]
    seams.rows = [before]
    # A write commits while the first read runs.
    seams.during_read = lambda: grant_cache._namespace_changed(ORG, "ns")
    first = await read()
    seams.during_read = lambda: None
    seams.rows = [after]
    assert await read() != first


@pytest.mark.parametrize("name", sorted(_CACHED))
async def test_a_cached_read_across_a_register_in_this_process_keeps_nothing(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ClickHouse-only no notice arrives: what `namespace.register` does to this
    process's caches after its write (a drop, or the retrieval defaults' refresh) voids a
    read begun before it."""
    from server.identity.app.namespace import _forget_cached_settings

    monkeypatch.setattr(pg, "enabled", lambda: False)
    read, before, after = _CACHED[name]
    seams.answers = {"loom.namespaces": [before]}

    def register() -> None:  # lands after the first read saw `before`
        seams.during_read = lambda: None
        seams.answers = {"loom.namespaces": [after]}
        namespace_retrieval_defaults.note_registered(ORG, "ns", after)
        _forget_cached_settings(ORG, "ns")

    seams.during_read = register
    first = await read()
    assert await read() != first
    # The read after the register, where one is sent, may reach a replica its insert has
    # not unless it is sequential.
    assert all(seams.sequential[1:]), seams.sequential


async def test_under_postgres_a_registration_leaves_the_defaults_to_the_head(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process's later write was heard while this one's register finished: the
    row this process wrote is not cached over it."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"retrieval_defaults": '{"top_k":5}'}]
    grant_cache._namespace_changed(ORG, "ns")
    namespace_retrieval_defaults.note_registered(ORG, "ns", {"retrieval_defaults": '{"top_k":3}'})
    assert await namespace_retrieval_defaults.resolve(ORG, "ns") == {"top_k": 5}


def test_a_move_that_names_no_row_drops_only_its_orgs_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(grant_cache, "_namespace_hooks", [])
    entries: NamedEntries[int] = NamedEntries(TtlCache(60.0, name="test.named_entries"))
    entries.put((ORG, "a"), 1, entries.before_read(ORG))
    entries.put(("other", "a"), 2, entries.before_read("other"))
    grant_cache._namespace_changed(ORG, None)
    assert entries.get((ORG, "a")) is None
    assert entries.get(("other", "a")) == 2
    entries.put((ORG, "a"), 3, entries.before_read(ORG))
    assert entries.get((ORG, "a")) == 3


# Drops in the cache that are no notice of ORG: only the cache's drop count moves.
_DROPS: dict[str, Callable[[NamedEntries[int]], None]] = {
    "this process's": lambda entries: entries.pop((ORG, "a")),
    "a notice naming another org's namespace": lambda _: grant_cache._namespace_changed(
        "other", "x"
    ),
}


@pytest.mark.parametrize("drop", sorted(_DROPS))
def test_a_put_from_a_read_begun_before_a_drop_in_the_cache_keeps_nothing(
    drop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(grant_cache, "_namespace_hooks", [])
    entries: NamedEntries[int] = NamedEntries(TtlCache(60.0, name="test.named_entries"))
    before = entries.before_read(ORG)
    _DROPS[drop](entries)
    entries.put((ORG, "a"), 1, before)
    assert entries.get((ORG, "a")) is None
    entries.put((ORG, "a"), 2, entries.before_read(ORG))
    assert entries.get((ORG, "a")) == 2


def test_an_entry_lives_its_ttl_from_its_reads_start(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr("server.core.ttl_cache.time.monotonic", clock.monotonic)
    monkeypatch.setattr(grant_cache, "_namespace_hooks", [])
    entries: NamedEntries[int] = NamedEntries(TtlCache(60.0, name="test.named_entries"))
    before = entries.before_read(ORG)
    clock.advance(59.0)  # the read
    entries.put((ORG, "a"), 1, before)
    assert entries.get((ORG, "a")) == 1
    clock.advance(1.0)
    assert entries.get((ORG, "a")) is None


def test_entries_a_nameless_move_voided_leave_without_counting_as_evictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(grant_cache, "_namespace_hooks", [])
    cache: TtlCache[tuple[str, str], tuple[int, int]] = TtlCache(
        60.0, name="test.named_entries", maxsize=4
    )
    entries: NamedEntries[int] = NamedEntries(cache)
    for i in range(4):
        entries.put((ORG, f"n{i}"), i, entries.before_read(ORG))
    grant_cache._namespace_changed(ORG, None)
    for i in range(4):
        entries.put(("other", f"n{i}"), i, entries.before_read("other"))
    assert cache.evicted == 0 and len(cache) == 4
    assert [entries.get(("other", f"n{i}")) for i in range(4)] == [0, 1, 2, 3]
