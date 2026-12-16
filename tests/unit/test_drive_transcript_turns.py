"""A recognized Meet export gains a `marker` turn map over its unchanged text: each
`Speaker: text` paragraph at the time marker above it, with no end time."""

from __future__ import annotations

from datetime import UTC, datetime

from server.knowledge.domain.transcripts import drive_export_turn_map
from tests.unit.test_drive_transcript_markdown import DOCUMENT

MARKERS = DOCUMENT.replace("### 00:05:00", "### 00:00:05").replace("### 01:00:00", "### 00:01:10")


def test_each_speaker_paragraph_is_a_turn_at_its_marker() -> None:
    when = datetime(2026, 11, 3, 15, 0, tzinfo=UTC)
    tm = drive_export_turn_map(MARKERS, item_time=when)
    assert tm is not None
    assert (tm.time_precision, tm.recording_files, tm.item_time) == ("marker", 0, when)
    assert tm.topic == "Example meeting transcript"
    assert [(t.speaker, t.offset_start_ms, t.offset_end_ms, t.said_at) for t in tm.turns] == [
        ("Speaker A", 5000, None, None),
        ("Speaker B", 5000, None, None),
        ("Speaker B", 70000, None, None),
    ]
    assert [MARKERS[t.char_start : t.char_end] for t in tm.turns] == [
        "Speaker A: The first discussion paragraph stays here.",
        "Speaker B: The next paragraph stays separate.",
        "Speaker B: A later discussion paragraph stays here.",
    ]
    assert {t.recording_file for t in tm.turns} == {0}
    assert [p.name for p in tm.participants] == ["Speaker A", "Speaker B"]
    assert [t.speaker_ref for t in tm.turns] == [0, 1, 1]


def test_one_person_spelled_twice_is_one_participant() -> None:
    text = MARKERS.replace("Speaker A, Speaker B", "Ana Ruiz, ana  ruiz")
    tm = drive_export_turn_map(text)
    assert tm is not None
    assert [p.name for p in tm.participants] == ["Ana Ruiz"]


def test_other_texts_have_no_map() -> None:
    assert drive_export_turn_map(MARKERS.replace("\n", "\r\n")) is None
    assert drive_export_turn_map("# Notes\n\nNothing timed here.") is None
