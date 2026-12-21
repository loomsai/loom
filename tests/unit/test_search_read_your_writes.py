"""Read-your-writes for memory.search.

An empty pool right after a write is what a lagging ClickHouse Cloud replica
looks like. The search pays one more pass with sequential consistency only
then; the scope stamps the setting on every statement it issues."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.search as search_package
from server.core import namespace_write_marks, pg
from server.core.ch import query_settings, sequential_reads, sequential_reads_active
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.ask.prompts import _AFFECT_SYSTEM, _COUNT_SYSTEM, _OPTIONS_SYSTEM
from server.memory.app.search.budget import SearchBudget
from server.memory.app.search.consistency import (
    _consistency_reread,
    _fresh_namespace_reread,
    _sequential_retry_wanted,
    _wall_left_or_noted,
)
from server.observability import degradations


def test_scope_stamps_sequential_consistency_on_queries_inside_only() -> None:
    assert "select_sequential_consistency" not in query_settings()
    assert not sequential_reads_active()
    with sequential_reads():
        assert sequential_reads_active()
        assert query_settings()["select_sequential_consistency"] == 1
        # A caller's explicit value wins over the scope.
        assert (
            query_settings({"select_sequential_consistency": 0})["select_sequential_consistency"]
            == 0
        )
        # Other per-query settings are kept next to it.
        assert query_settings({"max_threads": 2})["max_threads"] == 2
    assert not sequential_reads_active()
    assert "select_sequential_consistency" not in query_settings()


def test_scope_survives_an_exception_and_tasks_inherit_it() -> None:
    with pytest.raises(RuntimeError), sequential_reads():
        raise RuntimeError("leg failed")
    assert not sequential_reads_active()

    async def probe() -> bool:
        return sequential_reads_active()

    async def main() -> tuple[bool, bool]:
        with sequential_reads():
            inside = await asyncio.wait_for(probe(), timeout=1)
        outside = await asyncio.wait_for(probe(), timeout=1)
        return inside, outside

    assert asyncio.run(main()) == (True, False)


def test_retry_only_on_an_empty_pool_once_with_the_flag() -> None:
    base = dict(pool_empty=True, already_sequential=False, enabled=True)
    assert _sequential_retry_wanted(**base)
    assert not _sequential_retry_wanted(**{**base, "pool_empty": False})
    assert not _sequential_retry_wanted(**{**base, "already_sequential": True})
    assert not _sequential_retry_wanted(**{**base, "enabled": False})


def test_the_wall_allows_a_reread_only_above_50_ms_left(monkeypatch: pytest.MonkeyPatch) -> None:
    budget = SearchBudget(max_wall_ms=1_000)
    monkeypatch.setattr(budget, "wall_left_s", lambda: 0.05)
    assert not _wall_left_or_noted(budget)
    monkeypatch.setattr(budget, "wall_left_s", lambda: 0.051)
    assert _wall_left_or_noted(budget)


def test_option_answers_begin_with_the_chosen_letter() -> None:
    # The bench reads the FIRST standalone letter; an answer that names the
    # runner-up before the choice ("Fear … runner-ups B/C fail … D") is
    # scored as the runner-up. Every options-bearing mode says letter first.
    for prompt in (_OPTIONS_SYSTEM, _COUNT_SYSTEM, _AFFECT_SYSTEM):
        assert "BEGINS with" in prompt
    for prompt in (_OPTIONS_SYSTEM, _AFFECT_SYSTEM):
        assert (
            "runner-up letter is never written before it" in prompt
            or "never name a runner-up letter before" in prompt
        )
    assert "'ANSWER: D) Fear" in _AFFECT_SYSTEM
    assert "'ANSWER: D) 3" in _COUNT_SYSTEM


def test_fresh_hit_reread_fires_only_for_a_just_ingested_hit() -> None:
    from datetime import datetime, timedelta

    from server.memory.app.search.consistency import (
        _fresh_hit_reread_wanted,
        _newest_hit_age_s,
    )

    class _H:
        def __init__(self, created_at: str) -> None:
            self.created_at = created_at

    now = datetime(2026, 9, 12, 12, 0, 0)
    fresh = _H((now - timedelta(seconds=3)).strftime("%Y-%m-%d %H:%M:%S"))
    old = _H((now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"))
    unknown = _H("")
    epoch = _H("1970-01-01 00:00:00")
    assert _newest_hit_age_s([old, fresh], now=now) == 3.0
    assert _newest_hit_age_s([unknown, epoch], now=now) == float("inf")

    class _Now(_H):
        pass

    # The predicate uses wall-clock now; a hit stamped this second is fresh.
    from datetime import UTC

    just_now = _H(datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"))
    base = dict(already_sequential=False, enabled=True, window_s=20.0)
    assert _fresh_hit_reread_wanted([just_now], **base)
    assert not _fresh_hit_reread_wanted([old], **base)
    assert not _fresh_hit_reread_wanted([], **base)
    assert not _fresh_hit_reread_wanted([just_now], **{**base, "already_sequential": True})
    assert not _fresh_hit_reread_wanted([just_now], **{**base, "enabled": False})
    assert not _fresh_hit_reread_wanted([just_now], **{**base, "window_s": 0.0})


def test_a_spent_wall_budget_reads_as_spent() -> None:
    """`remaining_wall_s` is floored at 0.1 s for wait_for, so the re-read gates read
    `wall_left_s`, which goes to zero."""
    budget = SearchBudget(max_wall_ms=0)
    assert budget.remaining_wall_s() == 0.1
    assert budget.wall_left_s() <= 0


def _empty_pass_ctx(budget_ms: int, **input_attrs: object) -> object:
    input = MemorySearchInput(org="o", namespace="n", agent="a", query="q")
    for name, value in input_attrs.items():
        setattr(input, name, value)
    return SimpleNamespace(
        input=input,
        search_budget=SearchBudget(max_wall_ms=budget_ms),
        namespaces=["n"],
    )


def _hit_aged(age_s: float) -> object:
    from datetime import timedelta

    from server.core.datetimes import naive_utc_now

    created = naive_utc_now() - timedelta(seconds=age_s)
    return SimpleNamespace(created_at=created.strftime("%Y-%m-%d %H:%M:%S"))


_SPENT = "memory.search: read_your_writes_unchecked (the wall budget was spent)"


def _reread_on_a_spent_wall(
    monkeypatch: pytest.MonkeyPatch,
    hit_ages_s: list[float],
    *,
    enabled: bool = True,
    **input_attrs: object,
) -> list[str]:
    """`_consistency_reread` over hits of these ages with no wall left: the notes it
    leaves. It must not start a re-read."""
    calls: list[object] = []

    async def search(inp: object) -> object:
        calls.append(inp)
        raise RuntimeError("a re-read ran on a spent budget")

    async def one_pass() -> list[str]:
        degradations.begin()
        ctx = _empty_pass_ctx(0, **input_attrs)
        hits = [_hit_aged(age) for age in hit_ages_s]
        assert await _consistency_reread(ctx, hits) is None  # type: ignore[arg-type]
        return degradations.current()

    monkeypatch.setattr(search_package, "handle_memory_search", search)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: enabled)
    notes = asyncio.run(one_pass())
    assert calls == []
    return notes


def test_the_empty_pool_retry_skips_a_spent_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _reread_on_a_spent_wall(monkeypatch, []) == [_SPENT]


def test_the_fresh_hit_reread_skips_a_spent_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _reread_on_a_spent_wall(monkeypatch, [1.0]) == [_SPENT]


@pytest.mark.parametrize(
    "hit_ages_s, enabled, input_attrs",
    [
        ([7200.0], True, {}),  # no hit within the window
        ([], False, {}),  # read-your-writes off
        ([1.0], False, {}),
        ([], True, {"_pass_depth": 1}),  # a pass memory.search already re-entered
        ([], True, {"_merged_into_parent": True}),
    ],
)
def test_a_spent_wall_notes_nothing_when_no_reread_is_wanted(
    monkeypatch: pytest.MonkeyPatch,
    hit_ages_s: list[float],
    enabled: bool,
    input_attrs: dict[str, object],
) -> None:
    notes = _reread_on_a_spent_wall(monkeypatch, hit_ages_s, enabled=enabled, **input_attrs)
    assert notes == []


@pytest.mark.parametrize("hit_ages_s", [[], [1.0]])
def test_a_spent_wall_notes_nothing_inside_a_sequential_read(
    monkeypatch: pytest.MonkeyPatch, hit_ages_s: list[float]
) -> None:
    with sequential_reads():
        assert _reread_on_a_spent_wall(monkeypatch, hit_ages_s) == []


def test_a_failed_retry_keeps_the_first_pass(monkeypatch) -> None:
    async def search(inp: object) -> object:
        raise RuntimeError("replica unavailable")

    monkeypatch.setattr(search_package, "handle_memory_search", search)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    assert asyncio.run(_consistency_reread(_empty_pass_ctx(60_000), [])) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("served", [True, False])
def test_a_pass_names_the_notes_of_the_pass_it_serves(monkeypatch, served: bool) -> None:
    """An adopted retry's answer is served: its notes replace the first pass's. A retry that
    fails is thrown away with its notes; the first pass's stand, and the failure is named."""
    first = "memory.search: lexical_leg_dropped (DatabaseError)"
    retried = "memory.search: chunk_leg_dropped (TimeoutError)"

    async def search(inp: object) -> object:
        degradations.partial("memory.search", "chunk_leg_dropped", TimeoutError())
        if not served:
            raise RuntimeError("replica unavailable")
        return SimpleNamespace(results=["hit"], retrieval_work={})

    async def one_pass() -> tuple[object, list[str]]:
        degradations.begin()
        degradations.partial("identity", "repo_gate_unverified")  # the caller's, before it
        with degradations.unit():  # as handle_memory_search runs a pass
            degradations.partial("memory.search", "lexical_leg_dropped", "DatabaseError")
            out = await _consistency_reread(_empty_pass_ctx(60_000), [])  # type: ignore[arg-type]
        return out, degradations.current()

    monkeypatch.setattr(search_package, "handle_memory_search", search)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    out, notes = asyncio.run(one_pass())
    assert (out is not None) is served
    unchecked = "memory.search: read_your_writes_unchecked (RuntimeError)"
    expected = [retried] if served else [first, unchecked]
    assert notes == ["identity: repo_gate_unverified", *expected]


