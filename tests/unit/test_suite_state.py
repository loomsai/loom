"""The state of a memory key's content under its regression suite, and each case's
change between the published state and the candidate: both derived from one result
set's outcomes by pure functions."""

from __future__ import annotations

import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import suite_state
from server.knowledge.domain.suite_state import Counts


def test_a_set_with_every_case_passed_is_satisfied() -> None:
    assert suite_state.state(Counts(passed=4, failed=0, unavailable=0), other_set=False) == (
        "satisfied"
    )
    # sets for other content beside it change nothing
    assert suite_state.state(Counts(4, 0, 0), other_set=True) == "satisfied"


def test_a_set_with_a_failed_case_is_failed() -> None:
    assert suite_state.state(Counts(passed=3, failed=1, unavailable=0), other_set=False) == "failed"
    # a failure beside a case that could not run is still a failure
    assert suite_state.state(Counts(passed=2, failed=1, unavailable=1), other_set=False) == "failed"


def test_a_set_with_an_unavailable_case_and_no_failure_is_missing() -> None:
    assert suite_state.state(Counts(passed=3, failed=0, unavailable=1), other_set=False) == (
        "missing"
    )
    assert suite_state.state(Counts(0, 0, 4), other_set=True) == "missing"


def test_a_key_with_no_set_is_missing() -> None:
    assert suite_state.state(None, other_set=False) == "missing"


def test_a_set_for_other_content_or_an_earlier_revision_is_outdated() -> None:
    """A set that names the key under the suite with another hash or another revision
    says nothing about this content: neither `satisfied` nor `missing`."""
    assert suite_state.state(None, other_set=True) == "outdated"


def test_counts_are_of_the_candidate_outcomes() -> None:
    counts = suite_state.counts_excluding(
        ["a", "b", "c", "d"], ["pass", "fail", "unavailable", "pass"], ()
    )
    assert counts == Counts(passed=2, failed=1, unavailable=1)
    assert suite_state.counts_excluding([], [], ()) == Counts(0, 0, 0)


def test_a_drifted_case_leaves_the_outcome_counts() -> None:
    """A case whose pinned evidence changed is no evidence: its outcome, pass or fail,
    is counted only as drifted."""
    counts = suite_state.counts_excluding(
        ["a", "b", "c", "d"], ["pass", "fail", "unavailable", "pass"], {"b", "x"}
    )
    assert counts == Counts(passed=2, failed=0, unavailable=1, drifted=1)
    assert suite_state.counts_excluding(["a"], ["pass"], set()) == Counts(1, 0, 0)


def test_a_stored_set_is_recounted_only_when_a_case_drifted() -> None:
    """Fails when `results` and the checks count a stored set apart: without drift the
    stored counts decide, which a counts read without case ids answers; with drift the
    outcomes are counted again."""
    stored = {"passed": 2, "failed": 1, "unavailable": 0}
    assert suite_state.deciding_counts(stored, frozenset()) == Counts(2, 1, 0)
    row = {**stored, "case_ids": ["a", "b", "c"], "candidate": ["pass", "fail", "pass"]}
    assert suite_state.deciding_counts(row, {"b"}) == Counts(2, 0, 0, drifted=1)


def test_a_set_with_a_drifted_case_is_never_satisfied() -> None:
    assert suite_state.set_state(Counts(passed=3, failed=0, unavailable=0, drifted=1)) == "missing"
    assert suite_state.set_state(Counts(passed=2, failed=1, unavailable=0, drifted=1)) == "failed"
    assert suite_state.set_state(Counts(passed=3, failed=0, unavailable=0)) == "satisfied"


@pytest.mark.parametrize(
    ("baseline", "candidate", "want"),
    [
        ("fail", "pass", "fixed"),
        ("pass", "fail", "regressed"),
        ("pass", "pass", "same"),
        ("fail", "fail", "same"),
        ("", "pass", "no_baseline"),
        ("", "fail", "no_baseline"),
    ],
)
def test_change_compares_the_two_sides_of_one_run(baseline: str, candidate: str, want: str) -> None:
    assert suite_state.change(baseline, candidate) == want


@pytest.mark.parametrize(
    ("baseline", "candidate"),
    [
        ("pass", "unavailable"),
        ("fail", "unavailable"),
        ("unavailable", "pass"),
        ("unavailable", "fail"),
        ("unavailable", "unavailable"),
        ("", "unavailable"),
    ],
)
def test_unavailable_is_neither_fixed_nor_regressed(baseline: str, candidate: str) -> None:
    """An outage on either side is not a regression, a fix or a failure."""
    assert suite_state.change(baseline, candidate) == "unavailable"
    if candidate == "unavailable":
        counts = suite_state.counts_excluding(["a", "b"], [candidate, "pass"], ())
        assert counts.failed == 0 and suite_state.state(counts, other_set=False) == "missing"


def test_a_config_names_its_model() -> None:
    suite_state.check_config({"model": "m-1", "grader": "exact", "trials": "3 of 3"})
    for config in ({}, {"grader": "exact"}, {"model": ""}, {"model": "   "}):
        with pytest.raises(ValidationError, match="`model`"):
            suite_state.check_config(config)


@pytest.mark.parametrize(
    ("config", "names"),
    [
        ({"model": "m-1", "Grader": "exact"}, "'Grader'"),
        ({"model": "m-1", "a" * 33: "x"}, "`config`"),
        ({"model": "m-1", "has space": "x"}, "'has space'"),
        ({"model": "m-1", "grader": "x" * 129}, "'grader'"),
    ],
)
def test_a_config_key_or_value_out_of_shape_is_refused(config: dict[str, str], names: str) -> None:
    with pytest.raises(ValidationError, match=names):
        suite_state.check_config(config)


def test_outcomes_name_each_case_once() -> None:
    suite_state.check_case_ids(["a", "b"])
    with pytest.raises(ValidationError, match="'a'.*twice"):
        suite_state.check_case_ids(["a", "b", "a"])


def test_outcomes_cover_the_revision_exactly() -> None:
    suite_state.check_complete(5, ["a", "b", "c"], ["c", "a", "b"])
    with pytest.raises(ValidationError) as missing:
        suite_state.check_complete(5, ["a", "b", "c"], ["a"])
    assert "revision 5" in str(missing.value) and "missing ['b', 'c']" in str(missing.value)
    with pytest.raises(ValidationError) as unknown:
        suite_state.check_complete(5, ["a"], ["a", "zz"])
    assert "unknown ['zz']" in str(unknown.value)
    # the message names the first five of each, in id order
    head = [f"c{i:02d}" for i in range(12)]
    with pytest.raises(ValidationError) as many:
        suite_state.check_complete(2, head, ["c00", *[f"x{i}" for i in range(7)]])
    message = str(many.value)
    assert "missing ['c01', 'c02', 'c03', 'c04', 'c05']" in message and "c06" not in message
    assert "unknown ['x0', 'x1', 'x2', 'x3', 'x4']" in message and "x5" not in message
