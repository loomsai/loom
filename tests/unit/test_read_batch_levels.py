"""The read batch's losses and levels as metrics: a dropped or failed row counts on its
table's `loom.read_batch.dropped_rows`, which starts at zero for every registered table,
and each table's queue depth and the wait of its oldest row are gauges.

A defect these fail on: a loss that leaves the counter still, a series that appears only
at the first loss (so `increase()` misses it), or an age that survives the send.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from typing import Any

import pytest

from server.memory.app import read_batch, read_receipts
from server.observability import metrics, metrics_gauges


@pytest.fixture
def drops(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, int]]]:
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        metrics, "record_read_batch_drop", lambda table, rows: counted.append((table, rows))
    )
    read_batch._reset_for_tests()
    yield counted
    read_batch._reset_for_tests()


def _levels(table: str) -> tuple[int, float | None]:
    [(depth, age)] = [(d, a) for name, d, a in read_batch.queue_levels() if name == table]
    return depth, age


def test_both_receipt_stores_are_batched() -> None:
    names = [name for name, _, _ in read_batch.queue_levels()]
    assert {"loom.read_receipts", "loom.read_receipts_private"} <= set(names)


def test_the_age_reads_the_start_once_while_the_send_clears_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The export thread reads the levels while the loop's send clears a table's start:
    a second read of it would find None and fail every gauge of the scrape."""

    class Clearing:
        name, queued, reads = "loom.read_receipts", [{"n": 1}], 0

        @property
        def queued_since(self) -> float | None:
            self.reads += 1
            return time.monotonic() - 5 if self.reads == 1 else None

    monkeypatch.setattr(read_batch, "_tables", [Clearing()])
    [(name, depth, age)] = read_batch.queue_levels()
    assert (name, depth) == ("loom.read_receipts", 1)
    assert age == pytest.approx(5, abs=1)


async def test_a_drop_past_the_bound_counts_its_rows(
    drops: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read_batch, "_MAX_QUEUED_ROWS", 2)
    table = read_receipts.PRIVATE
    table.queued.extend([{"n": 1}, {"n": 2}])
    table.enqueue([{"n": 3}, {"n": 4}, {"n": 5}])
    assert drops == [("loom.read_receipts_private", 3)]
    assert table.dropped == 3


def test_a_failed_insert_counts_its_rows_and_the_queue_age_ends_at_the_send(
    drops: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(rows: Any) -> None:
        raise RuntimeError("store down")

    table = read_receipts.PRIVATE
    monkeypatch.setattr(table, "insert", down)
    assert _levels(table.name) == (0, None)
    table.queued.extend([{"n": 1}, {"n": 2}])
    table.queued_since = 0.0
    depth, age = _levels(table.name)
    assert depth == 2 and age is not None and age > 0
    asyncio.run(table.send())
    assert drops == [("loom.read_receipts_private", 2)]
    assert _levels(table.name) == (0, None)


async def test_the_first_row_starts_the_age_and_later_rows_keep_it(
    drops: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    async def insert(rows: Any) -> None:
        sent.append(len(rows))

    monkeypatch.setattr(read_receipts.RECEIPTS, "insert", insert)
    monkeypatch.setattr(read_batch, "_SEND_INTERVAL_S", 60)  # nothing sends meanwhile
    table = read_receipts.RECEIPTS
    table.enqueue([{"n": 1}])
    first = table.queued_since
    assert first is not None
    table.enqueue([{"n": 2}])
    assert table.queued_since == first
    assert _levels(table.name)[0] == 2
    await table.send()
    assert sent == [2] and table.queued_since is None and drops == []


def test_the_instruments_start_every_table_at_zero_and_report_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    memory = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[memory])
    monkeypatch.setattr(metrics, "_read_batch_dropped", None)
    read_batch._reset_for_tests()
    try:
        meter = provider.get_meter("test")
        metrics._init_read_batch_instruments(meter)
        metrics_gauges._register_read_batch_gauges(meter)
        read_receipts.PRIVATE.queued.append({"n": 1})
        read_receipts.PRIVATE.queued_since = 0.0
        metrics.record_read_batch_drop("loom.read_receipts_private", 4)
        points: dict[tuple[str, str], float] = {}
        data = memory.get_metrics_data()
        for rm in data.resource_metrics if data else ():
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    for p in m.data.data_points:
                        points[(m.name, str(p.attributes.get("table")))] = p.value
        assert points[("loom.read_batch.dropped_rows", "loom.read_receipts")] == 0
        assert points[("loom.read_batch.dropped_rows", "loom.read_receipts_private")] == 4
        assert points[("loom.read_batch.queue_depth", "loom.read_receipts_private")] == 1
        assert points[("loom.read_batch.queue_age_s", "loom.read_receipts_private")] > 0
        # A table with nothing queued reports no age.
        assert ("loom.read_batch.queue_age_s", "loom.read_receipts") not in points
    finally:
        read_batch._reset_for_tests()
        provider.shutdown()


def test_a_failing_level_reader_reports_nothing_and_raises_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> list[tuple[str, int, float | None]]:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(metrics_gauges, "_queue_readers", [broken, read_batch.queue_levels])
    assert {name for name, _, _ in metrics_gauges._queue_levels()} >= {"loom.read_receipts"}
