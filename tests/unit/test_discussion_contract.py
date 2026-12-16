"""The discussion contract's pure rules: offsets as people read them, speaker keys, the
one name normalizer, passcode-free links and which documents are discussions."""

from __future__ import annotations

import dataclasses
import typing

import pytest

from server.knowledge.domain import discussion, sources
from server.knowledge.domain.discussion import (
    ItemMeta,
    Participant,
    SpeakerKeyKind,
    Turn,
    TurnMap,
    clock_text,
    discussion_kind,
    normalize_name,
    offset_text,
    section_map,
    speaker_key,
    speakers_of,
    strip_passcode,
)


def _turn(n: int, start: int, end: int, speaker: str = "Ana") -> Turn:
    return Turn(n, speaker, -1, None, None, None, start, end, "", None)


def _map(
    *turns: Turn, people: tuple[Participant, ...] = (), kind: discussion.Kind = "meeting"
) -> TurnMap:
    return TurnMap(kind, "meeting_transcript", None, "turn", None, "", "", people, turns, (), False)


def test_clock_and_offset_text() -> None:
    assert [clock_text(ms) for ms in (0, 754_000, 3_600_000)] == ["0:00", "12:34", "1:00:00"]
    assert offset_text(754_000, "turn") == "12:34 into the recording"
    assert offset_text(754_000, "marker") == "12:34 into the meeting"
    assert offset_text(5000, "turn", file=2, files=2) == "0:05 into recording 2 of 2"
    assert offset_text(5000, "turn", file=2, files=1) == "0:05 into the recording"
    assert offset_text(5000, "turn", file=0, files=2) == "0:05 into the recording"
    assert offset_text(5000, "marker", file=2, files=2) == "0:05 into the meeting"


def test_speakers_in_the_order_they_first_speak() -> None:
    turns = [
        _turn(1, 0, 1, "Ben"),
        _turn(2, 2, 3, "Ana"),
        _turn(3, 4, 5, "ben"),
        _turn(4, 6, 7, ""),
    ]
    assert speakers_of(turns) == ("Ben", "Ana")


def test_new_fields_default_to_zero() -> None:
    assert _turn(1, 0, 1).recording_file == 0
    assert _map().recording_files == 0


def test_a_link_keeps_no_passcode() -> None:
    assert (
        strip_passcode("https://zoom.us/rec/share/abc?pwd=x&startTime=1")
        == "https://zoom.us/rec/share/abc?startTime=1"
    )
    assert strip_passcode("https://zoom.us/rec/share/abc#pwd=x") == "https://zoom.us/rec/share/abc"
    assert strip_passcode("http://zoom.us/rec/share/abc") == ""
    assert strip_passcode("not a link") == ""
    # A user name or password before the host is a credential too: no link is kept.
    assert strip_passcode("https://u:p@zoom.us/j/1?pwd=x") == ""
    assert strip_passcode("https://u@zoom.us/j/1") == ""


def test_overlapping_turns() -> None:
    tm = _map(_turn(1, 0, 10), _turn(2, 12, 20), _turn(3, 22, 30))
    assert [t.turn_id for t in tm.overlapping(5, 15)] == [1, 2]
    assert [t.turn_id for t in tm.overlapping(10, 12)] == []  # touching shares no char
    assert [t.turn_id for t in tm.overlapping(13, 14)] == [2]
    assert _map().overlapping(0, 10) == ()
    assert tm.overlapping(5, 5) == ()


def test_which_documents_are_discussions() -> None:
    assert discussion_kind({"ingested_format": "transcript"}) == "meeting"
    assert discussion_kind({"source_kind": "slack"}) == "chat"
    assert discussion_kind({"ingested_format": "pdf"}) == ""


def test_the_one_name_normalizer() -> None:
    assert normalize_name("Ａｎａ") == "ana"
    assert normalize_name("Straße") == "strasse"
    assert normalize_name(" Ana \t Ruiz ") == "ana ruiz"
    assert normalize_name("  ") == ""
    # A source's name is another thing, normalized by its own rule.
    assert sources.normalize_name(" Ana \t Ruiz ") != normalize_name(" Ana \t Ruiz ")


def test_speaker_keys() -> None:
    assert speaker_key("email", " Ana@Acme.com ") == "email:ana@acme.com"
    assert speaker_key("slack_id", "U0AB") == "slack_id:u0ab"
    assert speaker_key("name", "Ana  RUIZ") == "name:ana ruiz"
    assert speaker_key("name", "") == ""
    assert set(typing.get_args(SpeakerKeyKind)) == {"email", "slack_id", "name"}
    with pytest.raises(ValueError):
        speaker_key("phone", "1")  # type: ignore[arg-type]


def test_a_map_keys_its_people_and_speakers() -> None:
    zoom = _map(
        _turn(1, 0, 1, "Ana Ruiz"),
        _turn(2, 2, 3, "Ben"),
        people=(Participant("Ana Ruiz", "ana@acme.com", "zoom-user-1"), Participant("Cy", "", "")),
    )
    assert zoom.speaker_keys() == ("email:ana@acme.com", "name:ana ruiz", "name:ben", "name:cy")
    chat = _map(people=(Participant("Ana", "", "U0AB"),), kind="chat")
    assert chat.speaker_keys() == ("name:ana", "slack_id:u0ab")
    assert zoom.emails() == ("ana@acme.com",)


def test_item_meta_fields() -> None:
    meta = ItemMeta("1", "zoom://m/1", "meeting_transcript", None, "Weekly")
    assert (meta.participants_known, meta.item_rules_only) == (False, False)
    names = [f.name for f in dataclasses.fields(ItemMeta)]
    assert names[:5] == ["item_id", "address", "item_type", "item_time", "title"]
    assert names[-1] == "item_rules_only"


def test_a_section_map_has_no_turns() -> None:
    tm = section_map(kind="meeting", item_type="meeting_transcript", item_time=None)
    assert (tm.time_precision, tm.turns, tm.recording_files) == ("section", (), 0)
