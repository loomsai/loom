"""Idle run sweeper: completes an MCP session's implicit run, and a run its client
opened and never completed, once no request reaches it within its idle window.

One pass has two legs (`close_idle_runs`). The first completes the implicit MCP
session runs that no call of their token reached within
`mcp_session_run_idle_seconds`. The second completes the runs a client opened with
`run.begin` and never completed, once no request has named them within
`run_idle_close_seconds` (0 turns it off). Both read the ledger only, so a run
closes whichever web process served it, and after a restart that dropped every
process's cache.
"""

from __future__ import annotations

import logging

from server.tasks.app.run import IDLE_CLOSE_BUDGET_S
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# Twice the close budget, so closes begun just before it ends can finish.
MAX_PASS_SECONDS = 2 * IDLE_CLOSE_BUDGET_S


async def run_pass() -> int:
    from server.settings import settings
    from server.tasks.app.run import close_idle_runs

    with record_pass("mcp_session_run_sweep") as rec:
        sessions, clients = await close_idle_runs(
            settings.mcp_session_run_idle_seconds, settings.run_idle_close_seconds
        )
        rec.outcome = {"closed": sessions, "closed_client_runs": clients}
    if sessions or clients:
        log.info(
            "mcp_session_run_sweep: closed %d idle session runs and %d idle client runs",
            sessions,
            clients,
        )
    else:
        pass_context.mark_idle()
    return sessions + clients
