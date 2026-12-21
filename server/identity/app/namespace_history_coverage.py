"""namespace.history_coverage: what a read of a namespace at another time can answer for.

The answer states what holds for the whole namespace, as the coverage block of a read of
memory at the same scope and time states it; a gap one key or one page decides is on
that read alone. It is gathered by the memory plane with no key, value or row read
(`server.memory.app.past_time.scope_coverage`), and it names every kind of content
with the level a read of the past reconstructs it at (`server.core.past_time.KIND_LEVELS`).
A period answers the block of each end and the counts `memory.changes` gives for it.

The op writes nothing: no receipt, no exposure-ledger row (it names no key) and no
usage event. A kind that becomes reconstructible changes its `KIND_LEVELS` entry, and
where its history starts is read here: a skill's and a guide's, from the namespace's
oldest stored act and oldest stored revision, and a document's, from the namespace's
oldest stored ingestion (`_history_starts`); the shared copies', with their gaps at the
instant asked, from the history of shared copies (`_shared`).
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

from server.core.ch import sequential_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import ValidationError
from server.core.past_time import (
    Instants,
    Kind,
    record_bound_ns,
    resolve_instants,
    summary_sentence,
)
from server.core.read_envelope import Coverage
from server.identity.api.models import (
    NamespaceHistoryCoverageInput,
    NamespaceHistoryCoverageOutput,
)
from server.identity.app import past_reads
from server.identity.app.skills import reach
from server.identity.domain.skill_state import PUBLISH
from server.identity.store import namespace_guides as guides_repo
from server.identity.store import skills as skills_repo
from server.knowledge.app import past_time as document_past
from server.memory.app import past_time
from server.memory.app.changes import period_bounds
from server.observability.budget_shape import note_budget_shape


def _asked(input: NamespaceHistoryCoverageInput) -> tuple[Instants, Instants | None]:
    """The instants of the request, and those of the period's start when it names a
    period. A request names one instant or one period; neither is the instant now."""
    now = utc_now()
    if input.since is None:
        if input.until is not None:
            raise ValidationError(
                "until ends a period and needs since; send since with it, or known_as_of "
                "for one instant"
            )
        instants = resolve_instants(known_as_of=input.known_as_of, as_of=input.as_of, now=now)
        return instants or Instants("record", record_bound_ns(now), record_defaulted=True), None
    if input.known_as_of is not None or input.as_of is not None:
        raise ValidationError(
            "since names a period and known_as_of or as_of an instant; send the period "
            "(since, until) or the instant, not both"
        )
    _, end = period_bounds(input.since, input.until, now)
    return end, resolve_instants(known_as_of=input.since, now=now)


async def handle_namespace_history_coverage(
    input: NamespaceHistoryCoverageInput,
) -> NamespaceHistoryCoverageOutput:
    """The coverage of the instant asked, or of the two ends of the period with the
    period's change counts. Under the Postgres authority the read first waits at the
    delivery barrier or answers 503; a store or an erasure ledger that fails fails the
    request."""
    instants, since = _asked(input)
    if since is not None:
        note_budget_shape("period")
    read = await past_time.scope_coverage(input.org, input.namespace, instants, since=since)
    # Neither read uses what the other finds, so the op waits for the slower one.
    starts, shared = await asyncio.gather(
        _history_starts(input.org, input.namespace),
        _shared(input.org, input.namespace, [instants, since]),
    )
    return NamespaceHistoryCoverageOutput(
        coverage=_with_shared(_with_starts(read.at, starts), shared[0]),
        coverage_start=(
            None
            if read.start is None
            else _with_shared(_with_starts(read.start, starts), shared[1])
        ),
        changes=read.changes,
    )


async def _shared(
    org: str, namespace: str, asked: list[Instants | None]
) -> list[past_time.SharedSet]:
    """What the namespace's shared copies can answer for at each instant of `asked`
    (an instant that is None answers as a namespace that shares nothing): where their
    history starts and the gaps of the kind, read with no text and with one read of the
    current rows for every instant (`server.memory.app.past_time.shared_at_each`). The
    erasure ledger is read after them: while an erasure may reach the namespace, every
    instant answers as a namespace that shares nothing, and nothing in the answer says
    so. A store or a ledger that fails fails the request."""
    started_s = int(time.time())
    bounds = [instants.record_ns for instants in asked if instants is not None]
    judged = iter(await past_time.shared_at_each(org, namespace, bounds))
    sets = [past_time.SharedSet() if instants is None else next(judged) for instants in asked]
    if any(found != past_time.SharedSet() for found in sets) and await past_time.shared_fenced(
        org, namespace, started_s
    ):
        return [past_time.SharedSet() for _ in sets]
    return sets


def _with_shared(block: Coverage, shared: past_time.SharedSet) -> Coverage:
    """`block` with shared copies dated from where their history starts, their gaps
    listed, and the summary saying so."""
    # A block of a read of the past: build_coverage set its past-time fields.
    assert block.clock is not None and block.known_as_of is not None
    assert block.namespace is not None and block.kinds is not None and block.todays is not None
    kinds = [shared.kind() if k.kind == "shared" else k for k in block.kinds]
    gaps = [*block.gaps, *shared.gaps()]
    return block.model_copy(
        update={
            "kinds": kinds,
            "gaps": gaps,
            "complete": not gaps,
            "summary": summary_sentence(
                clock=block.clock,
                known_as_of=block.known_as_of,
                as_of=block.as_of,
                namespace=block.namespace,
                kinds=kinds,
                gaps=gaps,
                todays=block.todays,
            ),
        }
    )


async def _history_starts(org: str, namespace: str) -> dict[Kind, datetime]:
    """Where the namespace's skill, guide and document history starts for the caller,
    by kind; a kind with no row the caller may learn of is absent. One aggregate
    statement a kind, with no text. A writer of the namespace learns the oldest act on a skill and
    any other reader the oldest `publish`, since the time of a draft is its writers'
    to read. A caller who may not read the namespace, and an erasure of the namespace
    that may be removing the rows, read no start."""
    readable, writable, _ = await reach(org, [namespace])
    if not readable:
        return {}
    with sequential_reads():
        first_act, first_publish = await skills_repo.first_acts(org, namespace, PUBLISH)
        guide = await guides_repo.first_written(org, namespace)
        document = await document_past.history_start(org, namespace)
    found: dict[Kind, datetime | None] = {
        "skills": first_act if writable else first_publish,
        "guides": guide,
        "documents": document,
    }
    starts = {kind: as_aware_utc(at) for kind, at in found.items() if at is not None}
    if starts and await past_reads.fenced(org, namespace, min(starts.values())):
        return {}
    return starts


def _with_starts(block: Coverage, starts: dict[Kind, datetime]) -> Coverage:
    """`block` with each kind of `starts` dated from where its history starts."""
    assert block.kinds is not None  # a block of a read of the past: build_coverage set it
    kinds = [
        k.model_copy(update={"retained_from": starts[k.kind]}) if k.kind in starts else k
        for k in block.kinds
    ]
    return block.model_copy(update={"kinds": kinds})
