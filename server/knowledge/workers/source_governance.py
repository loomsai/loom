"""The source governance worker: applies due source changes, removes documents past
their source's retention (`server.knowledge.app.source_governance`), runs what a
released legal hold let go (the release leg, `server.knowledge.app.hold_release`), and
brings the copies of every card owner to its card's tags (the catalogue leg,
`server.knowledge.app.catalog_leg`), and rewrites the stored meeting maps that name a
person on their namespace's attribution opt-out list (the opt-out leg,
`server.knowledge.app.attribution_optout`), even when source syncing is off
(docs/architecture/source-governance.md, docs/architecture/legal-holds.md).

The per-source legs start no source past half the pass's deadline, and a failure of
theirs is noted on the pass, not raised, so the release leg runs in every pass; the
catalogue leg runs after it, and the opt-out leg last. A pass that left work it could do
at once (a source with removals left, a namespace cut by its record bound, changed
namespaces the pass did not reach, an owner left with copies to retag, a listed
namespace with maps left to rewrite) marks itself behind, so the next one runs
`knowledge_source_governance_behind_interval_seconds` later; a pass with nothing left
waits the worker's interval.
"""

from __future__ import annotations

import time

from server.knowledge.app import attribution_optout, catalog_leg, hold_release, source_governance
from server.workers import pass_context
from server.workers.status import record_pass, set_worker_identity

WORKER = "knowledge_source_governance"
MAX_PASS_SECONDS = 600.0  # not a setting: within the 900 s cadence
# not a setting: the per-source legs start no source past half the deadline, so the
# release leg runs in every pass
SOURCES_SHARE = 0.5
RELEASE_SHARE = hold_release.RELEASE_SHARE  # no batch of either leg starts past it
# not a setting: the catalogue leg's refresh phase starts no source past it, a share of
# its own that no retag can take
REFRESH_SHARE = 0.85
CATALOG_SHARE = 0.95  # not a setting: the catalogue leg starts no owner past it


async def run_pass() -> dict[str, int]:
    set_worker_identity(WORKER)
    started = time.monotonic()
    reads = source_governance.PassReads()  # deployment-wide reads, made once for both legs
    with record_pass(WORKER) as rec:
        tally = await _sources_leg(reads, stop_at=started + MAX_PASS_SECONDS * SOURCES_SHARE)
        set_worker_identity(WORKER)
        leg = await hold_release.run_pass(stop_at=started + MAX_PASS_SECONDS * RELEASE_SHARE)
        set_worker_identity(WORKER)
        catalog = await _catalog_leg(
            reads,
            refresh_stop_at=started + MAX_PASS_SECONDS * REFRESH_SHARE,
            stop_at=started + MAX_PASS_SECONDS * CATALOG_SHARE,
        )
        set_worker_identity(WORKER)
        optout = await _optout_leg(stop_at=started + MAX_PASS_SECONDS)
        rec.outcome = {
            "sources": tally.counts(),
            "release": leg.outcome(),
            "catalog": catalog.counts(),
            "optout": optout.counts(),
        }
    pass_context.public_counts(**tally.counts())
    pass_context.public_counts(**catalog.counts())
    pass_context.public_counts(**optout.counts())
    pass_context.public_counts(
        released=leg.released,
        cancelled=leg.cancelled,
        held_unreadable=leg.held_unreadable,
        erasures_finished=leg.erasures_finished,
    )
    if tally.behind or leg.behind or catalog.behind or optout.behind:
        # Per-source, per-namespace and per-owner failures are caught: one must not
        # stretch the behind wait to the partial-retry wait.
        pass_context.mark_behind(despite_failures=True)
    elif not (tally.any() or leg.any() or catalog.any() or optout.any()):
        pass_context.mark_idle()
    return {**tally.counts(), **leg.counts(), **catalog.counts(), **optout.counts()}


async def _sources_leg(
    reads: source_governance.PassReads, *, stop_at: float
) -> source_governance.Tally:
    """The per-source legs' tally; an empty one when a deployment-wide read failed."""
    try:
        return await source_governance.run_once(stop_at=stop_at, reads=reads)
    except Exception as e:  # noqa: BLE001 — the sources leg must not stop the release leg
        pass_context.note_failure(e, "source governance")
        return source_governance.Tally()


async def _catalog_leg(
    reads: source_governance.PassReads, *, refresh_stop_at: float, stop_at: float
) -> catalog_leg.Tally:
    """The catalogue leg's tally; an empty one when a deployment-wide read failed."""
    try:
        return await catalog_leg.run_once(
            refresh_stop_at=refresh_stop_at, stop_at=stop_at, reads=reads
        )
    except Exception as e:  # noqa: BLE001 — a failed catalogue read must not fail the other legs
        pass_context.note_failure(e, "catalog retag")
        return catalog_leg.Tally()


async def _optout_leg(*, stop_at: float) -> attribution_optout.LegTally:
    """The opt-out leg's tally; an empty one when a read of the listed namespaces or of
    the leg's states failed (one namespace's failed rewrite is noted by the leg)."""
    try:
        return await attribution_optout.optout_leg(stop_at=stop_at)
    except Exception as e:  # noqa: BLE001 — a failed opt-out rewrite must not fail the other legs
        pass_context.note_failure(e, "attribution opt-out")
        return attribution_optout.LegTally()
