"""The document anchor worker's two registry rows: the follow pass (`code_doc_anchors`)
and the reconcile pass (`code_doc_anchors_reconcile`) run one module as two loops, each
with its own deadline, and both name the functions that pick their orgs.

A defect these fail on: one row that runs both legs, so a reconcile backlog (up to its
300 s budget) holds the follow back and marks wait for it, and a row missing from
`ORG_PICKS`, whose orgs no erasure or deletion check can see."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app import memory_links as code
from server.knowledge.app import anchor_pass, anchor_reconcile
from server.knowledge.workers import doc_anchors
from server.settings import settings
from server.workers.registry import ORG_PICKS, worker_spec

FOLLOW, RECONCILE = "code_doc_anchors", "code_doc_anchors_reconcile"


def test_the_two_rows_run_their_own_pass_with_their_own_deadline() -> None:
    follow, reconcile = worker_spec(FOLLOW), worker_spec(RECONCILE)
    assert (follow.pass_callable, reconcile.pass_callable) == (
        doc_anchors.run_pass,
        doc_anchors.run_reconcile_pass,
    )
    assert follow.max_pass_seconds == settings.code_doc_anchors_max_pass_seconds
    assert reconcile.max_pass_seconds == doc_anchors.RECONCILE_PASS_S
    assert {FOLLOW, RECONCILE} <= ORG_PICKS.keys()


async def test_two_registry_rows_run_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reconcile pass still running: follow passes start and finish beside it."""
    released = asyncio.Event()
    followed: list[float] = []

    async def reconcile(result: Any, *, until: float) -> None:
        await released.wait()

    async def follow_all(result: Any, *, until: float) -> None:
        followed.append(until)

    async def no_refresh() -> None:
        return None

    monkeypatch.setattr(anchor_reconcile, "reconcile", reconcile)
    monkeypatch.setattr(anchor_pass, "follow_all", follow_all)
    monkeypatch.setattr(code, "refresh_repos", no_refresh)
    running = asyncio.create_task(worker_spec(RECONCILE).pass_callable())
    await asyncio.sleep(0)
    for _ in range(2):
        await asyncio.wait_for(worker_spec(FOLLOW).pass_callable(), timeout=5)
    assert len(followed) == 2 and not running.done()
    released.set()
    await running
