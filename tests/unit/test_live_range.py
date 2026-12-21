"""A call reads at most its operation's widest time range: a range whose start is left out,
or one wider than the lower of the pair's `max_range_s` and the live source's, is refused
as `required_filter_missing` naming both ends, and a left-out end reads up to now. The
refusal's sentence gives the limit exactly and the span asked rounded."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.live.domain import outcomes, spec
from server.live.domain.model import Limits, Operation, Param
from server.live.domain.spec import Bound, ParamRefusal, RangeRefusal

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
LIMITS = Limits()
DAY = 86_400


def _op(*, max_range_s: float | None = DAY, required: bool = False) -> Operation:
    return Operation(
        "errors_by_service",
        "query",
        "Errors by service",
        "Errors per service in a window.",
        params=(
            Param("start", "datetime", required=required, pair="end", max_range_s=max_range_s),
            Param("end", "datetime", required=required, pair="start"),
            Param("service", "string", narrows=True),
        ),
    )


def _values(**at: timedelta | None) -> dict[str, Any]:
    """The bound values of a window `at` before `NOW` for each end given."""
    return {name: None if back is None else NOW - back for name, back in at.items()}


def test_a_week_asked_of_a_day_names_both_ends() -> None:
    refused = spec.range_refusal(
        _op(), _values(start=timedelta(days=7), end=timedelta(0)), LIMITS, NOW
    )
    assert refused == RangeRefusal("start", "end", DAY, 7 * DAY)
    assert refused.reason == "required_filter_missing"


def test_a_missing_start_is_refused_with_no_span() -> None:
    refused = spec.range_refusal(_op(), _values(start=None, end=timedelta(0)), LIMITS, NOW)
    assert refused == RangeRefusal("start", "end", DAY, None)


def test_a_missing_end_reads_up_to_now() -> None:
    within = _values(start=timedelta(hours=23), end=None)
    assert spec.range_refusal(_op(), within, LIMITS, NOW) is None
    wider = _values(start=timedelta(hours=25), end=None)
    assert spec.range_refusal(_op(), wider, LIMITS, NOW) == RangeRefusal(
        "start", "end", DAY, 25 * 3_600
    )


def test_the_lower_of_the_operation_and_the_source_bounds_the_range() -> None:
    window = _values(start=timedelta(hours=12), end=timedelta(0))
    tighter = replace(LIMITS, max_range_s=6 * 3_600)
    assert spec.range_refusal(_op(), window, tighter, NOW) == RangeRefusal(
        "start", "end", 6 * 3_600, 12 * 3_600
    )
    # A pair that declares no bound of its own is bounded by the source's.
    week = _values(start=timedelta(days=7), end=timedelta(0))
    assert spec.range_refusal(_op(max_range_s=None), week, LIMITS, NOW) is None
    assert spec.range_refusal(_op(max_range_s=None), week, replace(LIMITS, max_range_s=DAY), NOW)


def test_an_operation_without_a_pair_has_no_range() -> None:
    op = Operation(
        "recent", "query", "Recent", "Recent rows.", params=(Param("since", "datetime"),)
    )
    assert spec.range_refusal(op, {"since": None}, LIMITS, NOW) is None


@pytest.mark.parametrize(
    ("params", "refused"),
    [
        ({"start": "now-7d", "end": "now"}, RangeRefusal("start", "end", DAY, 7 * DAY)),
        ({"end": "now"}, RangeRefusal("start", "end", DAY, None)),
        ({"start": "now-2d"}, RangeRefusal("start", "end", DAY, 2 * DAY)),
        ({}, RangeRefusal("start", "end", DAY, None)),
    ],
)
def test_bind_refuses_a_range_the_call_may_not_read(
    params: dict[str, Any], refused: RangeRefusal
) -> None:
    assert spec.bind(_op(), params, NOW, limits=LIMITS) == refused


def test_bind_checks_values_before_the_range() -> None:
    # A required start left out is a missing parameter, an end before its start a bad value.
    missing = spec.bind(_op(required=True), {"end": "now"}, NOW, limits=LIMITS)
    assert isinstance(missing, ParamRefusal) and missing.param == "start"
    reversed_ = spec.bind(_op(), {"start": "now", "end": "now-1h"}, NOW, limits=LIMITS)
    assert isinstance(reversed_, ParamRefusal) and reversed_.param == "end"
    assert isinstance(spec.bind(_op(), {"start": "now-1h"}, NOW, limits=LIMITS), Bound)


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (7 * DAY, "7 d"),
        (DAY, "24 h"),
        (5_400, "90 min"),
        (3_600, "60 min"),
        (2 * DAY + 3_600, "49 h"),
        (90, "90 s"),
        (DAY + 0.25, "86401 s"),
    ],
)
def test_a_limit_reads_exactly_in_the_largest_whole_unit(seconds: float, shown: str) -> None:
    assert outcomes.human_span(seconds) == shown


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (7 * DAY, "7 d"),
        (25 * 3_600, "25 h"),
        (20 * DAY + 14 * 3_600 + 35.5, "about 21 d"),
        (DAY + 0.25, "about 24 h"),
        (61.25, "about 61 s"),
    ],
)
def test_a_span_asked_reads_rounded_in_the_largest_unit(seconds: float, shown: str) -> None:
    assert outcomes.rough_span(seconds) == shown


def test_the_range_sentences_name_both_ends_and_the_limit() -> None:
    assert outcomes.range_text("start", "end", DAY, None) == (
        "start is required: this operation reads at most 24 h at a time. Send start and end."
    )
    assert outcomes.range_text("start", "end", DAY, 7 * DAY) == (
        "The range from start to end spans 7 d, wider than this operation's limit of 24 h. "
        "Narrow it and call again."
    )
    # An absolute start with no end spans to now, to the microsecond.
    assert "spans about 21 d, wider than this operation's limit of 24 h." in (
        outcomes.range_text("start", "end", DAY, 1_780_235.123456)
    )


def test_the_estimate_sentences_name_the_narrowing_parameters() -> None:
    assert outcomes.estimate_text(1_234_567, 1_000, ["service"]) == (
        "This call would read about 1,234,567 rows, over this operation's ceiling of 1,000. "
        "Narrow service and call again."
    )
    assert outcomes.estimate_text(None, 1_000, ["start", "end"]) == (
        "This call would read more rows than this operation's ceiling of 1,000. "
        "Narrow start and end and call again."
    )
    assert outcomes.estimate_text(5_000, 1_000, []).endswith(
        "Narrow the call's filters and call again."
    )
