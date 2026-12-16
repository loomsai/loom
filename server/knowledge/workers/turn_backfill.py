"""Gives the transcripts an older build wrote their turn maps: a Zoom transcript by one
read of the store while it has the transcript, a Meet export from its stored text
(`server.knowledge.app.turn_backfill`). Writes turn maps only."""

from __future__ import annotations

import logging

from server.knowledge.app.turn_backfill import WORKER, BackfillResult, run_backfill
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.discussion_turn_backfill")


async def run_pass() -> BackfillResult:
    from server.workers.registry import pass_deadline_seconds

    # No root span: a span opened before a mirrored source's work cannot hide its length.
    with record_pass(WORKER, trace_pass=False) as rec:
        result = await run_backfill(deadline_s=pass_deadline_seconds(WORKER))
        if result.private_work:
            if result.errors:
                logger.warning("%s: SYNC_FAILED", WORKER)
        else:
            log_pass_errors(logger, WORKER, result.errors)
        rec.outcome = outcome(result)
    return result


def outcome(result: BackfillResult) -> dict[str, int]:
    """The pass's counts as `loom.worker_status` reads them; a pass that reached a mirror
    keeps its code alone (`status._record_result`)."""
    counted = result.counted
    return {
        "turn": counted.turn,
        "marker": counted.marker,
        "section": counted.section,
        "pending": counted.pending,
        "busy": result.busy,
        "rate_limited": result.rate_limited,
        "refused": result.refused,
        "failed": result.failed,
    }
