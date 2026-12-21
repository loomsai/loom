"""What a skill's and a guide's read at a past record time share: the instant asked,
the erasure fence and the coverage block.

Both kinds have one clock, the record time: a skill's acts are stamped to the second
(`loom.skills.at`) and a guide's revisions to the millisecond
(`loom.namespace_guides.updated_at`). A read at a time folds or selects the rows
recorded by it; it stores, caches and credits nothing.
"""

from __future__ import annotations

from datetime import datetime

from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import AsOfAmbiguousError
from server.core.past_time import (
    KIND_LEVELS,
    Gap,
    GapReason,
    Instants,
    Kind,
    KindCoverage,
    bound_time,
    build_coverage,
    kind_coverage,
    resolve_instants,
)
from server.core.read_envelope import Coverage
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover

# Why the block of a read of one kind names every other kind at `none`.
_ONE_KIND = "this read answers one kind"
# The user whose erasures the fence reads: none. The ledger holds no erasure of a user
# with an empty id, so its statement answers no user's row.
_NO_USER = ""


def record_instants(known_as_of: datetime, revision: int) -> Instants:
    """The record instant a read of a skill or a guide is made at. A request that also
    names a revision by number names the revision twice, and a time later than now by
    more than the clock margin has not come yet: both are refused."""
    if revision:
        raise AsOfAmbiguousError(
            "known_as_of asks for the revision in force at a time and revision names one "
            "by number; send one of the two"
        )
    instants = resolve_instants(known_as_of=known_as_of, now=utc_now())
    assert instants is not None  # a request with known_as_of always resolves
    return instants


def second(instants: Instants) -> datetime:
    """The second the record bound falls in: the precision of a skill's acts."""
    return bound_time(instants.record_ns).replace(microsecond=0)


def millisecond(instants: Instants) -> datetime:
    """The millisecond the record bound falls in: the precision of a guide's revisions."""
    at = bound_time(instants.record_ns)
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


async def fenced(org: str, namespace: str, oldest: datetime) -> bool:
    """Whether an erasure of the namespace may be removing the rows an answer was read
    from, the oldest of them recorded at `oldest`. A skill and a guide are removed only
    by an erasure of their namespace, so a user's erasure fences neither and the read
    leaves them out. A ledger that cannot be read fails the request."""
    rows = await ledger_reads.unfinished_reaching(
        org,
        namespace,
        _NO_USER,
        int(as_aware_utc(oldest).timestamp()),
        ledger_reads.LEDGER_CLOCK_MARGIN_S,
    )
    return any(
        may_cover(str(row["scope_type"]), str(row["scope_value"]), namespace) for row in rows
    )


def coverage(
    instants: Instants,
    namespace: str,
    kind: Kind,
    *,
    retained_from: datetime | None,
    same_instant: bool = False,
    todays: tuple[str, ...] = ("access",),
) -> Coverage:
    """The block of a read of one skill or one guide at `instants`. `retained_from` is
    the record time the caller's history of it starts at: the oldest row they may read,
    or a skill's newest `delete` where that is later; None when there is none: a time
    asked before it, or with no row at all, is before the retained history, since rows
    an erasure or a delete removed cannot be told from rows that never were.
    `same_instant` says a row is recorded in the very second (a skill) or millisecond
    (a guide) asked: it is counted, and may have been written after the time asked."""
    reasons: list[tuple[GapReason, int | None]] = []
    first = None if retained_from is None else as_aware_utc(retained_from)
    if first is None or first > bound_time(instants.record_ns):
        reasons.append(("before_retained_history", None))
    if not instants.settled:
        reasons.append(("pending", None))
    if same_instant:
        reasons.append(("below_precision", 1))
    others = [
        KindCoverage(kind=other, level="none", reason=_ONE_KIND)
        for other in KIND_LEVELS
        if other != kind
    ]
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[kind_coverage(kind, retained_from=first), *others],
        gaps=[Gap(kind=kind, reason=reason, count=count) for reason, count in reasons],
        todays=list(todays),
        retention_days=None,
    )
