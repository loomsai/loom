"""The revalidation rotation's pure rules (`server/knowledge/domain/revalidation.py`): the
upper bound on when the previous rotation re-read a copy, which copies are due, when a
rotation rests, how its marks stay bounded, and how a stored entry is read back."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.domain.revalidation import (
    MARKS_MAX,
    Rotation,
    advance,
    checked_by,
    due,
    iso,
    mark,
    resting,
    rotation_of,
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
AGE = timedelta(days=7)
SLACK = 600


def _ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _previous(*marks: tuple[str, float], ended_days: float = 8.0) -> Rotation:
    """A finished previous rotation with `marks` (address, days ago), ended `ended_days`
    ago."""
    return Rotation(
        previous_rotation_started_at=iso(_ago(20)),
        previous_rotation_ended_at=iso(_ago(ended_days)),
        previous_marks=[[uri, iso(_ago(days))] for uri, days in marks],
    )


def test_checked_by_takes_the_first_mark_at_or_past_the_address_plus_the_slack() -> None:
    r = _previous(("doc://b", 12), ("doc://d", 10), ended_days=9)
    slack = timedelta(seconds=SLACK)
    assert checked_by(r, "doc://a", slack_s=SLACK) == _ago(12) + slack
    assert checked_by(r, "doc://b", slack_s=SLACK) == _ago(12) + slack
    assert checked_by(r, "doc://c", slack_s=SLACK) == _ago(10) + slack
    # Past the last kept mark: the rotation's end.
    assert checked_by(r, "doc://e", slack_s=SLACK) == _ago(9) + slack


def test_checked_by_is_none_without_a_previous_rotation() -> None:
    in_progress = Rotation(after="doc://b", rotation_started_at=iso(_ago(1)))
    assert checked_by(in_progress, "doc://a", slack_s=SLACK) is None


def test_mark_halving_keeps_the_last_mark_and_at_most_the_bound() -> None:
    marks: list[list[str]] = []
    for i in range(200):
        mark(marks, f"doc://{i:04d}", iso(NOW + timedelta(minutes=i)))
        assert len(marks) <= MARKS_MAX
        assert marks[-1][0] == f"doc://{i:04d}"
    cursors = [m[0] for m in marks]
    assert cursors == sorted(cursors)


def test_mark_adds_nothing_for_a_pass_that_did_not_move() -> None:
    marks = [["doc://b", iso(_ago(2))]]
    mark(marks, "doc://b", iso(_ago(1)))
    mark(marks, "", iso(_ago(1)))
    assert marks == [["doc://b", iso(_ago(2))]]


def test_a_copy_the_previous_rotation_checked_within_the_age_stops_the_pass() -> None:
    r = _previous(("doc://b", 3))
    assert due(r, "doc://a", _ago(30), now=NOW, age=AGE, slack_s=SLACK) == "young_check"


def test_a_copy_written_within_the_age_is_skipped() -> None:
    r = _previous(("doc://b", 12))
    assert due(r, "doc://a", _ago(2), now=NOW, age=AGE, slack_s=SLACK) == "young_write"
    assert due(Rotation(), "doc://a", _ago(2), now=NOW, age=AGE, slack_s=SLACK) == "young_write"


def test_a_copy_checked_and_written_long_ago_is_due() -> None:
    r = _previous(("doc://b", 12))
    assert due(r, "doc://a", _ago(30), now=NOW, age=AGE, slack_s=SLACK) == "due"
    assert due(Rotation(), "doc://a", _ago(30), now=NOW, age=AGE, slack_s=SLACK) == "due"


def test_a_copy_exactly_the_age_old_is_due() -> None:
    slack = timedelta(seconds=SLACK)
    r = Rotation(
        previous_rotation_started_at=iso(_ago(20)),
        previous_rotation_ended_at=iso(NOW - AGE - slack),
        previous_marks=[],
    )
    assert due(r, "doc://a", NOW - AGE, now=NOW, age=AGE, slack_s=SLACK) == "due"
    assert due(r, "doc://a", NOW - AGE + timedelta(seconds=1), now=NOW, age=AGE, slack_s=SLACK) == (
        "young_write"
    )


def test_a_rotation_rests_within_the_age_of_the_previous_start_only() -> None:
    finished = Rotation(
        previous_rotation_started_at=iso(_ago(3)), previous_rotation_ended_at=iso(_ago(1))
    )
    assert resting(finished, now=NOW, age=AGE)
    assert not resting(Rotation(previous_rotation_started_at=iso(_ago(8))), now=NOW, age=AGE)
    in_progress = Rotation(
        rotation_started_at=iso(_ago(1)),
        previous_rotation_started_at=iso(_ago(3)),
        previous_rotation_ended_at=iso(_ago(2)),
    )
    assert not resting(in_progress, now=NOW, age=AGE)
    assert not resting(Rotation(), now=NOW, age=AGE)


def test_advance_moves_the_cursor_and_an_ended_rotation_becomes_the_previous_one() -> None:
    started = Rotation(rotation_started_at=iso(_ago(1)))
    mid = advance(started, "doc://c", ended=False, now=_ago(0.5))
    assert (mid.after, mid.marks) == ("doc://c", [["doc://c", iso(_ago(0.5))]])
    assert started.marks == []  # the rotation it came from is left as it was
    done = advance(mid, "doc://f", ended=True, now=NOW)
    assert done == Rotation(
        previous_rotation_started_at=iso(_ago(1)),
        previous_rotation_ended_at=iso(NOW),
        previous_marks=[["doc://c", iso(_ago(0.5))], ["doc://f", iso(NOW)]],
    )


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "not an object",
        ["doc://a"],
        {"after": 7},
        {"rotation_started_at": "yesterday"},
        {"marks": "doc://a"},
        {"marks": [["doc://a"]]},
        {"previous_marks": [["doc://a", "not a time"]]},
        {"previous_marks": [[1, iso(NOW)]]},
    ],
)
def test_a_malformed_entry_reads_as_a_new_rotation(stored: object) -> None:
    assert rotation_of(stored) == Rotation()


def test_a_stored_entry_reads_back_and_ignores_keys_it_does_not_know() -> None:
    r = Rotation(
        after="doc://c",
        rotation_started_at=iso(_ago(1)),
        marks=[["doc://c", iso(_ago(1))]],
        previous_rotation_started_at=iso(_ago(9)),
        previous_rotation_ended_at=iso(_ago(8)),
        previous_marks=[["doc://z", iso(_ago(8))]],
    )
    stored = {**asdict(r), "take": 120, "last": {"pass": "complete"}}
    assert rotation_of(stored) == r
