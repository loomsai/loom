"""The removal-events statement on clickhouse-local over `loom.audit_log`: each address's
move row, else its newest delete row, that counts for its tombstone, a move counted only by
its own row, written where the documents went, which names where they went."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.store import deletions
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _row(ts: str, event_type: str, namespace: str, subject: dict[str, Any], actor: str) -> str:
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject) VALUES "
        f"('{ts}', '{event_type}', 'acme', '{namespace}', '{actor}', '{json.dumps(subject)}')"
    )


_ROWS = [
    ddl("audit_log"),
    _row("2030-01-01 00:00:00", "knowledge.delete", "team", {"source_uri": "d.md"}, "human:ana"),
    # The move's own row, where the documents went: only the one that moved.
    _row(
        "2030-01-01 00:01:00",
        "knowledge.move",
        "col-q3",
        {"from_namespace": "team", "source_uris": ["m.md"]},
        "human:bo",
    ),
    # The transport's row in the source: every document the call asked for.
    _row(
        "2030-01-01 00:01:01",
        "knowledge.move",
        "team",
        {"namespace": "team", "to_namespace": "col-q3", "source_uris": ["m.md", "d.md"]},
        "human:bo",
    ),
    # A move into the namespace.
    _row(
        "2030-01-01 00:02:00",
        "knowledge.move",
        "team",
        {"from_namespace": "other", "source_uris": ["in.md"]},
        "human:bo",
    ),
    # A delete call from a list read before the move, half a minute after it: it found
    # the document gone.
    _row("2030-01-01 00:01:30", "knowledge.delete", "team", {"source_uri": "m.md"}, "human:cy"),
    # A bulk delete's row, written once its call ended, 90 s after its tombstones.
    _row(
        "2030-01-01 00:10:30",
        "knowledge.bulk_delete",
        "team",
        {"source_uris": ["b.md"]},
        "human:ana",
    ),
    # A move, moved back 20 s later (its own row is in the other namespace), then deleted.
    _row(
        "2030-01-01 00:20:00",
        "knowledge.move",
        "col-q3",
        {"from_namespace": "team", "source_uris": ["r.md"]},
        "human:bo",
    ),
    _row("2030-01-01 00:20:41", "knowledge.delete", "team", {"source_uri": "r.md"}, "human:ana"),
    # Moved at 00:37 by a call that kept going, moved back, deleted at 00:39; the first
    # call's row, had it waited for the call's end, lands at 00:41.
    _row("2030-01-01 00:39:00", "knowledge.delete", "team", {"source_uri": "l.md"}, "human:ana"),
    _row(
        "2030-01-01 00:41:00",
        "knowledge.move",
        "col-q3",
        {"from_namespace": "team", "source_uris": ["l.md"]},
        "human:bo",
    ),
    # A move's own row half a minute after one tombstone and 61 s after another.
    _row(
        "2030-01-01 00:50:30",
        "knowledge.move",
        "col-q3",
        {"from_namespace": "team", "source_uris": ["w.md"]},
        "human:bo",
    ),
    # Two moves' own rows for one tombstone, 10 s and 40 s after it.
    _row(
        "2030-01-01 01:00:10",
        "knowledge.move",
        "col-a",
        {"from_namespace": "team", "source_uris": ["t.md"]},
        "human:bo",
    ),
    _row(
        "2030-01-01 01:00:40",
        "knowledge.move",
        "col-b",
        {"from_namespace": "team", "source_uris": ["t.md"]},
        "human:bo",
    ),
    # A move's own row half a second before one tombstone and 1.5 s before another.
    _row(
        "2030-01-01 01:10:00",
        "knowledge.move",
        "col-q3",
        {"from_namespace": "team", "source_uris": ["s.md", "e.md"]},
        "human:bo",
    ),
]
_T = datetime(2030, 1, 1, tzinfo=UTC)
_MOVED = ("knowledge.move", "human:bo", "col-q3")


def _events(deleted_at: dict[str, datetime]) -> dict[str, tuple[str, str, str]]:
    rows = asyncio.run(deletions.removal_events("acme", "team", deleted_at, ch=LocalCH(*_ROWS)))
    return {r["source_uri"]: (r["event_type"], r["actor"], r["moved_to"]) for r in rows}


def test_a_move_counts_only_by_its_own_row_and_names_where_it_went() -> None:
    """Fails when the transport's row in the source counts as a move: it names every
    document the call asked for, so a document a person deleted reads as moved, and
    `knowledge.restore` refuses it."""
    minute = timedelta(minutes=1)
    assert _events({"d.md": _T, "in.md": _T + 2 * minute, "m.md": _T + minute}) == {
        "d.md": ("knowledge.delete", "human:ana", ""),
        "m.md": _MOVED,
    }


def test_a_move_outranks_a_later_delete_call() -> None:
    """Fails when a delete call that found the document already gone, here half a minute
    after the move, counts over the move: `knowledge.restore` then brings the document back
    beside the moved copy."""
    assert _events({"m.md": _T + timedelta(minutes=1)}) == {"m.md": _MOVED}


def test_a_move_row_long_after_a_later_tombstone_is_not_read() -> None:
    """Fails when a move row counts with no bound after the tombstone: a call's row that
    lands after the document was moved back and deleted outranks that delete, so the source
    reads `moved` and each place points at the other. A move's row lands right after its
    own tombstone."""
    assert _events({"l.md": _T + timedelta(minutes=39)}) == {
        "l.md": ("knowledge.delete", "human:ana", "")
    }


def test_a_move_row_counts_until_a_minute_after_its_tombstone() -> None:
    """Fails when the move row's upper bound moves: a row half a minute after its tombstone
    is the move, one 61 s after it is not."""
    assert _events({"w.md": _T + timedelta(minutes=50)}) == {"w.md": _MOVED}
    assert _events({"w.md": _T + timedelta(minutes=49, seconds=29)}) == {}


def test_the_newest_move_row_counts_and_one_within_the_slack_before_its_tombstone() -> None:
    """Fails when, of two move rows that count for one tombstone, the older names where
    the document went, or when the lower bound moves: a move row half a second before its
    tombstone, inside `MOVE_ROW_SLACK`, is the move, one 1.5 s before it is not. Both the
    removal events and the restore's read of the move row answer so."""
    newest = ("knowledge.move", "human:bo", "col-b")
    slack = timedelta(milliseconds=500)
    tombstones = {
        "t.md": _T + timedelta(hours=1),
        "s.md": _T + timedelta(hours=1, minutes=10) + slack,
        "e.md": _T + timedelta(hours=1, minutes=10, seconds=1) + slack,
    }
    assert _events(tombstones) == {"t.md": newest, "s.md": _MOVED}
    read = {
        uri: asyncio.run(deletions.moved_to("acme", "team", uri, at, ch=LocalCH(*_ROWS)))
        for uri, at in tombstones.items()
    }
    assert read == {"t.md": "col-b", "s.md": "col-q3", "e.md": None}


