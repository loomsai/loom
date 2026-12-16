"""Rewrites the router's email-to-org index for each org this cell holds
(`server/identity/app/identity_reindex.py`), a round over every org in name order about
once a day. Runs only on a cell with a router (LOOM_CELL, LOOM_CELL_ROUTER_URL).

A pass stops at its budget and leaves the org it reached as its cursor; the next pass, after
`identity_index_reconcile_behind_interval_seconds`, goes on from there, so a cell with more
orgs than one pass reaches still reconciles each of them every round. Each org's pass is
idempotent, so two overlapping passes write nothing wrong. An org whose pass fails is
skipped until the next round and the others go on; several failing in a row (the router or
a store is down) end the pass, which is retried sooner from the first of them. A router that
keeps no index (no lookup key, as under `fixed` before `personal` is set up) leaves nothing
to do: the pass ends quietly and the next comes a day on."""

from __future__ import annotations

import json
import logging
import time

from server.auth import identity_index, tenancy
from server.core import org_registry
from server.core.ch import set_query_tag
from server.identity.app import identity_reindex
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "identity_index_reconcile"
_BUDGET_SHARE = 0.8  # not a setting: of the pass deadline, so a pass ends itself first
_FAILED_IN_A_ROW = 3  # not a setting: failing orgs in a row that end a pass


def _after(cursor: str) -> str:
    """The org the last pass reached ('' at a round's start)."""
    try:
        after = json.loads(cursor).get("after", "") if cursor else ""
    except (ValueError, AttributeError):
        return ""
    return str(after)


def _cursor(after: str) -> str:
    # Never empty: a restarted process is handed the newest cursor that is not empty.
    return json.dumps({"after": after})


async def run_pass() -> int:
    """The orgs reconciled."""
    if not identity_index.on():
        return 0
    from server.workers.registry import pass_deadline_seconds

    set_query_tag(f"worker.{WORKER}")
    until = time.monotonic() + pass_deadline_seconds(WORKER) * _BUDGET_SHARE
    with record_pass(WORKER) as rec:
        refused = await org_registry.work_refused()
        done = failed = 0
        if refused is not None:
            done, failed = await _round(refused, until)
        rec.outcome = {"reconciled": done, "failed": failed}
    return done


async def _round(refused: list[str], until: float) -> tuple[int, int]:
    """Reconcile the orgs past the cursor until the budget (`until`); the orgs reconciled
    and failed. The cursor moves past every org but a failing one that no success has
    followed yet, so a pass ended in a run of failures goes on from its first."""
    done = failed = in_a_row = 0
    async with tenancy.router_client() as client:
        async for org in identity_reindex.cell_orgs(_after(pass_context.resume_cursor())):
            if time.monotonic() >= until:
                pass_context.mark_behind(despite_failures=True)
                return done, failed
            if org_registry.gate_shut():
                return done, failed  # the cell's gate refuses every org: the cursor holds
            if org_registry.takes_work(org, refused):
                try:
                    await identity_reindex.reconcile_org(org, client)
                except tenancy.IdentityIndexOff:
                    return done, failed  # no lookup key on the router: nothing to reconcile
                except Exception as e:  # noqa: BLE001 — one org's failure stops no other
                    failed += 1
                    in_a_row += 1
                    log.warning("identity index: org %s not reconciled: %r", org, e)
                    pass_context.note_failure(e, org)
                    if in_a_row >= _FAILED_IN_A_ROW:
                        return done, failed
                    continue
                done += 1
                in_a_row = 0
            if not in_a_row:
                pass_context.set_cursor(_cursor(org))
    # The round is done: the next starts over, a day on, failed orgs included.
    pass_context.set_cursor(_cursor(""))
    pass_context.skip_partial_retry()
    return done, failed
