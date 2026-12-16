"""Parquet files written with pyarrow for the tests: one table a file."""

from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal
from typing import Any


def parquet(table: Any = None) -> bytes:
    """A Parquet file of `table`, a pyarrow table. With none given: two rows of an
    integer, a decimal, a timestamp, a date, a time, a list, a struct and a
    boolean, with a null timestamp and a null struct."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    if table is None:
        utc = dt.UTC
        table = pa.table(
            {
                "id": pa.array([1, 2], pa.int64()),
                "amount": pa.array([Decimal("12.345"), Decimal("-1.5")], pa.decimal128(18, 3)),
                "at": pa.array(
                    [dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=utc), None],
                    pa.timestamp("us", tz="UTC"),
                ),
                "day": pa.array([dt.date(2026, 1, 2), dt.date(2025, 12, 31)]),
                "opens": pa.array([dt.time(9, 30), dt.time(17, 0)], pa.time64("us")),
                "tags": pa.array([["a", "b"], []], pa.list_(pa.string())),
                "owner": pa.array(
                    [{"team": "ops", "size": 3}, None],
                    pa.struct([("team", pa.string()), ("size", pa.int64())]),
                ),
                "active": pa.array([True, False]),
            }
        )
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()
