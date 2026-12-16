"""What one key held at a record time, about a world time.

`decide` is the one rule every read of the past applies to the held versions of a key.
K (`record_ns`) is the record time: only versions Loom had committed by K count. V
(`world`) is the world time asked about; without it the answer is the head at K, judged
as the calling op's read with no time field would have judged it then.

With V the counted versions are walked newest first. A version whose content starts at
or before V decides: it answers while V is before its end, and after its end the answer
is that the content had ended, so an older version never resumes. A version that starts
after V is skipped, so the version it replaced still answers for the dates before it. A
version with no stated start whose anchor and first write are not before its end held
from an unknown time until that end: it reads as one stated to hold from the earliest
time, so it answers at any date before its end. A bounded correction (`source_trace`
starting `amend:`) decides only inside its own span, and the head's copy written above
it holds from the span's end at the earliest.

Pure: no I/O, and no store type. A caller passes rows of any type with the columns of
`HeldVersion`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from server.core.datetimes import as_aware_utc
from server.core.past_time import record_bound_ns
from server.memory.domain.delete_marks import is_amend

Verdict = Literal[
    "value",
    "no_recorded_assertion",
    "not_retained",
    "withdrawn",
    "ended",
    "redacted",
    "pending",
]
StartBasis = Literal["stated", "anchor", "first_write"]

_SECOND_NS = 1_000_000_000


class HeldVersion(Protocol):
    """The columns of one held version the rule reads. Times are UTC, naive or aware."""

    @property
    def version(self) -> int: ...
    @property
    def invalid_at(self) -> datetime | None: ...
    @property
    def tombstoned_at(self) -> datetime | None: ...
    @property
    def expires_at(self) -> datetime | None: ...
    @property
    def valid_at(self) -> datetime | None: ...
    @property
    def valid_to(self) -> datetime | None: ...
    @property
    def temporal_anchor(self) -> datetime | None: ...
    @property
    def created_at(self) -> datetime: ...
    @property
    def status(self) -> str: ...
    @property
    def redacted_at(self) -> datetime | None: ...
    @property
    def redaction_reason(self) -> str: ...
    @property
    def source_trace(self) -> str: ...


@dataclass(frozen=True)
class Decision[R: HeldVersion]:
    verdict: Verdict
    # The version that decided; None when no version did, or when it is withheld.
    row: R | None = None
    # The deciding version's world start, and where it came from; no start (with the
    # basis it would have come from) when the version held from an unknown time until
    # its end (`world_start`).
    valid_from: datetime | None = None
    valid_basis: StartBasis | None = None
    # False when the time the deciding version's status took effect is not recorded, or
    # the version that would say so was not read.
    status_dated: bool = True
    # The caller's bound on rows ended the walk: an older, unread version may decide.
    cut: bool = False
    # The deciding version has no stated world start and the caller asked for stated ones.
    date_not_stated: bool = False
    # The newest delete at or before K, when there is one.
    last_delete: R | None = None


def _second_ns(at: datetime) -> int:
    """The first nanosecond of the second `at` falls in: a DateTime column holds whole
    seconds, so its value says no more than that the event fell inside that second."""
    return record_bound_ns(at.replace(microsecond=0)) - 999


def _passed(at: datetime | None, record_ns: int) -> bool:
    """A whole-second column's time had come by K."""
    return at is not None and _second_ns(at) <= record_ns


def world_start(row: HeldVersion) -> tuple[datetime | None, StartBasis]:
    """When a version's content starts to hold, and where that time came from: the
    stated start, else the time its text anchors to, else the key's first write. A
    stand-in for a stated start that is not before the version's end gives way to the
    next; with none left, the content held from an unknown time until its end: no start,
    and the basis of the first stand-in. A fact said to have ended on a date, with no
    start given, anchors to that date and is first written after it."""
    if row.valid_at is not None:
        return as_aware_utc(row.valid_at), "stated"
    stand_ins: list[tuple[datetime, StartBasis]] = [(as_aware_utc(row.created_at), "first_write")]
    if row.temporal_anchor is not None:
        stand_ins.insert(0, (as_aware_utc(row.temporal_anchor), "anchor"))
    for start, basis in stand_ins:
        if start_before_end(start, row.valid_to) is not None:
            return start, basis
    return None, stand_ins[0][1]


