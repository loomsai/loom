"""A receipt carries the record time of a read that carried a time field.

The receipts wrapper takes the time from the answer's coverage block, which only an
answer for another time has, and writes it on every row of the answer; a read of
today's state writes 0. The value rides on the rows the background sender already
sends: a read never waits for the insert, and rows past the queue bound are dropped
and counted.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances
from server.core.past_time import (
    Instants,
    build_coverage,
    kind_coverage,
    record_bound_ns,
)
from server.core.read_envelope import Coverage
from server.memory.app import after_write, read_batch
from server.memory.app import read_receipts as rr
from server.memory.store import read_receipts as store
from server.settings import settings

SHA = "a" * 64
ASKED = datetime(2031, 3, 4, 5, 6, 7, 891011, tzinfo=UTC)
_INPUT = SimpleNamespace(org="o", namespace="n", agent="codex")


def _block(at: datetime = ASKED, *, defaulted: bool = False) -> Coverage:
    """The coverage block of an answer read at the record time `at`."""
    return build_coverage(
        Instants("record", record_bound_ns(at), record_defaulted=defaulted),
        namespace="n",
        kinds=[kind_coverage("memory")],
        gaps=[],
        todays=["access"],
        retention_days=None,
    )


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        # a read by known_as_of, by version or by revision: the block's record time
        (SimpleNamespace(coverage=_block()), record_bound_ns(ASKED)),
        # a read by as_of alone: its record time is the read's own instant
        (SimpleNamespace(coverage=_block(defaulted=True)), record_bound_ns(ASKED)),
        # knowledge.get: `coverage` is the extraction's report, the block is `history_coverage`
        (
            SimpleNamespace(coverage={"pages": 3}, history_coverage=_block()),
            record_bound_ns(ASKED),
        ),
        (SimpleNamespace(coverage={"pages": 3}, history_coverage=None), 0),
        # a read with no time field carries no block, or a block of the present
        (SimpleNamespace(coverage=None), 0),
        (SimpleNamespace(coverage=Coverage(complete=True, summary="")), 0),
        (SimpleNamespace(results=[]), 0),
        (None, 0),
    ],
)
def test_as_of_ns_from_the_answers_coverage(out: Any, expected: int) -> None:
    """Fails when a read with a time field is stored as a read of today's state, when
    the extraction report of a document is read as the block, or when a read with no
    time field, or with a block of the present, writes a non-zero value or raises."""
    assert rr.as_of_ns(out) == expected


@pytest.fixture
def sender(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Receipts on, every live replica able to erase them, and a store whose insert
    waits until `release` is set: `batches` holds the rows of each finished insert."""
    state = SimpleNamespace(batches=[], release=None)

    async def _insert(rows: list[dict[str, Any]], **_kw: Any) -> None:
        await state.release.wait()
        state.batches.append(rows)

    monkeypatch.setattr(rr.RECEIPTS, "insert", _insert)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    monkeypatch.setattr(read_batch, "_SEND_INTERVAL_S", 0)  # the sender sends at its next turn
    rr._reset_for_tests()
    read_batch._reset_for_tests()
    yield state
    rr._reset_for_tests()
    read_batch._reset_for_tests()


def test_every_row_of_a_marked_answer_carries_its_record_time(sender: Any) -> None:
    """Fails when the wrapper writes the time on one row only, or on a read with no
    time field."""

    def op(out: Any) -> Any:
        async def handler(_input: Any) -> Any:
            rr.note_memory("n", "k1", version=3, sha256=SHA)
            rr.note_memory("n", "k2", version=4, sha256=SHA)
            return out

        return rr.records_receipts()(handler)

    async def go() -> None:
        sender.release = asyncio.Event()
        sender.release.set()
        await op(SimpleNamespace(coverage=_block()))(_INPUT)
        await op(SimpleNamespace(coverage=None))(_INPUT)
        await after_write.drain()

    asyncio.run(go())
    rows = [row for batch in sender.batches for row in batch]
    assert [(r["item_key"], r["as_of_ns"]) for r in rows] == [
        ("k1", record_bound_ns(ASKED)),
        ("k2", record_bound_ns(ASKED)),
        ("k1", 0),
        ("k2", 0),
    ]


# 2,000 answers a second for five seconds, three rows an answer.
_SECONDS, _ANSWERS_A_SECOND, _ROWS_AN_ANSWER = 5, 2000, 3


def test_burst_never_waits_on_the_sender(sender: Any) -> None:
    """A burst of answers against a store that does not answer. Fails when a call
    awaits the insert (the burst would never return), when a queued row of a marked
    answer lacks its record time, or when rows past the queue bound are not dropped and
    counted."""
    bag = rr._Bag()

    async def go() -> tuple[int, list[dict[str, Any]]]:
        sender.release = asyncio.Event()
        token = rr._notes.set(bag)
        try:
            for n in range(_ROWS_AN_ANSWER):
                rr.note_memory("n", f"k{n}", version=n + 1, sha256=SHA)
        finally:
            rr._notes.reset(token)
        for second in range(_SECONDS):
            at = ASKED + timedelta(seconds=second)
            for n in range(_ANSWERS_A_SECOND):
                # Every other answer is one for another time.
                out = SimpleNamespace(coverage=_block(at) if n % 2 else None)
                rr._record("memory.bulk_get", _INPUT, out, None, bag)
            # The sender takes what has queued and waits in the store.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        queued = [dict(row) for row in rr.RECEIPTS.queued]
        in_flight = _ANSWERS_A_SECOND * _ROWS_AN_ANSWER
        # No insert has finished, and the burst is over: no call waited for one.
        assert sender.batches == []
        sender.release.set()
        await after_write.drain()
        return in_flight, queued

    in_flight, queued = asyncio.run(go())
    total = _SECONDS * _ANSWERS_A_SECOND * _ROWS_AN_ANSWER
    assert 0 < len(queued) <= read_batch._MAX_QUEUED_ROWS
    # What the bound refused is counted, a whole answer at a time.
    assert rr.RECEIPTS.dropped == total - in_flight - len(queued) > 0
    assert rr.RECEIPTS.dropped % _ROWS_AN_ANSWER == 0
    marked = [row for row in queued if row["as_of_ns"]]
    assert marked and len(marked) < len(queued)
    stamps = {record_bound_ns(ASKED + timedelta(seconds=s)) for s in range(_SECONDS)}
    assert {row["as_of_ns"] for row in marked} <= stamps
    # The sender sent what it took and what queued behind it, and nothing twice.
    assert sum(len(batch) for batch in sender.batches) == in_flight + len(queued)
