"""A live leg draws every upstream call from its credential's budget, inside the scope the
broker opens around its runner: a 429 pauses that credential for every process until its
`Retry-After` ends, a budget that refuses reads `rate_limited` with the wait, and a budget
store that cannot answer reads `unavailable`; neither sends anything or opens the breaker.
The cache's weight bound follows the process's memory share, which the boot check of the
request-body pools reads too."""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import pytest

from server import boot
from server.clients import _vendor, upstream_draw
from server.core import upstream_budget, web_workers
from server.core.read_envelope import LegCoverage
from server.knowledge.app import live_search, source_draw
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.live.app import broker
from server.live.domain.model import EngineAnswer, Leg, LegContext, LegResult
from server.memory.app.loom_search import fanout
from server.settings import settings
from tests.fixtures.live.engine import Answer, RateLimit, ScriptedEngine
from tests.fixtures.live.registrations import leg, reach, registration
from tests.unit._search_plan import search_plan
from tests.unit.upstream_budget_fake import FakeBudgets

MIB = 1024 * 1024
GIB = 1024 * MIB


@pytest.fixture
def engine() -> ScriptedEngine:
    return ScriptedEngine()


async def test_429_reads_rate_limited_with_pause(
    engine: ScriptedEngine, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = registration()
    engine.script("live:docs", RateLimit(30), Answer(items=1))
    [limited] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach())
    assert (limited.state, limited.reason, limited.retry_after_s) == ("rate_limited", None, 30)
    # Another process: its own in-flight shares, the deployment's one budget store. Its leg
    # on the same credential sends nothing while the pause lasts.
    monkeypatch.setattr(broker, "_CAPS", broker._Caps())
    later = reach(subject="bob@example.com")
    [held] = await broker.run([leg(reg, engine)], time.monotonic() + 2, later)
    assert held.state == "rate_limited" and held.retry_after_s == 30
    assert held.stats is not None and held.stats.upstream_calls == 0
    assert engine.calls["live:docs"] == 1
    upstream_budgets.advance(30)
    [answered] = await broker.run([leg(reg, engine)], time.monotonic() + 2, later)
    assert (answered.state, answered.rows) == ("searched", 1)
    assert engine.calls["live:docs"] == 2
    assert broker._breaker(reg).state == "CLOSED"


async def test_budget_store_unavailable_sends_nothing(
    engine: ScriptedEngine, upstream_budgets: FakeBudgets
) -> None:
    upstream_budgets.down = True
    reg = registration()
    for _ in range(settings.live_breaker_failures + 1):
        [result] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach())
        assert (result.state, result.reason) == ("unavailable", None)
        assert result.stats is not None and result.stats.upstream_calls == 0
    assert engine.calls["live:docs"] == 0
    assert broker._breaker(reg).state == "CLOSED"


async def test_a_client_error_from_the_budget_store_sends_nothing(
    upstream_budgets: FakeBudgets,
) -> None:
    """A client that raises its own error from the store's failure still sent nothing."""
    upstream_budgets.down = True

    async def runner(one: Leg, ctx: LegContext) -> EngineAnswer:
        try:
            await upstream_draw.draw()
        except upstream_budget.Unavailable as e:
            raise _vendor.Unreachable("live search") from e
        return EngineAnswer()

    reg = registration()
    for _ in range(settings.live_breaker_failures + 1):
        [result] = await broker.run([leg(reg, runner)], time.monotonic() + 2, reach())
        assert (result.state, result.reason) == ("unavailable", None)
        assert result.stats is not None and result.stats.upstream_calls == 0
    assert broker._breaker(reg).state == "CLOSED"


async def test_draw_outside_scope_impossible() -> None:
    """Every runner, a caller's or Loom's own, runs inside the scope of its leg's budget,
    drawn as the caller until the leg's deadline."""
    seen: dict[str, tuple[upstream_draw.DrawScope, LegContext]] = {}

    async def runner(one: Leg, ctx: LegContext) -> EngineAnswer:
        await upstream_draw.draw("default")  # raises outside a scope
        s = upstream_draw.current()
        assert s is not None
        seen[one.id] = (s, ctx)
        return EngineAnswer()

    ch = registration("events", engine="clickhouse")
    caller = reach()
    [result] = await broker.run([leg(ch, runner)], time.monotonic() + 5, caller)
    assert result.state == "searched"
    [service] = await broker.run_service_legs(
        [leg(ch, runner, leg_id="probe")], time.monotonic() + 5
    )
    assert service.state == "searched"
    s, ctx = seen["live:events"]
    assert (s.org, s.cls, s.principal, s.deadline) == (
        "acme",
        "live",
        caller.principal,
        ctx.deadline,
    )
    assert (s.credential_id, s.upstream) == broker.budget_prefix(ch)
    assert s.max_wait_s == upstream_draw.LIVE_WAIT_S
    s, _ = seen["probe"]
    assert (s.cls, s.principal) == ("live", "service")


