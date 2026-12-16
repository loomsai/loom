"""The one-time identity pass (`server.memory.app.entity_redecide`): keys every stored
name, repairs graph rows written under joins the map no longer agrees with, then
flattens the map, heals the joins the identifier gate refuses and joins spelling
variants.

One pass continues where the last stopped (its cursor on `loom.worker_status`) until its
paging time is over or it waits: for every replica to run the build that keys names, for
an unfinished link-table mutation, for an erasure that may reach the namespace in hand,
or for the relink worker to key a namespace's links. Once the walk is done, each pass
reads the org registry once and catches up the orgs the walk stepped past."""

from __future__ import annotations

import logging
import time
from typing import Any

from server.core.repo_base import _CHClient
from server.memory.domain.entity_redecide import MAX_PASS_S, WORKER, Cursor, furthest
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

MAX_PASS_SECONDS = MAX_PASS_S
# not a setting: the refused orgs a pass outcome names
_ORGS_SHOWN = 20


async def run_pass(ch: _CHClient | None = None) -> dict[str, Any]:
    from server.core.repo_base import _default_client
    from server.memory.app.entity_redecide import run
    from server.workers import status_store
    from server.workers.registry import pass_deadline_seconds

    ch = ch or _default_client()
    with record_pass(WORKER) as rec:
        # A pass cancelled at a lease handover writes its row after the new holder's, so
        # the furthest of the newest rows is where the work stands.
        text = pass_context.resume_cursor() or furthest(
            await status_store.read_resume_cursors(WORKER)
        )
        deadline = time.monotonic() + pass_deadline_seconds(WORKER)
        progress = await run(ch, Cursor.parse(text), deadline=deadline)
        at = progress.cursor
        outcome = {
            "waiting": progress.waiting,
            "fail_reason": progress.fail_reason,
            "step": "done" if at.walked and not at.catch_at else at.step,
            "swept": at.swept,
            "total": at.total,
            "keyed": progress.keyed,
            "repaired_rows": progress.repaired,
            "not_rederived": progress.not_rederived,
            "residue_rows": progress.residue,
            "flattened": progress.flattened,
            "healed": progress.healed,
            "rejoined": progress.rejoined,
            "orgs_passed": progress.orgs_passed[:_ORGS_SHOWN],
            "orgs_passed_count": len(progress.orgs_passed),
            "rows_written": progress.keyed
            + progress.repaired
            + progress.flattened
            + progress.rejoined,
        }
        rec.outcome = outcome
    pass_context.set_cursor(at.text())
    if progress.waiting:
        log.info("entity_redecide: waiting for %s %s", progress.waiting, progress.fail_reason)
    return outcome
