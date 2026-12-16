"""The source governance worker: applies due source changes, removes documents past
their source's retention (`server.knowledge.app.source_governance`), and runs what a
released legal hold let go (the release leg, `server.knowledge.app.hold_release`), even
when source syncing is off (docs/architecture/source-governance.md,
docs/architecture/legal-holds.md).

The per-source legs start no source past half the pass's deadline, and a failure of
theirs is noted on the pass, not raised, so the release leg runs in every pass. A pass
that left work it could do at once (a source with removals left, a namespace cut by its
record bound, changed namespaces the pass did not reach) marks itself behind, so the
next one runs `knowledge_source_governance_behind_interval_seconds` later; a pass with
nothing left waits the worker's interval.
"""

from __future__ import annotations

import time

from server.knowledge.app import hold_release, source_governance
from server.workers import pass_context
from server.workers.status import record_pass, set_worker_identity

WORKER = "knowledge_source_governance"
MAX_PASS_SECONDS = 600.0  # not a setting: within the 900 s cadence
# not a setting: the per-source legs start no source past half the deadline, so the
# release leg runs in every pass
SOURCES_SHARE = 0.5
RELEASE_SHARE = hold_release.RELEASE_SHARE  # no batch of either leg starts past it


async def run_pass() -> dict[str, int]:
    set_worker_identity(WORKER)
    started = time.monotonic()
    with record_pass(WORKER) as rec:
        tally = await _sources_leg(stop_at=started + MAX_PASS_SECONDS * SOURCES_SHARE)
        set_worker_identity(WORKER)
        leg = await hold_release.run_pass(stop_at=started + MAX_PASS_SECONDS * RELEASE_SHARE)
        rec.outcome = {"sources": tally.counts(), "release": leg.outcome()}
    pass_context.public_counts(**tally.counts())
    pass_context.public_counts(
        released=leg.released,
        cancelled=leg.cancelled,
        held_unreadable=leg.held_unreadable,
        erasures_finished=leg.erasures_finished,
    )
    if tally.behind or leg.behind:
        # Per-source and per-namespace failures are caught: one must not stretch the
        # behind wait to the partial-retry wait.
        pass_context.mark_behind(despite_failures=True)
    elif not tally.any() and not leg.any():
        pass_context.mark_idle()
    return {**tally.counts(), **leg.counts()}


async def _sources_leg(*, stop_at: float) -> source_governance.Tally:
    """The per-source legs' tally; an empty one when a deployment-wide read failed."""
    try:
        return await source_governance.run_once(stop_at=stop_at)
    except Exception as e:  # noqa: BLE001 — the sources leg must not stop the release leg
        pass_context.note_failure(e, "source governance")
        return source_governance.Tally()
