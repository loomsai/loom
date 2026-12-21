"""org_usage_recount — counts each org's live memories and live knowledge sources under the
Postgres authority and corrects its usage counters (`server.core.usage_counts`;
docs/architecture/org-quotas.md).

It waits until no process of a build older than `usage_counts.GATE_MIGRATION`, whose commits
change heads uncounted, is live or stopped within `usage_counts.older_build_margin_s()`,
since its shutdown drains still commit after its stop beat. Each pass first marks not
counted every org counted before such a build's last beat plus that margin, whether that
build is still live or stopped before this one started (a rollback), so no limit is checked
against a sum it left off. Then each pass takes the (org, unit) pairs never counted first
(an org whose first change since the upgrade or the migration wrote a delta), then those
counted longer than `org_usage_recount_interval_s` ago, oldest first, one org at a time. A
difference found after an org's first count means a commit skipped its delta: it is
corrected and counted in `loom.org_usage.recount_drift`. A count past
`org_usage_recount_timeout_s` is rolled back and counted in
`loom.org_usage.recount_timeouts`; the org keeps its counters (and, if never counted, stays
unchecked), this process passes it over for `org_usage_recount_interval_s`, and
`loom org-usage recount --org` counts it with no bound. At most every `NEAR_EVERY_S` a
pass past the older-build gate publishes how many orgs hold `org_quota.NEAR_RATIO` or more
of a memories or documents limit (`loom.quota.orgs_near`, which `LoomQuotaNear` reads).
"""

from __future__ import annotations

import logging
import time

import asyncpg

from server.core import org_quota, usage_counts
from server.core.ch import get_client
from server.observability import metrics, metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "org_usage_recount"
# No recount starts this long into a pass (a first timed-out recount aside).
PASS_BUDGET_S = 60  # not a setting: the registry's pass deadline allows for it
PAIRS_PER_PASS = 50  # not a setting: bounds one pass's reads with the time above
# Each near-limit count groups the whole usage table.
NEAR_EVERY_S = 300  # not a setting: a third of LoomQuotaNear's 15 minutes

# (org, unit) → when this process may try again a recount that timed out (monotonic).
_passed_over: dict[tuple[str, str], float] = {}
# When this process counts the orgs near a limit next (monotonic).
_near_due = 0.0


async def run_pass() -> int:
    """The number of (org, unit) pairs counted."""
    with record_pass(WORKER) as rec:
        age_s = await usage_counts.older_build(get_client())
        margin = usage_counts.older_build_margin_s()
        uncounted = await usage_counts.uncount(age_s - margin)
        if uncounted:
            log.info(
                "org usage recount: an older build that keeps no counts ran; "
                "%d counted orgs and units marked not counted",
                uncounted,
            )
        if age_s < margin:  # that build may still commit uncounted
            rec.outcome = {"counted": 0, "gate": True, "uncounted": uncounted}
            return 0
        now = time.monotonic()
        for pair in [p for p, until in _passed_over.items() if until <= now]:
            del _passed_over[pair]
        due = await usage_counts.due(
            settings.org_usage_recount_interval_s, PAIRS_PER_PASS, list(_passed_over)
        )
        if not due:
            pass_context.mark_idle()
        counted = drift_total = timeouts = 0
        budget_end = time.monotonic() + PASS_BUDGET_S
        for org, unit, counted_before in due:
            if time.monotonic() > budget_end:
                break  # the next pass takes the rest
            started = time.monotonic()
            try:
                drift = await usage_counts.recount(
                    org, unit, timeout_s=settings.org_usage_recount_timeout_s
                )
            except asyncpg.exceptions.QueryCanceledError:
                timeouts += 1
                _passed_over[(org, unit)] = started + settings.org_usage_recount_interval_s
                metrics.record_org_usage_recount_timeout(unit)
                log.warning(
                    "org usage recount of %s %s passed LOOM_ORG_USAGE_RECOUNT_TIMEOUT_S; "
                    "its counters stand: run `loom org-usage recount --org %s` off-peak",
                    org,
                    unit,
                    org,
                )
                if timeouts > 1:  # a third would outrun the pass deadline
                    break
                budget_end += time.monotonic() - started
                continue
            if drift is None:
                continue  # another recount of the pair runs
            counted += 1
            if drift and counted_before:
                drift_total += abs(drift)
                metrics.record_org_usage_recount_drift(unit, abs(drift))
                log.warning("org usage of %s %s was off by %d; corrected", org, unit, drift)
        await _publish_near()
        rec.outcome = {
            "counted": counted,
            "drift": drift_total,
            "timeouts": timeouts,
            "uncounted": uncounted,
        }
    return counted


async def _publish_near() -> None:
    """Publish the orgs near a limit, unless this process did within `NEAR_EVERY_S`; a
    count that fails is tried again an interval later."""
    global _near_due
    if time.monotonic() < _near_due:
        return
    _near_due = time.monotonic() + NEAR_EVERY_S
    try:
        metrics_gauges.set_quota_near(await org_quota.near_counts())
    except Exception as e:  # noqa: BLE001 — a failed near count must not fail the recount pass
        log.warning("org usage recount: the near-limit count failed (%s)", type(e).__name__)
