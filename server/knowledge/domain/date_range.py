"""The date range a read filters by: `since` and `until`, both inclusive, compared with
an item's date, a document's `dated_at` (its source date, else its write time) or a
memory row's `valid_at` (else its `created_at`). Pure: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from server.core.datetimes import to_naive_utc, to_naive_utc_second
from server.core.errors import DateRangeEmptyError

# The first and last second a DateTime column holds. A bound outside them is moved to
# the nearer one, which keeps the rows the bound keeps. An `until` before the first is
# the exception: an item may be dated that second and the bound is inclusive, so that
# range is `_NOTHING`.
_FIRST = datetime(1970, 1, 1)
_LAST = datetime(2106, 2, 7, 6, 28, 15)


@dataclass(frozen=True)
class DateRange:
    """The bounds as a statement binds them: naive UTC to the second, each inclusive,
    None for an open side."""

    since: datetime | None = None
    until: datetime | None = None

    def holds(self, dated_at: datetime) -> bool:
        """Whether `dated_at` (aware, or naive UTC) is inside the range, as the
        statement's `dated_at >= since AND dated_at <= until` decides it."""
        at = to_naive_utc_second(dated_at)
        return (self.since is None or at >= self.since) and (self.until is None or at <= self.until)


# No date is at or after the last second and at or before the first.
_NOTHING = DateRange(_LAST, _FIRST)


def _utc(at: datetime) -> datetime:
    """`at` as naive UTC; the nearer end of `datetime`'s own range when the offset
    carries the time past it."""
    try:
        return to_naive_utc(at)
    except OverflowError:
        return datetime.max if at.year > 1 else datetime.min


def _bound(at: datetime, *, up: bool) -> datetime:
    """`at` as naive UTC on a whole second of the column: a lower bound rounds up and
    an upper bound down, so a fraction of a second never admits a row outside it."""
    naive = _utc(at)
    if naive < _FIRST:
        return _FIRST
    if naive >= _LAST:
        return _LAST
    whole = naive.replace(microsecond=0)
    return whole + timedelta(seconds=1) if up and whole != naive else whole


def date_range(since: datetime | None, until: datetime | None) -> DateRange | None:
    """The range a request's `since` and `until` name; None when it names neither, and
    one that holds no date when `until` is before the first second an item's date can
    hold. `DateRangeEmptyError` when `until` is earlier than `since`."""
    if since is None and until is None:
        return None
    if since is not None and until is not None and until < since:
        raise DateRangeEmptyError(
            "until is earlier than since, so nothing is inside the range: swap them"
        )
    if until is not None and _utc(until) < _FIRST:
        return _NOTHING
    return DateRange(
        None if since is None else _bound(since, up=True),
        None if until is None else _bound(until, up=False),
    )


__all__ = ["DateRange", "date_range"]
