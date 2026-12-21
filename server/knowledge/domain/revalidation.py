"""The rotation of a source's revalidation pass (`server/knowledge/app/revalidation.py`),
kept in its sync state under `revalidate`: where the pass resumes, and an upper bound on
when the previous rotation re-read each copy. Pure: no I/O.

A rotation visits the source's copies in address order, over as many passes as it takes,
and keeps one mark per pass: the address the pass is done with and the time the pass
started. Once it reaches the last address it becomes the previous rotation. The previous
rotation re-read an address no later than the first of its marks at or past the address
plus one turn's length (`checked_by`): a mark records the pass's start, and a pass ends
within its turn. So the pass never re-reads a copy checked within the age. Each rotation
visits the addresses in the order the previous one did, so that bound grows along it: the
first copy whose bound is within the age ends the pass, since every later copy was
checked later still.
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

MARKS_MAX = 24  # not a setting: marks a rotation keeps, halved when over, the last kept
PAGE = 500  # not a setting: copies one page read returns
SCAN_PAGES = 40  # not a setting: pages one pass reads, so it scans 20,000 copies at most

Verdict = Literal["due", "young_check", "young_write"]

_TIMES = ("rotation_started_at", "previous_rotation_started_at", "previous_rotation_ended_at")
_MARKS = ("marks", "previous_marks")


@dataclass
class Rotation:
    """One source's rotation. Times are ISO 8601 UTC; a mark is `[address, time]`."""

    after: str = ""  # the last address the rotation is done with
    rotation_started_at: str = ""  # '' while no rotation is in progress
    marks: list[list[str]] = field(default_factory=list)
    previous_rotation_started_at: str = ""
    previous_rotation_ended_at: str = ""
    previous_marks: list[list[str]] = field(default_factory=list)


def iso(at: datetime) -> str:
    """`at` as a rotation stores a time: ISO 8601 UTC to the second."""
    return at.astimezone(UTC).isoformat(timespec="seconds")


def _at(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _time_ok(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    try:
        _at(text)
    except ValueError:
        return False
    return True


def _marks_ok(marks: Any) -> bool:
    return isinstance(marks, list) and all(
        isinstance(m, list) and len(m) == 2 and isinstance(m[0], str) and _time_ok(m[1])
        for m in marks
    )


def rotation_of(stored: Any) -> Rotation:
    """The rotation a sync state's `revalidate` entry holds. An entry that is missing or
    malformed in any field reads as a new rotation and never raises; keys this build does
    not know are left to the caller, whose write keeps them."""
    if not isinstance(stored, Mapping):
        return Rotation()
    after = stored.get("after", "")
    times = [stored.get(name, "") for name in _TIMES]
    marks = [stored.get(name, []) for name in _MARKS]
    if not (
        isinstance(after, str)
        and all(t == "" or _time_ok(t) for t in times)
        and all(_marks_ok(m) for m in marks)
    ):
        return Rotation()
    started, previous_started, previous_ended = times
    return Rotation(
        after=after,
        rotation_started_at=started,
        marks=[list(m) for m in marks[0]],
        previous_rotation_started_at=previous_started,
        previous_rotation_ended_at=previous_ended,
        previous_marks=[list(m) for m in marks[1]],
    )


def checked_by(r: Rotation, uri: str, *, slack_s: int) -> datetime | None:
    """An upper bound on when the previous rotation re-read `uri`: the time of its first
    kept mark at or past `uri`, or its end when no kept mark reaches it, plus `slack_s`
    (one turn's length); None without a previous rotation."""
    if not r.previous_rotation_ended_at:
        return None
    i = bisect.bisect_left(r.previous_marks, uri, key=lambda m: m[0])
    at = r.previous_marks[i][1] if i < len(r.previous_marks) else r.previous_rotation_ended_at
    return _at(at) + timedelta(seconds=slack_s)


def due(
    r: Rotation,
    copy_uri: str,
    written_at: datetime,
    *,
    now: datetime,
    age: timedelta,
    slack_s: int,
) -> Verdict:
    """`young_check` when the previous rotation re-read the copy within `age` (every
    later address was re-read later still: the pass stops); `young_write` when the copy
    was written within `age` (it waits for the next rotation, and this one goes on);
    else `due`. A copy exactly `age` old is due."""
    bound = checked_by(r, copy_uri, slack_s=slack_s)
    if bound is not None and now - bound < age:
        return "young_check"
    if now - written_at < age:
        return "young_write"
    return "due"


def resting(r: Rotation, *, now: datetime, age: timedelta) -> bool:
    """No rotation is in progress and the previous one started within `age`."""
    if r.after or r.rotation_started_at or not r.previous_rotation_started_at:
        return False
    return now - _at(r.previous_rotation_started_at) < age


def mark(marks: list[list[str]], cursor: str, at: str) -> None:
    """Add the mark of one pass that is done with `cursor`; none when it moved no
    further than the last mark, which already bounds every address up to it. Over
    `MARKS_MAX`, keep the last mark and every second one before it: a dropped mark's
    addresses take the next kept mark's later time, still an upper bound."""
    if not cursor or (marks and marks[-1][0] >= cursor):
        return
    marks.append([cursor, at])
    if len(marks) > MARKS_MAX:
        marks[:] = marks[::-2][::-1]


def advance(r: Rotation, cursor: str, *, ended: bool, now: datetime) -> Rotation:
    """The rotation after a pass done with `cursor`: `after` moves to it, with one mark.
    When `ended`, the rotation becomes the previous one, ending `now`, and no rotation is
    in progress."""
    at = iso(now)
    marks = [list(m) for m in r.marks]
    mark(marks, cursor, at)
    if not ended:
        return replace(r, after=cursor, marks=marks)
    return Rotation(
        previous_rotation_started_at=r.rotation_started_at or at,
        previous_rotation_ended_at=at,
        previous_marks=marks,
    )