def test_a_served_retry_carries_its_mark_to_the_pass(monkeypatch) -> None:
    """The retry's scoped list is restored as it stands: an `unkeepable` mark set in the
    re-read the pass serves keeps the pass's unit out of its caches, though it names
    nothing."""

    async def search(inp: object) -> object:
        degradations.unkeepable()
        return SimpleNamespace(results=["hit"], retrieval_work={})

    async def one_pass() -> tuple[object, bool, list[str]]:
        degradations.begin()
        with degradations.unit():  # as handle_memory_search runs a pass
            out = await _consistency_reread(_empty_pass_ctx(60_000), [])  # type: ignore[arg-type]
            return out, degradations.keepable(), degradations.current()

    monkeypatch.setattr(search_package, "handle_memory_search", search)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    out, keepable, notes = asyncio.run(one_pass())
    assert out is not None and not keepable and notes == []


# Under the Postgres authority the search's gap read decides read-your-writes
# (tests/unit/test_search_overlay.py): no write key, no fresh-hit re-read.


def _reread_under_postgres(
    monkeypatch: pytest.MonkeyPatch, hits: list[object]
) -> tuple[Any, list[object], list[str]]:
    """`_consistency_reread` under Postgres with wall time left: its answer, the re-reads
    it started and the notes it left."""
    calls: list[object] = []

    async def search(inp: object) -> object:
        calls.append(inp)
        return SimpleNamespace(results=["hit"], retrieval_work={})

    async def one_pass() -> tuple[Any, list[str]]:
        degradations.begin()
        out = await _consistency_reread(_empty_pass_ctx(60_000), hits)  # type: ignore[arg-type]
        return out, degradations.current()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(search_package, "handle_memory_search", search)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    out, notes = asyncio.run(one_pass())
    return out, calls, notes


