"""Ask Zoom about the stored transcripts of recording sources whose store check runs or
which follow the store, even when nobody watches the dialog."""

from server.knowledge.app.store_check import MAX_PASS_SECONDS as MAX_PASS_SECONDS
from server.knowledge.app.store_check import WORKER, run_once
from server.workers.status import record_pass


async def run_pass() -> None:
    with record_pass(WORKER, trace_pass=False):
        await run_once()
