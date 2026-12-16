"""The reminder worker: once an hour, one pass over the namespaces that named a
reminder inbox (`server.memory.app.reminders`). Always registered: naming the inbox is
the opt-in, and the pass runs with the curator off."""

from __future__ import annotations

from server.core.ch import set_query_tag
from server.memory.app import reminders
from server.workers.status import record_pass

WORKER = reminders.WORKER


async def run_pass() -> dict[str, int]:
    """One pass; its outcome counts the namespaces it took and what it posted,
    cancelled, skipped, found busy and failed on."""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        done = rec.outcome = await reminders.run()
    return done
