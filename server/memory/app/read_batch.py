"""The rows a read leaves after its answer, sent in one batch per process.

A receipted answer's `loom.read_receipts` or `loom.read_receipts_private` rows
(`read_receipts`) and a read's `loom.memory_exposures` row (`exposure_ledger`) queue here.
One sender per process waits half a second, then sends what each table queued in one
insert, one table after the other. The rows therefore hold one ClickHouse connection and
take at most two inserts a table a second whatever the read rate; the batches grow with
the rate instead.

A slow or failing store loses rows, never a read. Past a bound a table's new rows are
dropped, and an insert that fails is not sent again, so a store that is down gets no
backlog. Each loss is counted on its table (`loom.read_batch.dropped_rows{table}`) and
logged at most once a minute for each table and kind, with its total since the process
started. Each table's queue depth and the wait of its oldest row are gauges
(`loom.read_batch.queue_depth`, `loom.read_batch.queue_age_s`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from server.memory.app import after_write
from server.observability import metrics, metrics_gauges

log = logging.getLogger(__name__)

# Past the bound a table's new rows are dropped and counted: a slow store must not grow
# the process, and a lost row reads as "not recorded".
_MAX_QUEUED_ROWS = 10_000  # not a setting: a bound on memory held, not a capacity to tune
# The sender waits this long before each round. An insert costs the process about two
# milliseconds of CPU whatever it carries, so the reads of the interval share one.
_SEND_INTERVAL_S = 0.5  # not a setting: the insert rate the design pages state follows from it
# A table's loss of one kind is logged at most this often, so an incident shows whenever
# it starts and a long one does not fill the log.
_LOG_EVERY_S = 60.0  # not a setting: how often a log line repeats, not what is recorded

# The sender outlives the request that started it; the tag names its inserts.
SEND_QUERY_TAG = "memory.read_batch"

Insert = Callable[[list[dict[str, Any]]], Awaitable[None]]

_tables: list[Table] = []
_sender: asyncio.Task[Any] | None = None


class Table:
    """A table whose rows the sender batches, sent with `insert`, and what the process
    lost of them since it started. `register` makes one the sender sends."""

    def __init__(self, name: str, insert: Insert) -> None:
        self.name = name
        self.insert = insert
        self.queued: list[dict[str, Any]] = []
        # When the queue last went from empty to holding rows (monotonic); None when empty.
        self.queued_since: float | None = None
        self.dropped = 0  # rows, past the queue bound
        self.failed = 0  # inserts
        self.logged_at: dict[str, float] = {}  # when each kind of loss was last logged

    def enqueue(self, rows: list[dict[str, Any]]) -> None:
        """Queue `rows` for the sender, starting it when it is not running. Never waits.
        Outside a running loop nothing could send them, and they are not queued."""
        global _sender
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if len(self.queued) + len(rows) > _MAX_QUEUED_ROWS:
            self.dropped += len(rows)
            metrics.record_read_batch_drop(self.name, len(rows))
            if self.log_due("queue"):
                log.warning(
                    "%s rows dropped past the queue bound "
                    "(rows dropped since the process started: %d)",
                    self.name,
                    self.dropped,
                )
            return
        if not self.queued and rows:
            self.queued_since = time.monotonic()
        self.queued.extend(rows)
        # A sender left on a closed loop is never done and never sends.
        if _sender is None or _sender.done() or _sender.get_loop().is_closed():
            _sender = after_write.schedule(_send_queued(), name=SEND_QUERY_TAG, detached=True)

    def log_due(self, kind: str) -> bool:
        """Whether a loss of `kind` is logged now: at most one line a minute for each
        kind. A caller that loses rows before they reach the table logs through it too,
        under a kind of its own."""
        now = time.monotonic()
        if now - self.logged_at.get(kind, float("-inf")) < _LOG_EVERY_S:
            return False
        self.logged_at[kind] = now
        return True

    async def send(self) -> None:
        """Send what has queued in one insert. Never raises: a lost row must not fail a
        read, and a failed batch is not queued again."""
        rows = self.queued.copy()
        self.queued.clear()
        self.queued_since = None
        try:
            await self.insert(rows)
        except Exception as e:  # noqa: BLE001 — a lost row must not fail a read
            self.failed += 1
            metrics.record_read_batch_drop(self.name, len(rows))
            if self.log_due("insert"):
                log.warning(
                    "%s insert failed (non-fatal; inserts failed since the process "
                    "started: %d, rows lost now: %d): %s",
                    self.name,
                    self.failed,
                    len(rows),
                    e,
                )


def register(name: str, insert: Insert) -> Table:
    """The table `name`, whose queued rows the sender sends with `insert` from now on."""
    table = Table(name, insert)
    _tables.append(table)
    metrics.start_read_batch_series(name)
    return table


def queue_levels() -> list[tuple[str, int, float | None]]:
    """(table, rows queued, seconds its oldest queued row has waited or None) of each
    table: what the gauges report at each export."""
    now = time.monotonic()
    levels: list[tuple[str, int, float | None]] = []
    for t in _tables:
        # Read once: the export thread runs this while the loop's send clears it.
        since = t.queued_since
        levels.append((t.name, len(t.queued), None if since is None else now - since))
    return levels


metrics_gauges.add_queue_reader(queue_levels)


async def _send_queued() -> None:
    """Send what has queued, a round an interval, until nothing is left. The rows that
    queue meanwhile go in the next round."""
    from server.core.ch import set_query_tag

    set_query_tag(SEND_QUERY_TAG)
    while any(table.queued for table in _tables):
        await asyncio.sleep(_SEND_INTERVAL_S)
        for table in _tables:
            if table.queued:
                await table.send()


def _reset_for_tests() -> None:
    """Drop every table's queued rows, counters and log times, and forget the sender."""
    global _sender
    for table in _tables:
        table.queued.clear()
        table.queued_since = None
        table.logged_at.clear()
        table.dropped = table.failed = 0
    _sender = None
