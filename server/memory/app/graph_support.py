"""Whether a namespace's graph facts are all linked to the rows that hold them, by
links that name their row's sort key.

The relink worker (`memory.app.graph_relink`) links the facts of values written before
rows were linked, and gives the links written without their row's key that key. Until
a sweep that keys links has gone past a namespace, a read of that namespace cannot
decide what a row holds from row links alone."""

from __future__ import annotations

import time

from server.memory.domain.graph_relink import WORKER, Cursor, furthest
from server.workers import status_store

# Seconds one read of the worker's cursor is trusted for.
_REFRESH_SECONDS = 30.0  # not a setting: bounds how late a namespace's switch is seen

# The furthest place a read of the worker's cursor has shown, and when it was read. Kept
# per process: it only delays a namespace's switch, and never moves back.
_seen = Cursor()
_read_at = float("-inf")


async def applies(org: str, namespace: str) -> bool:
    """Whether a relink sweep that keys links has gone past the namespace. Read from
    the worker's newest `loom.worker_status` rows, of which the furthest place counts
    (`furthest`); once true for a namespace it stays true in this process. A read that
    fails raises, and the next call reads again: a row that could not be read never
    answers as before the sweep."""
    global _seen, _read_at
    if not _seen.passed(org, namespace) and time.monotonic() - _read_at >= _REFRESH_SECONDS:
        cursor = Cursor.parse(furthest(await status_store.read_resume_cursors(WORKER)))
        _read_at = time.monotonic()
        if cursor.place() > _seen.place():
            _seen = cursor
    return _seen.passed(org, namespace)


def forget() -> None:
    """Drop what this process has seen (tests)."""
    global _seen, _read_at
    _seen, _read_at = Cursor(), float("-inf")
