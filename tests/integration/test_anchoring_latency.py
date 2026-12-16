"""The write path's anchoring step for a 32 KiB document whose 40 sections each name a
function: its parse, index reads and the inserts of its parse record, anchors and marks
in their four steps, timed around `document_effects.after_publish` (inside the write's
claim, after the document's insert) with every clock read the inserts make. Each of 20
revisions rewrites one section whose function changed, so it closes that section's
mark: an episode version, an open-mark tombstone, the section's anchor, the record and
the events.

A defect this fails on: a step that inserts row by row, reads the index once per anchor,
parses the whole document on the event loop or adds a sequential round trip, past the
budget of 30 ms p95 on local disks (scaled by `latency_budget_multiplier`, as every op
budget is; a replicated store's committed inserts take it to 120 ms).

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import pytest

from tests.integration._anchored_repo import anchored_repo
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("klatency")
SECTIONS = 40
REVISIONS = 20
P95_MS = 30  # the local-disk budget of the anchoring step (design §7.6)
MANY = "src/many.py"


def _source(step: int) -> str:
    return "\n\n".join(f"def f{i}(x):\n    return x + {i + step}\n" for i in range(SECTIONS))


def _document(fixed: int) -> str:
    """The document with its first `fixed` sections rewritten; about 32 KiB."""
    filler = "The function adds its offset to the value it is given and returns it. " * 10
    parts = [
        f"## Part {i}\n\n<!-- loom:covers {MANY}#f{i} -->\n\n"
        f"{'It now adds one more. ' if i < fixed else ''}{filler}\n"
        for i in range(SECTIONS)
    ]
    return "# Guide\n\n" + "\n".join(parts)


async def test_anchoring_a_32_kib_revision_stays_within_its_budget(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import document_effects
    from server.settings import settings

    assert 30_000 < len(_document(REVISIONS).encode()) <= 32 * 1024
    timed: list[float] = []
    effects = document_effects.after_publish

    async def measured(ctx: Any) -> Any:
        started = time.perf_counter()
        try:
            return await effects(ctx)
        finally:
            timed.append((time.perf_counter() - started) * 1000)

    async with anchored_repo(ORG, tmp_path, monkeypatch, {MANY: _source(0)}) as env:
        await env.write(_document(0))
        await env.follow()
        await env.commit({MANY: _source(1)})
        await env.follow()
        assert len(await env.marks()) == SECTIONS
        monkeypatch.setattr(document_effects, "after_publish", measured)
        for fixed in range(1, REVISIONS + 1):
            await env.write(_document(fixed))
        assert len(await env.marks()) == SECTIONS - REVISIONS
    p95 = sorted(timed)[math.ceil(0.95 * len(timed)) - 1]
    budget = P95_MS * settings.latency_budget_multiplier
    assert len(timed) == REVISIONS and p95 <= budget, (p95, budget, sorted(timed))
