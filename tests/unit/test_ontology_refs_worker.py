"""The vocabulary ref worker's two registry rows: the follow (`ontology_code_refs`) and
the hourly reconcile pass (`ontology_code_refs_reconcile`) run one module as two loops,
each on its own interval and deadline, and both name the functions that pick their orgs.

A defect these fail on: a row on the other's interval, so the reconcile pass runs every
minute or the follow hourly; a pass that runs to the supervisor's cut instead of ending
before it; one row running both legs, so a reconcile backlog holds the follow back."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.code.app import memory_links as code
from server.identity.app import ontology_refs, ontology_refs_pass
from server.identity.workers import ontology_refs as worker
from server.settings import settings
from server.workers.registry import ORG_PICKS, worker_spec

FOLLOW, RECONCILE = "ontology_code_refs", "ontology_code_refs_reconcile"


@pytest.fixture(autouse=True)
def no_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refresh() -> None:
        return None

    monkeypatch.setattr(code, "refresh_repos", refresh)


def test_the_two_rows_run_their_own_pass_on_their_own_interval_and_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ontology_code_refs_interval_seconds", 45)
    monkeypatch.setattr(settings, "ontology_code_refs_reconcile_interval_seconds", 1_800)
    monkeypatch.setattr(settings, "ontology_code_refs_max_pass_seconds", 90.0)
    follow, reconcile = worker_spec(FOLLOW), worker_spec(RECONCILE)
    assert (follow.pass_callable, reconcile.pass_callable) == (
        worker.run_pass,
        worker.run_reconcile_pass,
    )
    assert (follow.interval_seconds, reconcile.interval_seconds) == (45, 1_800)
    assert (follow.max_pass_seconds, reconcile.max_pass_seconds) == (90.0, 300.0)
    # each workers pod follows the mirrors it holds; the reconcile reads no mirror
    assert follow.sharded and not reconcile.sharded
    assert {FOLLOW, RECONCILE} <= ORG_PICKS.keys()


async def test_each_pass_ends_before_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """At 0.9 of its deadline, so the pass returns before the supervisor cuts it."""
    left: dict[str, float] = {}

    async def follow_all(result: Any, *, until: float) -> None:
        left["follow"] = until - time.monotonic()
        result.flagged = 1

    async def reconcile(result: Any, *, until: float) -> None:
        left["reconcile"] = until - time.monotonic()
        result.inserted = 2

    monkeypatch.setattr(settings, "ontology_code_refs_max_pass_seconds", 100.0)
    monkeypatch.setattr(ontology_refs_pass, "follow_all", follow_all)
    monkeypatch.setattr(ontology_refs, "reconcile", reconcile)
    followed = await worker.run_pass()
    reconciled = await worker.run_reconcile_pass()
    assert 89.0 < left["follow"] <= 90.0
    assert 269.0 < left["reconcile"] <= 270.0
    assert (followed["flagged"], reconciled["inserted"]) == (1, 2)


async def test_two_registry_rows_run_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reconcile pass still running: follow passes start and finish beside it."""
    released = asyncio.Event()
    followed: list[float] = []

    async def reconcile(result: Any, *, until: float) -> None:
        await released.wait()

    async def follow_all(result: Any, *, until: float) -> None:
        followed.append(until)

    monkeypatch.setattr(ontology_refs, "reconcile", reconcile)
    monkeypatch.setattr(ontology_refs_pass, "follow_all", follow_all)
    running = asyncio.create_task(worker_spec(RECONCILE).pass_callable())
    await asyncio.sleep(0)
    for _ in range(2):
        await asyncio.wait_for(worker_spec(FOLLOW).pass_callable(), timeout=5)
    assert len(followed) == 2 and not running.done()
    released.set()
    await running
