"""org_backfill — registers in the router's org directory the orgs placed on this cell
before it, and makes the cell's org registry required (docs/architecture/cells.md, "The
org directory"). Runs only on a cell (LOOM_CELL); once `backfilled_at` is set, a pass
does nothing.

1. It asks the router to write a row (origin `backfill`) for each org placed on this cell
   that has none, in batches; the router answers the feed's last seq of the cell's orgs.
   The pass writes no loom.orgs row: the sync worker applies the rows.
2. With LOOM_ORG_REGISTRY_REQUIRED on and no `required_at` yet, it reads the heartbeats
   itself (in the workers child only its own read fills what `every_live_replica_at`
   reads), and once every live process runs the gate (`org_registry.GATE_MIGRATION`) and
   the sync worker has applied the seq of step 1, it writes the required row, which is set
   once and never cleared.
3. The closing pass, once `required_at` is set and `backfilled_at` is not, waits one whole
   `org_registry.fence_window()` after it saw the required row committed, measured on the
   cell Postgres's clock. A process whose gate is still open by then has applied a read
   that started after the commit, and refuses an unregistered org before placing it, so
   step 1 run again finds every org placed before; once the sync worker has applied it,
   the pass sets `backfilled_at`.

Every step is idempotent, so two overlapping passes write nothing twice.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from server.core import instances, org_registry
from server.core.ch import get_client, set_query_tag
from server.identity.store import org_replica
from server.identity.workers.org_directory_sync import ask
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "org_backfill"
BACKFILL_CALLS = 20  # not a setting: batches one pass asks for, 10,000 orgs

# When this process first saw the required row committed, on the cell Postgres's clock. A
# restarted process reads a later time, which only waits longer.
_required_seen_at: datetime | None = None


def _reset_for_tests() -> None:
    global _required_seen_at
    _required_seen_at = None


async def _backfill() -> int | None:
    """Register the orgs placed here with no row; the seq the sync worker must reach, or
    None while batches are left for the next pass."""
    for _ in range(BACKFILL_CALLS):
        answer = await ask("org backfill", "POST", "/backfill")
        if not answer["more"]:
            return int(answer["seq"])
    return None


async def _synced_to(seq: int) -> bool:
    _generation, applied = await org_replica.sync_state(str(settings.cell))
    return applied >= seq


async def _every_process_gated() -> bool:
    await instances.read_live(get_client())
    return instances.every_live_replica_at(org_registry.GATE_MIGRATION)


async def run_pass() -> str:
    """What the pass did: '' (nothing to do), `more` (batches left for the next pass),
    `backfilled` (every org registered, the registry not required), `gate` (a live process
    runs no gate), `syncing` (the sync worker has not applied the backfill's seq),
    `required`, `waiting` (the closing pass's wait) or `closed`."""
    state = await org_replica.registry_state()
    if state.backfilled_at is not None:
        pass_context.mark_idle()
        return ""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        if state.required_at is None:
            done = await _required_pass(required=settings.org_registry_required)
        else:
            done = await _closing_pass()
        rec.outcome = {"done": done}
    return done


async def _required_pass(*, required: bool) -> str:
    """Steps 1 and 2; `required` is LOOM_ORG_REGISTRY_REQUIRED."""
    global _required_seen_at
    seq = await _backfill()
    if seq is None:
        return "more"
    if not required:
        return "backfilled"
    if not await _every_process_gated():
        log.info("org registry: a live process of this cell runs no gate yet")
        return "gate"
    if not await _synced_to(seq):
        return "syncing"
    await org_replica.require()
    # Read after the row is seen committed: the wait counts from here.
    _required_seen_at = await org_replica.cell_now()
    log.info("org registry: required on this cell from now on")
    return "required"


async def _closing_pass() -> str:
    """Step 3: nothing before the wait's end, then step 1 again and `backfilled_at`."""
    global _required_seen_at
    if _required_seen_at is None:
        _required_seen_at = await org_replica.cell_now()
    if await org_replica.cell_now() < _required_seen_at + timedelta(
        seconds=org_registry.fence_window()
    ):
        return "waiting"
    seq = await _backfill()
    if seq is None:
        return "more"
    if not await _synced_to(seq):
        return "syncing"
    await org_replica.mark_backfilled()
    log.info("org registry: every org placed on this cell has a row")
    return "closed"