def start_before_end(start: datetime | None, end: datetime | None) -> datetime | None:
    """`start`, or None when it is not before `end`."""
    if start is None or end is None or as_aware_utc(start) < as_aware_utc(end):
        return start
    return None


def is_correction(source_trace: str) -> bool:
    """Whether a version is a bounded correction: its `source_trace` starts `amend:`."""
    return is_amend(source_trace)


def retirement_time(version: int, invalid_at: datetime | None) -> datetime | None:
    """When the retirement a version records took effect; None when it records none.
    A retirement is dated at or after its own stamp. A later write of a retired key
    carries the key's `invalid_at` forward, older than the write's stamp: that write
    records no retirement."""
    if invalid_at is None or _second_ns(invalid_at) + _SECOND_NS <= version:
        return None
    return as_aware_utc(invalid_at)


def _counts(row: HeldVersion, record_ns: int) -> bool:
    """A version counts at K once it is stamped and, for a retirement, once it happened.
    A judged retirement is stamped one above the version it retires, whenever it is
    written, and carries its real time in `invalid_at`."""
    return row.version <= record_ns and (
        row.invalid_at is None or _second_ns(row.invalid_at) <= record_ns
    )


def _removed(row: HeldVersion, anonymized_through: int | None) -> bool:
    return row.redacted_at is not None or (
        anonymized_through is not None and row.version <= anonymized_through
    )


def _status_dated(row: HeldVersion, newest_first: Sequence[HeldVersion], truncated: bool) -> bool:
    """False for a version stamped one above the version below it with no `invalid_at`:
    it was stamped from the version it marks, not from the clock (a judged conflict
    mark), so when its status took effect is not recorded. False too when the caller's
    bound left the version below it unread: it may be such a mark."""
    if row.invalid_at is not None:
        return True
    below = next((r.version for r in newest_first if r.version < row.version), None)
    if below is None:
        return not truncated
    return row.version != below + 1


def decide[R: HeldVersion](
    rows: Iterable[R],
    record_ns: int,
    world: datetime | None,
    *,
    served: Collection[str] | None,
    ends_apply: bool,
    expiry_applies: bool = True,
    stated_dates_only: bool = False,
    anonymized_through: int | None = None,
    first_write: datetime | None = None,
    settled: bool = True,
    exact_version: int | None = None,
    truncated: bool = False,
) -> Decision[R]:
    """What the key whose held versions are `rows` (any order) answers at K about V.

    `served` is the set of statuses the calling op serves, or None for every status;
    `ends_apply` and `expiry_applies` say whether its read with no time field hides a
    head past its `valid_to` and its `expires_at`. `anonymized_through` is the newest
    version of the key whose `redaction_reason` starts with `expired:anonymize`: every
    version at or below it is redacted. `first_write` is the key's first write, when the
    caller knows it. `settled` is false while a write may still land at or below K.
    `exact_version` asks for that one revision whatever came after it. `truncated`
    says `rows` holds only the newest versions up to the caller's bound."""
    newest_first = sorted(rows, key=lambda r: r.version, reverse=True)

    def answer(verdict: Verdict, row: R, last_delete: R | None = None) -> Decision[R]:
        start, basis = world_start(row)
        dated = _status_dated(row, newest_first, truncated)
        return Decision(verdict, row, start, basis, status_dated=dated, last_delete=last_delete)

    def state(row: R, last_delete: R | None) -> Decision[R]:
        if served is not None and row.status not in served:
            return answer("withdrawn", row, last_delete)
        if _removed(row, anonymized_through):
            return answer("redacted", row, last_delete)
        basis = world_start(row)[1]
        if stated_dates_only and basis != "stated":
            # Withheld, and no older version answers in its place.
            return Decision(
                "no_recorded_assertion",
                valid_basis=basis,
                date_not_stated=True,
                last_delete=last_delete,
            )
        return answer("value", row, last_delete)

    if exact_version is not None:
        exact = next((r for r in newest_first if r.version == exact_version), None)
        if exact is None or exact.tombstoned_at is not None:
            return Decision("no_recorded_assertion")
        return answer("redacted" if _removed(exact, anonymized_through) else "value", exact)

    counted = [r for r in newest_first if _counts(r, record_ns)]
    if not counted:
        if not settled:
            return Decision("pending")
        if truncated:
            return Decision("no_recorded_assertion", cut=True)
        if first_write is not None and _second_ns(first_write) + _SECOND_NS <= record_ns:
            return Decision("not_retained")
        return Decision("no_recorded_assertion")

    deleted_at = next((i for i, r in enumerate(counted) if r.tombstoned_at is not None), None)
    last_delete = None if deleted_at is None else counted[deleted_at]
    # The versions the rule reads: those above the last delete.
    live = counted if deleted_at is None else counted[:deleted_at]
    if not live:
        return Decision("no_recorded_assertion", last_delete=last_delete)
    head = live[0]
    if expiry_applies and _passed(head.expires_at, record_ns):
        return answer("ended", head, last_delete)

    if world is None:
        if ends_apply and _passed(head.valid_to, record_ns):
            return answer("ended", head, last_delete)
        return state(head, last_delete)

    asked = as_aware_utc(world)
    for i, row in enumerate(live):
        start = world_start(row)[0]
        end = None if row.valid_to is None else as_aware_utc(row.valid_to)
        if is_correction(row.source_trace):
            if end is not None and (start is None or start <= asked) and asked < end:
                return state(row, last_delete)
            continue
        below = live[i + 1] if i + 1 < len(live) else None
        if below is not None and is_correction(below.source_trace) and below.valid_to is not None:
            # The copy `memory.amend` writes two stamps above a correction holds from the
            # span's end at the earliest, whatever start the build that wrote it gave it.
            span_end = as_aware_utc(below.valid_to)
            start = span_end if start is None or start < span_end else start
        if start is not None and start > asked:
            continue
        if end is not None and asked >= end:
            return answer("ended", row, last_delete)
        return state(row, last_delete)
    # An unread version below the caller's bound may decide; below a delete none can.
    cut = truncated and last_delete is None
    return Decision("no_recorded_assertion", cut=cut, last_delete=last_delete)


