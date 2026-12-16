"""Undo a person's source worker account link that did not complete in 120 seconds: the
source worker deletes the connection's token, or an audit row names the connection, and
the account row is removed.

Up to 32 links a pass, oldest first; a pass with none is one read
(`mcp_worker_credentials.undo_expired_links`). Runs only under the Postgres authority."""

from server.knowledge.app.mcp_worker_credentials import undo_expired_links
from server.workers.status import record_pass

WORKER = "worker_account_link_sweep"


async def run_pass() -> None:
    with record_pass(WORKER, trace_pass=False):
        await undo_expired_links()
