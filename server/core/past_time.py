"""The instants of a read of the past, and the statement of what such a read covers.

A memory has two clocks. Record time is when Loom committed a version: the `version`
stamp, epoch nanoseconds. World time is when the content says it held. `resolve_instants`
turns a request's time fields into one record bound and an optional world instant, and
refuses a request that names the record time twice or names one that has not come yet.
`Coverage` is the block an answer about the past carries: which clock it read, which
kinds it could answer for, and every reason the answer may be incomplete.

No I/O: every plane's domain and api code may import this module.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from server.core.datetimes import UNIX_EPOCH, as_aware_utc
from server.core.errors import AsOfAmbiguousError, KnownAsOfInFutureError
from server.settings import settings

# not a setting: the clock tolerance between servers, which the erasure ledger uses too
CLOCK_MARGIN_S = 60

Clock = Literal["record", "world", "both"]


def record_bound_ns(instant: datetime) -> int:
    """The last nanosecond of the microsecond `instant` names, as an epoch-nanosecond
    stamp (a naive value is UTC). A version stamped inside that microsecond is at or
    below the bound, so a read or a rollback at a version's recorded time holds it."""
    elapsed = as_aware_utc(instant) - UNIX_EPOCH
    micros = (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds
    return micros * 1_000 + 999


def bound_time(ns: int) -> datetime:
    """The microsecond an epoch-nanosecond stamp falls in, as aware UTC."""
    return UNIX_EPOCH + timedelta(microseconds=ns // 1_000)


def settle_seconds() -> float:
    """How long after an instant a write may still land with a stamp that old: a read
    and a write may each run to their deadline, on a clock up to the margin behind."""
    return settings.ch_timeout_read_s + settings.ch_timeout_write_s + CLOCK_MARGIN_S


def settled_at(record_ns: int, now: datetime) -> bool:
    """Whether the stamp `record_ns` is older than the settle window, so no write can
    still land at or below it."""
    return record_ns <= record_bound_ns(now - timedelta(seconds=settle_seconds()))


@dataclass(frozen=True)
class Instants:
    """What a request's time fields resolve to."""

    clock: Clock
    # The highest version stamp the read counts.
    record_ns: int
    # The world instant asked about; None on a question about the record alone.
    world: datetime | None = None
    # The request named no record time, so the read is of what is held now.
    record_defaulted: bool = False
    # No write can still land at or below `record_ns`.
    settled: bool = True
    # The exact revision asked for, when the request named one.
    version: int | None = None


def resolve_instants(
    *,
    known_as_of: datetime | None = None,
    as_of: datetime | None = None,
    as_of_basis: str | None = None,
    version: int | None = None,
    now: datetime,
) -> Instants | None:
    """The instants a request reads at, or None for a request with no time field.

    `known_as_of` is a record time and `as_of` a world time, except that `as_of` with
    `as_of_basis="knowledge_time"` is the record time. `version` names one revision by
    its stamp. A request that names the record time twice is refused, and so is a
    record time later than `now` by more than the clock margin."""
    if version is not None and (known_as_of is not None or as_of is not None):
        raise AsOfAmbiguousError(
            "version names one revision and cannot be combined with known_as_of or as_of; "
            "send version alone, or the instants without it"
        )
    as_of_is_record = as_of_basis == "knowledge_time"
    if known_as_of is not None and as_of_is_record:
        raise AsOfAmbiguousError(
            'known_as_of and as_of_basis="knowledge_time" both name the record time; '
            "send known_as_of for the record time and as_of, without as_of_basis, for the "
            "world time"
        )
    world = None if as_of is None or as_of_is_record else as_aware_utc(as_of)
    if version is not None:
        record_ns, field = version, "version"
    elif known_as_of is not None:
        record_ns, field = record_bound_ns(known_as_of), "known_as_of"
    elif as_of is not None and as_of_is_record:
        record_ns, field = record_bound_ns(as_of), "as_of"
    elif world is not None:
        # What is held now, as for any read with no time field: settled.
        return Instants("world", record_bound_ns(now), world, record_defaulted=True)
    else:
        return None

    if record_ns > record_bound_ns(now + timedelta(seconds=CLOCK_MARGIN_S)):
        raise KnownAsOfInFutureError(
            f"{field} is a record time in the future; send an instant at or before now, "
            "or leave it out to read what is held now"
        )
    settled = settled_at(record_ns, now)
    clock: Clock = "record" if world is None else "both"
    return Instants(clock, record_ns, world, settled=settled, version=version)


Kind = Literal[
    "memory",
    "shared",
    "documents",
    "skills",
    "guides",
    "receipts",
    "graph",
    "conversations",
    "code",
    "tracker",
]
Level = Literal["exact", "identified", "today_only", "none"]
GapReason = Literal[
    "before_retained_history",
    "retention_window",
    "not_recorded",
    "pending",
    "cut",
    "date_not_stated",
    "below_precision",
    "todays",
]

_GAP_PHRASES: dict[str, str] = {
    "before_retained_history": "the time asked is before retained history",
    "retention_window": "a retention window removed content",
    "not_recorded": "history of this kind is not recorded",
    "pending": "writes near the time asked may still arrive",
    "cut": "the answer was cut at its bound",
    "below_precision": "the time asked is finer than the recorded precision",
    "todays": "today's state stands in for part of the content",
}
_STANDING = (
    "Content removed on request or by a retention window is not returned. "
    "Access is checked as of now."
)


class KindCoverage(BaseModel):
    """How well one kind of content is answered for at the instants asked."""

    kind: Kind
    # exact: the content held then. identified: which items, with today's content.
    # today_only: today's state. none: the op does not read this kind.
    level: Level
    # The earliest record time history of this kind is held from.
    retained_from: datetime | None = None
    # Why the level is not exact.
    reason: str | None = None


# Why a kind no read of the past reconstructs is at `none`.
_NOT_READ = "this kind is not read at a past time"
# The level a read of the past reconstructs each kind at, and the reason of a level that
# is not exact. A content read names the kind it read; the statement of what a namespace
# can answer for names every kind. A kind becomes reconstructible by changing its entry.
KIND_LEVELS: dict[Kind, tuple[Level, str | None]] = {
    "memory": ("exact", None),
    "shared": ("exact", None),
    "documents": ("identified", "the passages recorded then, with today's title and tags"),
    "skills": ("exact", None),
    "guides": ("exact", None),
    "receipts": ("none", _NOT_READ),
    "graph": ("today_only", "the graph is read as projected today"),
    "conversations": ("none", _NOT_READ),
    "code": ("none", _NOT_READ),
    "tracker": ("none", _NOT_READ),
}


def kind_coverage(kind: Kind, *, retained_from: datetime | None = None) -> KindCoverage:
    """How well `kind` is answered for, at the level and with the reason `KIND_LEVELS`
    gives it."""
    level, reason = KIND_LEVELS[kind]
    return KindCoverage(kind=kind, level=level, retained_from=retained_from, reason=reason)


class Gap(BaseModel):
    """One reason the answer may leave something out."""

    kind: Kind
    reason: GapReason
    # How many items the reason applies to, when it is counted.
    count: int | None = Field(default=None, ge=0)


class Precision(BaseModel):
    """The precision of the record clock the answer was read on."""

    record_clock: Literal["server_stamp_ns"] = "server_stamp_ns"
    # Seconds two servers' clocks may differ by.
    tolerance_s: int = CLOCK_MARGIN_S
    # Seconds after an instant during which a write may still land at it.
    settle_s: float
    # Seconds a document's retirement time is recorded to.
    documents_s: int = 1
    # False while the record time asked lies inside the settle window.
    settled: bool


class ValidBasis(BaseModel):
    """How many items took their world start from each source."""

    stated: int = Field(default=0, ge=0)
    anchor: int = Field(default=0, ge=0)
    first_write: int = Field(default=0, ge=0)


class Coverage(BaseModel):
    """What an answer about the past covers, and what it may leave out."""

    clock: Clock
    # The record instant the read used.
    known_as_of: datetime
    # True when the request named no record time and the read used now.
    record_defaulted: bool
    # The world instant asked about, or null.
    as_of: datetime | None
    # The one namespace read.
    namespace: str
    # True exactly when `gaps` is empty.
    complete: bool
    kinds: list[KindCoverage]
    gaps: list[Gap]
    # What in the answer is today's state, not the state at the instants asked.
    todays: list[str]
    precision: Precision
    # The retention window in force, in days, or null.
    retention_days: int | None
    # Counts by the source of the world start; world questions only.
    valid_basis: ValidBasis | None = None
    # The block in one line.
    summary: str


def _stamp(instant: datetime) -> str:
    return as_aware_utc(instant).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _day(instant: datetime) -> str:
    return f"{as_aware_utc(instant).astimezone(UTC):%Y-%m-%d}"


def _gap_phrase(gap: Gap, retained_from: datetime | None, said: Mapping[GapReason, str]) -> str:
    if gap.kind == "shared" and gap.count is not None:
        # Counted shared copies: those written before the history of shared copies
        # began, and those whose newest row the history does not hold yet.
        one = gap.count == 1
        if gap.reason == "before_retained_history":
            return f"{gap.count} predate{'s' if one else ''} retained history"
        if gap.reason == "pending":
            return f"{gap.count} {'is' if one else 'are'} still arriving"
    if gap.reason in said:
        return said[gap.reason]
    if gap.reason == "before_retained_history" and retained_from is not None:
        return f"{_GAP_PHRASES[gap.reason]}, which starts {_day(retained_from)}"
    if gap.reason != "date_not_stated":
        return _GAP_PHRASES[gap.reason]
    if gap.count is None:
        return "some items have no stated date"
    return f"{gap.count} item{' has' if gap.count == 1 else 's have'} no stated date"


def _listed(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _subject(kind: Kind) -> str:
    return "Shared copies" if kind == "shared" else kind.capitalize()


def _further_kind(kind: KindCoverage, gaps: list[Gap]) -> str:
    """The sentence of a kind named after the first: its level, and for shared copies
    what the answer holds of them: complete, from where their history starts, or each
    gap of the kind."""
    if kind.kind != "shared":
        return f"{_subject(kind.kind)}: {kind.level.replace('_', ' ')}."
    own = [g for g in gaps if g.kind == kind.kind]
    if own:
        # The words a read gives for a reason are of its first kind, not of this one.
        state = "; ".join(_gap_phrase(g, kind.retained_from, {}) for g in own)
    elif kind.retained_from is not None:
        state = f"complete from {_day(kind.retained_from)}"
    else:
        state = "complete"
    return f"{_subject(kind.kind)}: {state}."


def summary_sentence(
    *,
    clock: Clock,
    known_as_of: datetime,
    as_of: datetime | None,
    namespace: str,
    kinds: list[KindCoverage],
    gaps: list[Gap],
    todays: list[str],
    searched: bool = False,
    gap_phrases: Mapping[GapReason, str] | None = None,
) -> str:
    """The coverage block as one line: the question, whether the answer is complete,
    the level of each further kind a read of the past reads (for shared copies, whether
    they are complete and from when, or their gaps), what is today's, and the
    two sentences every answer about the past ends with. `searched` (a search, which
    reads one namespace where today's may read several) says so after naming it.
    `gap_phrases` gives the words of a gap reason for an answer the reason's usual
    words do not describe."""
    first = kinds[0] if kinds else None
    subject = _subject(first.kind if first else "memory")
    recorded = f"as recorded at {_stamp(known_as_of)}"
    if clock == "record" or as_of is None:
        lead = f"{subject} {recorded}"
    else:
        lead = f"{subject} about {_stamp(as_of)} {'as held now' if clock == 'world' else recorded}"
    retained_from = first.retained_from if first is not None else None
    said = gap_phrases or {}
    # Shared copies named after the first kind say their own gaps in their sentence.
    shared_apart = any(k.kind == "shared" for k in kinds[1:])
    own = [g for g in gaps if not (shared_apart and g.kind == "shared")]
    if own:
        state = "incomplete: " + "; ".join(_gap_phrase(g, retained_from, said) for g in own) + "."
    elif retained_from is not None:
        state = f"complete from {_day(retained_from)}."
    else:
        state = "complete."
    # An answer that names no namespace (an id that resolves to none) names none here.
    where = f" in namespace {namespace}" if namespace else ""
    parts = [f"{lead}{where}: {state}"]
    if searched:
        parts.append("Only this namespace was searched.")
    parts += [_further_kind(k, gaps) for k in kinds[1:] if k.level != "none"]
    shown = [t for t in todays if t != "access"]
    if shown:
        verb = "is" if len(shown) == 1 else "are"
        listed = _listed(shown)
        parts.append(f"{listed[:1].upper()}{listed[1:]} {verb} today's.")
    parts.append(_STANDING)
    return " ".join(parts)


def build_coverage(
    instants: Instants,
    *,
    namespace: str,
    kinds: list[KindCoverage],
    gaps: list[Gap],
    todays: list[str],
    retention_days: int | None,
    valid_basis: ValidBasis | None = None,
    searched: bool = False,
    gap_phrases: Mapping[GapReason, str] | None = None,
) -> Coverage:
    """The coverage block of an answer read at `instants`; `searched` for a search's,
    and `gap_phrases` as `summary_sentence` takes them."""
    known_as_of = bound_time(instants.record_ns)
    return Coverage(
        clock=instants.clock,
        known_as_of=known_as_of,
        record_defaulted=instants.record_defaulted,
        as_of=instants.world,
        namespace=namespace,
        complete=not gaps,
        kinds=kinds,
        gaps=gaps,
        todays=todays,
        precision=Precision(settle_s=settle_seconds(), settled=instants.settled),
        retention_days=retention_days,
        valid_basis=valid_basis,
        summary=summary_sentence(
            clock=instants.clock,
            known_as_of=known_as_of,
            as_of=instants.world,
            namespace=namespace,
            kinds=kinds,
            gaps=gaps,
            todays=todays,
            searched=searched,
            gap_phrases=gap_phrases,
        ),
    )


# Why a read that answers one kind names every other kind at `none`.
ONE_KIND = "this read answers one kind"


def todays_coverage(
    as_of: datetime, *, namespace: str, kind: KindCoverage, todays: list[str], now: datetime
) -> Coverage:
    """The block of a read that filters today's state by the world time `as_of` and
    reads no history: `kind` is the one kind it answers, at a level below `exact`, and
    `todays` names what in the answer is today's. The answer is never complete: its one
    gap says today's state stands in."""
    instants = resolve_instants(as_of=as_of, now=now)
    assert instants is not None  # a world time alone always resolves
    others = [
        KindCoverage(kind=other, level="none", reason=ONE_KIND)
        for other in KIND_LEVELS
        if other != kind.kind
    ]
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[kind, *others],
        gaps=[Gap(kind=kind.kind, reason="todays")],
        todays=todays,
        retention_days=None,
    )
