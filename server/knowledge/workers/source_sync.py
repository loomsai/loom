"""Pulls each registered document source's changed files into its namespace's
documents (`server.knowledge.app.source_sync`)."""

from __future__ import annotations

import logging

from server.knowledge.app.source_sync import WORKER, PassResult, run_sync
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.knowledge_source_sync")


async def run_pass() -> PassResult:
    with record_pass(WORKER, trace_pass=False) as rec:
        result = await run_sync()
        if result.private_work:
            if result.errors:
                logger.warning("%s: SYNC_FAILED", WORKER)
        else:
            log_pass_errors(logger, WORKER, result.errors)
        rec.outcome = outcome(result)
    return result


def outcome(result: PassResult) -> dict[str, int | bool | str]:
    """The pass's counts as `loom.worker_status` reads them, and beside `cut` which of
    the pass's bounds stopped it first."""
    return {
        "items_planned": result.sources,
        "items_done": result.synced,
        "rows_written": result.changed + result.removed + result.retired,
        "changed": result.changed,
        "removed": result.removed + result.retired,
        "deferred": result.deferred,
        "unconverted": result.unconverted,
        "skipped": result.skipped,
        "failed": result.failed,
        "extracted": result.extracted,
        "flagged_pinned": result.flagged_pinned,
        "unextracted": result.unextracted,
        "extract_deferred": result.extract_deferred,
        "cut": result.cut,
        "cut_reason": result.cut_reason,
    }
