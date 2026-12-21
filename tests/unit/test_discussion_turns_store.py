"""`loom.discussion_turns`: a map's row holds every column, reads back as the map it was,
and is read by key."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.store import discussion_turns
from server.knowledge.store.discussion_turns import TurnRow, turn_map_of, turn_row
from server.knowledge.store.documents import DocumentRow
from tests.unit.ch_fake import RecordingCH

START = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)


def _doc(**fields: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "meetings",
        "agent": "zoom-sync",
        "user_id": "-",
        "session_id": "-",
        "source_uri": "zoom://meeting/1",
        "doc_id": "d1",
        "content": "x",
        "version": 1,
        "revision": 4,
        "ingested_at": START,
    }
    return DocumentRow(**(base | fields))


def _map() -> TurnMap:
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=START,
        time_precision="turn",
        recording_start=START,
        recording_link="https://zoom.us/rec/share/abc",
        topic="Weekly",
        participants=(Participant("Ana Ruiz", "ana@acme.com", "z1"), Participant("Ben", "", "")),
        turns=(
            Turn(1, "Ana Ruiz", 0, 1000, 4000, START, 0, 20, "", 0.9, 1),
            Turn(2, "Ben", -1, 5000, 14500, None, 22, 60, "", None, 2),
            Turn(3, "", -1, None, None, None, 62, 70, "", None, 0),
        ),
        low_confidence=((30, 34, 0.42, 6000), (40, 44, 0.31, -1)),
        confidence_available=True,
        recording_files=2,
    )


def test_a_row_holds_every_column() -> None:
    row = turn_row(_doc(), _map(), version=7)
    assert set(row) == set(TurnRow.__annotations__)
    assert (row["org"], row["namespace"], row["agent"], row["source_uri"], row["revision"]) == (
        "acme",
        "meetings",
        "zoom-sync",
        "zoom://meeting/1",
        4,
    )
    assert (row["doc_id"], row["version"], row["recording_files"]) == ("d1", 7, 2)
    assert row["turn_start_ms"] == [1000, 5000, -1]
    assert row["turn_end_ms"] == [4000, 14500, -1]
    assert row["turn_file"] == [1, 2, 0]
    assert row["turn_said_at"] == [START, None, None]
    assert row["turn_confidence"][0] == 0.9 and math.isnan(row["turn_confidence"][1])
    assert row["low_confidence"] == [(30, 34, 0.42, 6000), (40, 44, 0.31, -1)]
    assert row["participant_emails"] == ["ana@acme.com"]
    assert row["speaker_keys"] == ["email:ana@acme.com", "name:ana ruiz", "name:ben"]
    lengths = {len(row[c]) for c in row if c.startswith("turn_")}  # type: ignore[arg-type]
    assert lengths == {3}


def test_a_row_reads_back_as_its_map() -> None:
    tm = _map()
    assert turn_map_of(turn_row(_doc(), tm, version=1), with_turns=True) == tm
    header = turn_map_of(turn_row(_doc(), tm, version=1), with_turns=False)
    assert header.turns == () and header.low_confidence == ()
    assert header.participants == tm.participants and header.recording_files == 2


def _chat() -> TurnMap:
    """A chat whose second message a bot posted."""
    return replace(
        _map(),
        kind="chat",
        item_type="slack_thread",
        participants=(
            Participant("Ana Ruiz", "ana@acme.com", "U0123ABCD", store_kind="slack"),
            Participant("Monitor", "", "B0123ALRT", non_human=True),
        ),
        turns=(
            Turn(1, "Ana Ruiz", 0, None, None, START, 0, 20, "", None, author_kind="person"),
            Turn(2, "Monitor", 1, None, None, START, 22, 60, "", None, author_kind="bot"),
        ),
    )


def test_a_chat_row_keeps_each_turns_author_and_a_bots_flag() -> None:
    row = turn_row(_doc(), _chat(), version=1)
    assert row["turn_author_kind"] == ["person", "bot"]
    # The member's upstream id: its source kind with the store id, and keyed by it.
    assert json.loads(row["participants"])[0]["store_kind"] == "slack"
    assert "uid:slack:U0123ABCD" in row["speaker_keys"]
    assert json.loads(row["participants"])[1] == {
        "name": "Monitor",
        "email": "",
        "store_id": "B0123ALRT",
        "non_human": True,
    }
    assert turn_map_of(row, with_turns=True) == _chat()
    assert turn_map_of(row, with_turns=False).participants == _chat().participants


def test_an_edit_credited_to_another_author_round_trips_and_is_written_only_when_set() -> None:
    edited = replace(_chat().participants[0], edits_unattributed=True)
    tm = replace(_chat(), participants=(edited, _chat().participants[1]))
    row = turn_row(_doc(), tm, version=1)
    people = json.loads(row["participants"])
    assert people[0]["edits_unattributed"] is True
    assert "edits_unattributed" not in people[1]
    assert turn_map_of(row, with_turns=True) == tm


def test_participants_without_a_bot_are_written_as_before() -> None:
    row = turn_row(_doc(), _map(), version=1)
    assert row["participants"] == (
        '[{"name": "Ana Ruiz", "email": "ana@acme.com", "store_id": "z1"}, '
        '{"name": "Ben", "email": "", "store_id": ""}]'
    )
    assert row["turn_author_kind"] == ["", "", ""]


@pytest.mark.parametrize("stored", [None, [], ["person"], ["person", "robot"]])
def test_a_row_whose_kinds_do_not_match_its_turns_reads_unknown(stored: list[str] | None) -> None:
    row: dict[str, Any] = dict(turn_row(_doc(), _chat(), version=1))
    if stored is None:
        del row["turn_author_kind"]  # a row read before the column existed
    else:
        row["turn_author_kind"] = stored
    kinds = [t.author_kind for t in turn_map_of(row, with_turns=True).turns]
    assert kinds == (["person", ""] if stored == ["person", "robot"] else ["", ""])


@pytest.mark.asyncio
async def test_maps_are_read_by_key_with_final_and_no_limit() -> None:
    row = turn_row(_doc(), _map(), version=1)
    ch = RecordingCH().on("FROM loom.discussion_turns", [dict(row)])
    found = await discussion_turns.turn_maps_many(
        "acme",
        [("meetings", "zoom://meeting/1", 4)],
        ch=ch,  # type: ignore[arg-type]
    )
    assert found[("meetings", "zoom://meeting/1", 4)].turns == _map().turns
    (read,) = ch.statements("FROM loom.discussion_turns")
    assert "FINAL" in read.sql and "LIMIT" not in read.sql
    assert read.params["keys"] == [("meetings", "zoom://meeting/1", 4)]
    assert "Array(Tuple(String, String, UInt64))" in read.sql


@pytest.mark.asyncio
async def test_a_header_read_takes_no_turn_column() -> None:
    ch = RecordingCH().on("FROM loom.discussion_turns", [])
    await discussion_turns.turn_maps_many(
        "acme",
        [("meetings", "u", 1)],
        with_turns=False,
        ch=ch,  # type: ignore[arg-type]
    )
    (read,) = ch.statements("FROM loom.discussion_turns")
    assert "turn_" not in read.sql.split("FROM")[0]


@pytest.mark.asyncio
async def test_no_key_no_read() -> None:
    ch = RecordingCH()
    assert await discussion_turns.turn_maps_many("acme", [], ch=ch) == {}  # type: ignore[arg-type]
    assert ch.calls == []


@pytest.mark.asyncio
async def test_has_turn_map_reads_any_version_by_its_key() -> None:
    ch = RecordingCH().on("FROM loom.discussion_turns", [{"found": 1}])
    assert await discussion_turns.has_turn_map("acme", "meetings", "u", 3, ch=ch)  # type: ignore[arg-type]
    (read,) = ch.statements("FROM loom.discussion_turns")
    assert "FINAL" not in read.sql and read.sql.rstrip().endswith("LIMIT 1")
    assert read.params == {"org": "acme", "namespace": "meetings", "uri": "u", "revision": 3}


@pytest.mark.asyncio
async def test_maps_are_inserted_in_one_statement() -> None:
    ch = RecordingCH()
    await discussion_turns.write_turn_maps(
        [(_doc(), _map()), (_doc(revision=5, doc_id="d2"), _map())],
        ch=ch,  # type: ignore[arg-type]
    )
    rows = ch.inserted("discussion_turns")
    assert [(r["revision"], r["doc_id"]) for r in rows] == [(4, "d1"), (5, "d2")]
    assert len({r["version"] for r in rows}) == 1
