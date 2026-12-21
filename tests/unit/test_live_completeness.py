"""An answer whose window ends inside its operation's ingestion lag is provisional: rows up
to the read's time less the lag have all arrived, and later ones may still come."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from server.live.domain import spec
from server.live.domain.model import Operation, Param

AS_OF = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
LAG = timedelta(seconds=300)


def _op(*, lag: float = 300.0, paired: bool = True) -> Operation:
    params = (
        (
            Param("start", "datetime", pair="end", max_range_s=86_400),
            Param("end", "datetime", pair="start"),
        )
        if paired
        else (Param("since", "datetime"),)
    )
    return Operation("o", "query", "T", "D", params=params, ingestion_lag_s=lag)


def test_a_window_ending_now_is_provisional() -> None:
    values = {"start": AS_OF - timedelta(hours=1), "end": AS_OF}
    assert spec.completeness(_op(), values, AS_OF) == (AS_OF - LAG, True)


def test_a_window_ending_before_the_lag_is_complete() -> None:
    values = {"start": AS_OF - timedelta(hours=2), "end": AS_OF - timedelta(hours=1)}
    assert spec.completeness(_op(), values, AS_OF) == (AS_OF - LAG, False)


def test_a_window_with_no_end_reads_up_to_the_read() -> None:
    values = {"start": AS_OF - timedelta(hours=1), "end": None}
    assert spec.completeness(_op(), values, AS_OF) == (AS_OF - LAG, True)


def test_an_operation_with_no_lag_is_never_provisional() -> None:
    values = {"start": AS_OF - timedelta(hours=1), "end": AS_OF}
    assert spec.completeness(_op(lag=0), values, AS_OF) == (None, False)


def test_an_operation_with_no_window_reads_up_to_the_read() -> None:
    values = {"since": AS_OF - timedelta(days=1)}
    assert spec.completeness(_op(paired=False), values, AS_OF) == (AS_OF - LAG, True)
