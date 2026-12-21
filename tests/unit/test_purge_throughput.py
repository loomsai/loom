"""The drain rate of source retention, end to end over fakes: the governance worker
removes a thousand documents a source a pass and comes back after its behind wait, even
when another source fails every pass, and the purge worker then deletes the removed
documents for good within two passes, well inside the purge-lag alert's six hours."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import catalog_leg, hold_release
from server.knowledge.workers import source_governance as shim
from server.workers import pass_context, supervisor
from server.workers.registry import worker_spec
from tests.unit.purge_worker_fakes import FakeClock, FakePurge, FakeRemovals, install
from tests.unit.source_governance_fake import ORG, GovWorld

SOURCES, ELIGIBLE = 20, 1500
PURGE_BEHIND_ALERT_S = 6 * 3600  # LoomDocumentPurgeBehind


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> GovWorld:
    world = GovWorld().install(monkeypatch)
    for n in range(SOURCES):
        src = world.source(f"calls-{n:02}", n=n + 1)
        world.retention(src, 30)
        world.docs_of(src, ELIGIBLE, days_old=40)

    async def no_release(*, stop_at: float) -> hold_release.LegResult:
        return hold_release.LegResult()

    async def no_catalog(
        *, refresh_stop_at: float, stop_at: float, reads: object
    ) -> catalog_leg.Tally:
        return catalog_leg.Tally()

    @contextlib.contextmanager
    def record_pass(_worker: str) -> Iterator[SimpleNamespace]:
        yield SimpleNamespace(outcome={})

    # The release and catalogue legs find nothing to do: the passes measure retention.
    monkeypatch.setattr(shim.hold_release, "run_pass", no_release)
    monkeypatch.setattr(shim.catalog_leg, "run_once", no_catalog)
    monkeypatch.setattr(shim, "record_pass", record_pass)
    return world


def _governance_pass(w: GovWorld) -> tuple[dict[str, int], float]:
    """One worker pass: its counts and the wait the supervisor holds before the next."""
    ctx = pass_context.begin(shim.WORKER)
    try:
        counts = asyncio.run(shim.run_pass())
    finally:
        pass_context.clear()
    wait = supervisor.next_interval_seconds(
        worker_spec(shim.WORKER), ctx, partial=bool(ctx.failures)
    )
    return counts, wait


def test_twenty_backlogged_sources_drain_in_two_passes_thirty_seconds_apart(
    w: GovWorld,
) -> None:
    first, wait = _governance_pass(w)
    assert (first["removed"], first["sources"], wait) == (20_000, SOURCES, 30)
    w.now += timedelta(seconds=wait)
    second, wait = _governance_pass(w)
    assert second["removed"] == 10_000 and wait == worker_spec(shim.WORKER).interval_seconds
    assert all(w.live(src) == [] for src in w.sources)


def test_a_source_failing_every_pass_keeps_the_behind_wait(w: GovWorld) -> None:
    broken = w.source("broken", n=99)
    w.retention(broken, 30)
    w.docs_of(broken, 10, days_old=40)
    w.failing.add("broken")
    first, wait = _governance_pass(w)
    assert first["removed"] == 20_000 and wait == 30
    w.now += timedelta(seconds=wait)
    second, _ = _governance_pass(w)
    assert second["removed"] == 10_000 and len(w.live(broken)) == 10


async def test_the_purge_deletes_what_retention_removed_in_two_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    removals, purge = FakeRemovals(clock), FakePurge(clock)
    removed = [f"zoom://calls-{n:02}/{i:05}" for n in range(SOURCES) for i in range(ELIGIBLE)]
    removals.add_removed(ORG, "legal", removed, clock.now())
    run: Any = install(monkeypatch, removals=removals, purge=purge, clock=clock)
    first = await run()
    assert [len(c["uris"]) for c in purge.calls] == [1000] * 16
    assert first.behind and first.wait == 30 and first.after[1] == "legal"
    clock.advance(first.wait)
    second = await run(first.cursor)
    assert len(purge.calls) == 30 and second.after == ["", "", "", ""] and not second.behind
    assert sum(len(c["uris"]) for c in purge.calls) == len(removed)
    assert max(first.lag + second.lag) < PURGE_BEHIND_ALERT_S
