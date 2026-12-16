"""Starts the sync turn of each document source a sync request waits on
(`server.knowledge.app.source_requests`)."""

from __future__ import annotations

import logging

from server.knowledge.app.source_requests import WORKER, run_once
from server.knowledge.app.source_sync import PassResult
from server.knowledge.workers.source_sync import outcome
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.knowledge_source_requests")


async def run_pass() -> PassResult:
    with record_pass(WORKER) as rec:
        result = await run_once()
        log_pass_errors(logger, WORKER, result.errors)
        rec.outcome = outcome(result)
    return result