# Every value of the `status` column.
_STATUSES = (
    "active",
    "conflicted",
    "tombstoned",
    "duplicate",
    "superseded",
    "rejected",
    "proposed",
)


def list_served_statuses(
    *,
    include_duplicates: bool = False,
    include_superseded: bool = False,
    include_proposed: bool = False,
) -> tuple[str, ...]:
    """The statuses `memory.list` serves: every status but `rejected`, less `duplicate`,
    `superseded` and `proposed` unless its flag asks for it. The list's statement and
    the rule both take this set."""
    hidden = {"rejected"}
    if not include_duplicates:
        hidden.add("duplicate")
    if not include_superseded:
        hidden.add("superseded")
    if not include_proposed:
        hidden.add("proposed")
    return tuple(s for s in _STATUSES if s not in hidden)


ChangeKind = Literal["added", "revised", "retired", "deleted", "restored"]
CHANGE_KINDS: tuple[ChangeKind, ...] = ("added", "revised", "retired", "deleted", "restored")
# The statuses of a version that is in force: `change_kind` and its statement both take
# this set.
CHANGE_LIVE_STATUSES = ("active", "conflicted")


def change_kind(
    *,
    before_status: str | None,
    before_deleted: bool,
    after_status: str,
    after_deleted: bool,
    deleted_between: bool,
) -> ChangeKind:
    """How a key changed between two record times, from its newest counted version at
    each. `before_status` is None for a key with no counted version at the earlier
    time; `deleted_between` says a delete newer than the before version counts at the
    later time. A version is live when it is not a delete and its status is `active`
    or `conflicted`. The first test that holds decides:

    1. the after version is a delete: `deleted`, also for a key written and deleted
       between the two times;
    2. no counted version at the earlier time: `added`;
    3. the after version is live and the before version is a delete, or a delete lies
       between them: `restored`;
    4. the after version is live and the before version is not: `added`;
    5. the before version is live and the after version is not: `retired`;
    6. otherwise `revised`."""
    if after_deleted:
        return "deleted"
    if before_status is None:
        return "added"
    after_live = after_status in CHANGE_LIVE_STATUSES
    before_live = not before_deleted and before_status in CHANGE_LIVE_STATUSES
    if after_live and (before_deleted or deleted_between):
        return "restored"
    if after_live and not before_live:
        return "added"
    if before_live and not after_live:
        return "retired"
    return "revised"
