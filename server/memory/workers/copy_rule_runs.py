"""The copy rule schedule worker: every 15 minutes, one pass that runs each copy rule
whose schedule is live and due (`copy_rule_unattended.run_unattended`, the run a
service account asks for). A run proposes under the rule owner's name and accepts
nothing; a rule that holds its bound of undecided proposals is recorded `waiting` and
is due again one interval later.

Always registered. Each pass reads the deployment's switch (`copy_rule_runs_enabled`)
and then whether every live replica stores run rows; with either false it reads no
rule. One statement names the due rules, the longest due first. Each is read again
under its run claim, so a pause, an edit or a run made since stops it there. A pass
makes at most `copy_rule_runs_max_runs_per_pass` runs and starts none after
`copy_rule_runs_pass_seconds`: what is left is due at the next pass, in the same order.
A pass that left work and moved it (a run reached the evaluation, or every recorded run
was refused) is followed by the next one after `copy_rule_runs_behind_interval_seconds`.
A run that failed is tried once more in the pass and is then due again in an hour. An
error raised by one rule's run is counted and the pass goes on. Nothing is kept in the
process between passes.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from server.auth.machines import fleet_at
from server.core import org_registry
from server.core.ch import get_client, set_query_tag
from server.core.datetimes import naive_utc_now
from server.memory.app.copy_rule_unattended import run_unattended
from server.memory.app.copy_rules import COPY_RULE_RUNS_MIGRATION
from server.memory.store import copy_rules as repo
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "copy_rule_runs"
# What a scheduled run's audit rows are written under: the worker, never a principal.
ACTOR = "process:copy-rule-runs"


async def run_pass() -> dict[str, Any]:
    """One pass; its outcome is what `_pass` counted. A pass that made no run is idle."""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        done = rec.outcome = await _pass()
        if not done.get("runs"):
            pass_context.mark_idle()
        # A down store records failed runs and the refusals decided before live memory
        # is read, so refusals count as progress only when no run failed.
        elif done["stopped_at"] and (done["ran"] + done["waiting"] or not done["failed"]):
            pass_context.mark_behind(despite_failures=True)
    return done


async def _pass() -> dict[str, Any]:
    """Run the due rules, the longest due first, inside the bounds. The outcome counts
    the due rules read (`rules`), the runs made (`runs`) by what each recorded (`ran`,
    `waiting`, `refused`, `failed`), the rules the second read under the claim stopped
    (`skipped`: no live schedule, not due or being run) and the runs that raised
    (`errors`). `stopped_at` names the bound that ended the pass (`runs`, `seconds` or
    none) and `still_due` counts the due rules read and not reached: above zero, work
    was left for the next pass."""
    if not settings.copy_rule_runs_enabled:
        return {"idle": "turned_off"}
    if not await fleet_at(get_client(), COPY_RULE_RUNS_MIGRATION):
        return {"idle": "rollout"}
    # Read once: a change made during a pass applies from the next one.
    max_runs = settings.copy_rule_runs_max_runs_per_pass
    max_seconds = settings.copy_rule_runs_pass_seconds
    counts = dict.fromkeys(("runs", "ran", "waiting", "refused", "failed", "skipped", "errors"), 0)
    started = time.monotonic()
    refused = await org_registry.work_refused()
    if refused is None:
        return {"idle": "cell_gate"}
    # One row past the bound says only that more are due.
    due = await repo.due(naive_utc_now(), max_runs + 1, refused=refused)
    reached, stopped_at = 0, ""
    for org, namespace, rule_id in due:
        pass_context.check_stop()
        if reached >= max_runs:
            stopped_at = "runs"
            break
        if time.monotonic() - started >= max_seconds:
            stopped_at = "seconds"
            break
        reached += 1
        if not org_registry.takes_work(org, refused):
            counts["skipped"] += 1
            continue
        try:
            run = await run_unattended(
                {"org": org, "namespace": namespace, "rule_id": rule_id},
                trigger="schedule",
                requester=ACTOR,
                now=naive_utc_now(),
                retries=1,
            )
        except Exception as e:  # noqa: BLE001 — one rule's run must not stop the others'
            pass_context.note_failure(e, "run")
            log.warning("copy_rule_runs: a rule's run raised %s", type(e).__name__)
            counts["errors"] += 1
            continue
        if run.state == "recorded":
            counts["runs"] += 1
            counts[run.outcome] += 1
        else:
            counts["skipped"] += 1
    return {
        "rules": min(len(due), max_runs),
        **counts,
        "stopped_at": stopped_at,
        "still_due": len(due) - reached,
    }
