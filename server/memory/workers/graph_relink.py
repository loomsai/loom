"""Relink worker: row links for the facts rows hold by their key's link alone, and
their row's sort key for the row links stored without one.

One pass continues the sweep its cursor names (`memory.app.graph_relink`) for a share of
its deadline and leaves the cursor on its `loom.worker_status` row, so another process
resumes it. A pass that stopped inside a sweep is followed by the next after the worker's
short interval; one that finished a sweep, after `graph_relink_interval_s`: a write
served by a build that links no row at a value's current hash is linked by the next
sweep. Idempotent: a linked fact is no longer found, and a link written twice is one row.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core.repo_base import _CHClient
from server.memory.domain.graph_relink import WORKER, Cursor, furthest
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# The deadline of one pass.
MAX_PASS_SECONDS = 900.0  # not a setting: a sweep is cut into passes of this length
# The share of the pass deadline spent reading pages: the rest is for the page in hand.
_BUDGET_SHARE = 0.8  # not a setting: derived from the pass deadline


async def run_pass(ch: _CHClient | None = None) -> dict[str, Any]:
    from server.core.repo_base import _default_client
    from server.memory.app.graph_relink import relink
    from server.workers.registry import pass_deadline_seconds

    ch = ch or _default_client()
    with record_pass(WORKER) as rec:
        cursor = Cursor.parse(await _cursor_to_resume())
        progress = await relink(ch, cursor, seconds=pass_deadline_seconds(WORKER) * _BUDGET_SHARE)
        # The facts found with no link at their row's current value and the links
        # found without their row's key are the gauge
        # `loom.integrity.graph_facts_unlinked`; the pass linked or keyed each of them.
        done = progress.found + progress.keyed
        outcome = {
            "items_planned": done,
            "items_done": done,
            "rows_written": done,
            "sweeps": progress.cursor.sweeps,
            "keyed": progress.cursor.keyed,
            "swept": progress.swept,
        }
        rec.outcome = outcome
    # Where the pass stopped, for the next: a budget stop is inside a page run.
    pass_context.set_cursor(progress.cursor.text())
    if progress.swept:
        # The sweep is done: the next one waits the long interval.
        pass_context.mark_idle()
    if progress.found:
        log.info("graph_relink: %d facts found without a link, and linked", progress.found)
    if progress.keyed:
        log.info("graph_relink: %d links given their row's key", progress.keyed)
    if progress.left:
        # Their row is gone or stored under another user, or a 'high' row does not name
        # the pair: no read follows such a link, and nothing is written for it.
        log.info("graph_relink: %d links left without a key", progress.left)
    return outcome


async def _cursor_to_resume() -> str:
    """The cursor the pass continues from. The loop reads its cursor once, and reads none
    when that read fails, so an empty one is read again here before a sweep starts at
    zero: the furthest of the worker's newest rows, as the read gate takes it. This read
    raises when it fails: the pass fails and leaves no cursor, so a cursor that could
    not be read never starts the count of sweeps again."""
    from server.workers import status_store

    return pass_context.resume_cursor() or furthest(await status_store.read_resume_cursors(WORKER))


async def first_pass_due() -> bool:
    """The first pass runs at start until a first sweep that keys links has finished:
    the read rule of a namespace waits for it."""
    from server.workers import status_store

    return Cursor.parse(await status_store.resume_cursor(WORKER)).keyed == 0