def test_budget_prefix_matches_the_sync_key() -> None:
    """A native leg draws on the budget its source's sync turns draw on; a registration on
    its own id under its engine."""
    source = KnowledgeSource(
        org="acme",
        namespace="ns",
        name="docs",
        kind="notion",
        source_id="s-1",
        credential_mode="connected",
        access=MIRRORED_ACCESS,
        owner_subject="asker@example.com",
        connection_id="conn-1",
    )
    one = live_search._leg(live_search._Ask(source, 3), "plan", ScriptedEngine())
    pair = broker.budget_prefix(
        one.registration, credential_id=one.credential_id, upstream=one.upstream
    )
    assert pair == source_draw.key_parts(source) == ("connection:conn-1", "notion")
    ch = registration("events", engine="clickhouse")
    assert broker.budget_prefix(ch) == (f"source:{ch.source_id}", "clickhouse")
    # A credential with no upstream draws under the registration's engine.
    assert broker.budget_prefix(ch, credential_id="sealed-1") == ("sealed-1", "clickhouse")


def _patch_memory(monkeypatch: pytest.MonkeyPatch, memory: float, workers: int) -> None:
    monkeypatch.setattr(web_workers, "memory_limit", lambda **_: memory)
    monkeypatch.setattr(settings, "web_workers", workers)
    broker.memory_share.cache_clear()
    broker._CACHE.maxweight = 0


def test_cache_bound_follows_memory_share(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage", "clickhouse")
    _patch_memory(monkeypatch, 1 * GIB, 1)
    # Nothing sets the bound before the cache's first use.
    assert broker._CACHE.maxweight == 0
    assert broker._cache().maxweight == 128 * MIB
    # It is read once: a later memory limit leaves it.
    monkeypatch.setattr(web_workers, "memory_limit", lambda **_: 4 * GIB)
    assert broker._cache().maxweight == 128 * MIB
    _patch_memory(monkeypatch, 1 * GIB, 4)
    assert broker._cache().maxweight == 32 * MIB
    _patch_memory(monkeypatch, math.inf, 1)
    assert broker._cache().maxweight == 256 * MIB


def test_process_share_halves_on_chdb(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert web_workers.process_share(2 * GIB, chdb=True, workers=4) == 1 * GIB
    assert web_workers.process_share(2 * GIB, chdb=False, workers=4) == 512 * MIB
    monkeypatch.setattr(settings, "storage", "chdb")
    _patch_memory(monkeypatch, 2 * GIB, 4)
    assert broker.memory_share() == 1 * GIB
    # The boot check judges the 512 MiB of body pools against the same 1 GiB share...
    monkeypatch.setattr(settings, "max_in_flight_body_bytes", 192 * MIB)
    monkeypatch.setattr(settings, "knowledge_upload_max_bytes", 64 * MIB)
    with caplog.at_level(logging.WARNING):
        assert boot.warn_body_pools() is False
        # ...and warns on a share of half that.
        monkeypatch.setattr(web_workers, "memory_limit", lambda **_: 1 * GIB)
        assert boot.warn_body_pools() is True


def _result(name: str, state: Any, retry_after_s: float | None) -> LegResult:
    return LegResult(
        id=f"live:{name}",
        namespace="team",
        registration_id=f"src-{name}",
        source_name=name,
        engine="native",
        operation_id="",
        credential_mode="connected",
        state=state,
        reason=None,
        rows=0,
        bytes=0,
        locators=(),
        retry_after_s=retry_after_s,
    )


async def test_section_copies_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each live leg's wait reaches its coverage leg, and the section's leg carries the
    longest."""
    legs = (
        _result("a", "rate_limited", 30.0),
        _result("b", "unavailable", 12.0),
        _result("c", "searched", None),
    )
    found = live_search.LiveResult((), time.monotonic() + 5, legs=legs)

    async def search(*_a: Any, **_kw: Any) -> live_search.LiveResult:
        return found

    monkeypatch.setattr(fanout.live_search, "search", search)
    plan = await search_plan(org="acme", namespace="team", query="plan")
    section = await fanout._LiveSection().run(plan)
    assert section.leg.retry_after_s == 30.0
    assert [(c.leg, c.retry_after_s) for c in section.legs] == [
        ("live:a", 30.0),
        ("live:b", 12.0),
        ("live:c", None),
    ]
    assert "retry_after_s" not in LegCoverage(leg="live", state="searched").model_dump(
        exclude_none=True
    )