def test_under_postgres_a_fresh_hit_runs_no_reread(monkeypatch: pytest.MonkeyPatch) -> None:
    out, calls, notes = _reread_under_postgres(monkeypatch, [_hit_aged(1.0)])
    assert out is None and calls == [] and notes == []


def test_under_postgres_an_empty_pool_still_retries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    out, calls, _ = _reread_under_postgres(monkeypatch, [])
    assert len(calls) == 1
    assert out is not None and out.retrieval_work == {"read_your_writes_retry": True}


class _FreshKeys:
    """A ClickHouse client whose every read finds the namespace's write key just set."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def query_one(self, sql: str, params: object = None) -> dict[str, int]:
        self.statements.append(sql)
        return {"n": 1}


def _fresh_key(monkeypatch: pytest.MonkeyPatch, *, postgres: bool) -> _FreshKeys:
    keys = _FreshKeys()
    namespace_write_marks._reset_for_tests()  # no unflushed mark answers for the key
    monkeypatch.setattr(namespace_write_marks, "_default_client", lambda: keys)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    return keys


def _search() -> MemorySearchInput:
    return MemorySearchInput(org="o", namespace="n", agent="a", query="q")


def test_under_postgres_a_search_reads_no_write_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """No statement names the key, and the pass carries on."""
    keys = _fresh_key(monkeypatch, postgres=True)
    assert asyncio.run(_fresh_namespace_reread(_search())) is None
    assert keys.statements == []


def test_on_clickhouse_alone_a_fresh_write_key_reenters_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control: a key just set re-enters the whole search sequentially."""
    keys = _fresh_key(monkeypatch, postgres=False)

    async def reentered(inp: object) -> object:
        assert sequential_reads_active()
        return SimpleNamespace(retrieval_work={})

    monkeypatch.setattr(search_package, "handle_memory_search", reentered)
    out = asyncio.run(_fresh_namespace_reread(_search()))
    assert out is not None and out.retrieval_work == {"read_your_writes_window": True}
    assert any(namespace_write_marks.KEYS_TABLE in s for s in keys.statements)