def test_a_bulk_delete_that_ran_long_keeps_its_row() -> None:
    """Fails when a delete row counts only within a minute after the tombstone: a bulk
    delete stamps its tombstones when it starts, and its row lands when the call ends."""
    assert _events({"b.md": _T + timedelta(minutes=9)}) == {
        "b.md": ("knowledge.bulk_delete", "human:ana", "")
    }


def test_a_row_from_before_the_tombstone_is_not_read() -> None:
    """Fails when a move undone before a later delete names that delete: a move's row
    counts only from a second before its tombstone, a delete's from a minute before it."""
    assert _events({"r.md": _T + timedelta(minutes=20, seconds=40)}) == {
        "r.md": ("knowledge.delete", "human:ana", "")
    }
    # An earlier deletion a restore undid.
    assert _events({"d.md": _T + timedelta(seconds=90)}) == {}


def test_the_restores_move_read_answers_as_the_removal_events() -> None:
    """Fails when `moved_to`, the restore's read of one address's move row, answers other
    than `removal_events`: a move that counts, the place it went; a delete, a transport's
    row, a move before the tombstone or one long after it, None."""
    minute = timedelta(minutes=1)
    cases = {
        "m.md": _T + minute,
        "d.md": _T,
        "r.md": _T + timedelta(minutes=20, seconds=40),
        "l.md": _T + 39 * minute,
        "w.md": _T + 50 * minute,
    }
    late = {"w.md": _T + timedelta(minutes=49, seconds=29)}
    for uri, at in [*cases.items(), *late.items()]:
        event = _events({uri: at}).get(uri)
        expected = event[2] if event and event[0] == "knowledge.move" else None
        got = asyncio.run(deletions.moved_to("acme", "team", uri, at, ch=LocalCH(*_ROWS)))
        assert (uri, got) == (uri, expected)
    assert (
        asyncio.run(deletions.moved_to("acme", "team", "m.md", _T + minute, ch=LocalCH(*_ROWS)))
        == "col-q3"
    )
