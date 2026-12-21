"""Transcript uploads converted by the server: a `.transcript.json` file laid out as a Zoom
recording's text with its turn map, the words its vendor scored below the threshold as
spans of that text, the fields the format refuses, and a `.vtt` file read exactly as a
Zoom recording's transcript is (AC-T6, AC-T7)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app.ingest_run import render_text
from server.knowledge.domain import transcript_upload as tu
from server.knowledge.domain.transcripts import parse_vtt, recording_turn_map

THRESHOLD = 0.6


def _turn(**more: Any) -> dict[str, Any]:
    return {
        "speaker": "Ana Ruiz",
        "start": 754.0,
        "end": 760.0,
        "text": "We ship on Friday.",
        **more,
    }


def _file(*turns: dict[str, Any], **more: Any) -> bytes:
    return json.dumps({"turns": list(turns) or [_turn()], **more}).encode()


def _convert(data: bytes, *, threshold: float = THRESHOLD) -> tu.Converted:
    c, _ = tu.convert(data, name="call.transcript.json", media_type="", threshold=threshold)
    return c


def _spans(c: tu.Converted) -> list[tuple[str, float, int]]:
    """Each low-confidence span as the words it covers, its score and its offset."""
    return [(c.text[a:b], score, at) for a, b, score, at in c.turn_map.low_confidence]


def _words(*scored: tuple[str, float | None, float | None]) -> list[dict[str, Any]]:
    return [{"text": t, "start": start, "confidence": score} for t, start, score in scored]


@pytest.mark.parametrize(
    ("text", "word", "span"),
    [
        ("die STRAẞE", "Straße", (4, 10)),
        ("Wir fliegen nach İstanbul morgen", "istanbul", (17, 25)),
        # A case-folded copy of the text would put these at 10 and 8.
        ("İstanbul RUSK", "Rusk", (9, 13)),
        ("Straße RUSK", "Rusk", (7, 11)),
    ],
)
def test_a_word_is_placed_on_the_text_as_written_whatever_its_case(
    text: str, word: str, span: tuple[int, int]
) -> None:
    placed = list(tu._placed(text, [tu.UploadWord(word, None, 0.1)]))
    assert [(a, b) for _, a, b in placed] == [span]


def test_a_word_the_text_does_not_hold_is_skipped_and_the_next_one_placed() -> None:
    words = [tu.UploadWord("STRASSE", None, 0.1), tu.UploadWord("ist", None, 0.1)]
    placed = list(tu._placed("Die Straße ist lang", words))
    assert [(w.text, a, b) for w, a, b in placed] == [("ist", 11, 14)]


def test_a_word_further_on_than_the_reach_is_skipped() -> None:
    text = "ok " + "x" * tu._WORD_REACH + " Rusk"
    words = [tu.UploadWord("ok", None, 0.1), tu.UploadWord("Rusk", None, 0.1)]
    assert [w.text for w, _, _ in tu._placed(text, words)] == ["ok"]
    near = "ok " + "x" * (tu._WORD_REACH - 2) + " Rusk"
    assert [w.text for w, _, _ in tu._placed(near, words)] == ["ok", "Rusk"]


def test_only_the_words_below_the_threshold_are_spans_at_their_own_start() -> None:
    # AC-T6: a word at 0.3 and words at 0.9, the threshold 0.6.
    words = _words(("We", 754.0, 0.9), ("ship", 754.4, 0.9), ("on", 754.8, 0.9))
    words += _words(("Friday.", 755.1, 0.3))
    c = _convert(_file(_turn(words=words)))
    assert c.text == "# 12:34–12:40: We ship on Friday.\n\nAna Ruiz: We ship on Friday."
    assert _spans(c) == [("Friday.", 0.3, 755_100)]
    assert c.turn_map.confidence_available
    (turn,) = c.turn_map.turns
    assert turn.asr_confidence == pytest.approx((0.9 * 3 + 0.3) / 4)
    assert (turn.offset_start_ms, turn.recording_file, c.turn_map.time_precision) == (
        754_000,
        1,
        "turn",
    )


def test_a_word_with_no_start_of_its_own_is_said_at_its_turn_start() -> None:
    c = _convert(_file(_turn(words=_words(("We", None, 0.2), ("ship", 754.4, 0.9)))))
    assert _spans(c) == [("We", 0.2, 754_000)]


def test_a_score_at_the_threshold_is_no_span() -> None:
    c = _convert(_file(_turn(words=_words(("Friday.", 755.1, THRESHOLD)))))
    assert c.turn_map.low_confidence == ()


def test_low_words_with_only_space_between_them_are_one_span() -> None:
    words = _words(
        ("We", 754.0, 0.9), ("ship", 754.4, 0.4), ("on", 754.8, 0.2), ("Friday.", 755.1, 0.9)
    )
    c = _convert(_file(_turn(words=words)))
    # The lower score and the first word's offset.
    assert _spans(c) == [("ship on", 0.2, 754_400)]


def test_punctuation_a_vendor_scores_is_no_word_to_check() -> None:
    words = _words(("We", 754.0, 0.9), ("—", 754.2, 0.0), ("ship", 754.4, 0.9))
    c = _convert(_file(_turn(text="We — ship", words=words)))
    assert c.turn_map.low_confidence == ()
    assert c.turn_map.turns[0].asr_confidence == pytest.approx(0.9)


def test_a_turn_scored_with_no_words_is_one_span_over_its_text() -> None:
    c = _convert(
        _file(
            _turn(), _turn(speaker="Ben", start=760.0, end=765.0, text="Fine by me", confidence=0.5)
        )
    )
    assert _spans(c) == [("Fine by me", 0.5, 760_000)]
    assert [t.asr_confidence for t in c.turn_map.turns] == [None, 0.5]


def test_a_file_with_no_score_says_so() -> None:
    c = _convert(_file())
    assert not c.turn_map.confidence_available
    assert c.turn_map.low_confidence == ()
    assert c.turn_map.turns[0].asr_confidence is None


def test_milliseconds_sent_as_seconds_are_refused_naming_the_field() -> None:
    with pytest.raises(tu.TranscriptInvalid) as e:
        _convert(_file(_turn(start=0, end=7_200_000)))
    assert str(e.value).startswith("turns[0].end: ")
    assert "divided by 1,000" in str(e.value)


@pytest.mark.parametrize(
    ("data", "path"),
    [
        (b"{not json", "file"),
        (b"[]", "file"),
        (b"\xff\xfe", "file"),
        (json.dumps({"turns": []}).encode(), "turns"),
        (_file(_turn(start=10, end=5)), "turns[0].end"),
        (_file(_turn(start="10")), "turns[0].start"),
        (_file(_turn(confidence=1.5)), "turns[0].confidence"),
        # An integer past a float's range, and one longer than Python converts.
        (_file(_turn(start=10**400)), "turns[0].start"),
        (_file(_turn(confidence=10**400)), "turns[0].confidence"),
        (b'{"turns": [{"start": ' + b"1" * 5_000 + b"}]}", "file"),
        (_file(_turn(words=[{"text": "We", "confidence": -0.1}])), "turns[0].words[0].confidence"),
        (_file(_turn(text=None)), "turns[0].text"),
        (_file(participants=[{"name": " "}]), "participants[0].name"),
        (_file(started_at="2026-11-03T14:00:00"), "started_at"),
        (_file(recording_link="http://zoom.us/rec/share/abc"), "recording_link"),
    ],
)
def test_a_field_that_breaks_the_format_is_named(data: bytes, path: str) -> None:
    with pytest.raises(tu.TranscriptInvalid) as e:
        _convert(data)
    assert str(e.value).startswith(f"{path}: ")


def test_the_meeting_start_dates_each_turn_and_the_link_loses_its_passcode() -> None:
    data = _file(
        started_at="2026-11-03T15:00:00+01:00",
        recording_link="https://zoom.us/rec/share/abc?pwd=secret&startTime=1",
        title="Pricing review",
    )
    c, title = tu.convert(data, name="call.transcript.json", media_type="", threshold=THRESHOLD)
    assert title == "Pricing review"
    assert c.turn_map.item_time == datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
    assert c.turn_map.recording_start == c.turn_map.item_time
    assert c.turn_map.turns[0].said_at == datetime(2026, 11, 3, 14, 12, 34, tzinfo=UTC)
    assert c.turn_map.recording_link == "https://zoom.us/rec/share/abc?startTime=1"


def test_keys_the_format_does_not_name_are_ignored() -> None:
    plain = _convert(_file())
    noisy = _convert(
        json.dumps(
            {
                "vendor": {"model": "x"},
                "turns": [{**_turn(), "channel": 2, "words": [{"text": "We", "punctuated": True}]}],
            }
        ).encode()
    )
    assert (noisy.text, noisy.turn_map.turns) == (plain.text, plain.turn_map.turns)


def test_a_turn_names_its_participant_by_email_before_its_name() -> None:
    people = [{"name": "Ana", "email": "ana@acme.com"}, {"name": "Ana", "email": "Ana@Other.com"}]
    turns = (
        _turn(speaker="Ana", speaker_email="ANA@other.com"),
        _turn(speaker="Ben", speaker_email="ben@acme.com", start=760.0, end=762.0, text="Fine."),
        _turn(speaker="Ana", start=762.0, end=765.0, text="Again."),
    )
    c = _convert(_file(*turns, participants=people))
    # Two participants named Ana: the name alone names neither.
    assert [t.speaker_ref for t in c.turn_map.turns] == [1, 2, -1]
    # A speaker's address the file does not list is a participant, so an erasure by
    # address finds the meeting.
    assert [(p.name, p.email) for p in c.turn_map.participants] == [
        ("Ana", "ana@acme.com"),
        ("Ana", "ana@other.com"),
        ("Ben", "ben@acme.com"),
    ]


def test_blank_turns_are_dropped_and_counted_apart_from_coverage() -> None:
    turns = [
        _turn(),
        _turn(text="  "),
        _turn(speaker="Ben", start=760.0, end=762.0, text="Fine."),
        _turn(text=""),
        _turn(start=763.0, end=764.0, text="Good."),
    ]
    c = _convert(_file(*turns))
    assert (c.turns, c.blank) == (3, 2)
    artifact = tu.artifact(c)
    assert (artifact.coverage.total, artifact.coverage.extracted, artifact.coverage.complete) == (
        3,
        3,
        True,
    )
    assert artifact.warnings == ("2 blank turns dropped",)
    assert render_text(artifact).content == c.text
    assert artifact.format == "transcript"


VTT = """WEBVTT

1
00:12:34.000 --> 00:12:40.000
Ana Ruiz: We ship on Friday.

2
00:12:40.000 --> 00:12:45.000
Ben: Fine by me.

3
00:12:45.000 --> 00:12:46.000
<v Ben></v>
"""


def test_a_vtt_file_reads_as_a_zoom_recording_transcript() -> None:
    # AC-T7: the same sections and turn map as the file synced from Zoom.
    c, title = tu.convert(VTT.encode(), name="call.VTT", media_type="", threshold=THRESHOLD)
    text, turn_map = recording_turn_map(parse_vtt(VTT), recording_start=None, item_time=None)
    assert (c.text, c.turn_map) == (text, turn_map)
    assert title == ""
    assert (c.turns, c.blank) == (2, 1)
    assert not c.turn_map.confidence_available
    assert render_text(tu.artifact(c)).content == c.text


def test_the_name_or_media_type_says_which_form_a_file_is() -> None:
    by_type, _ = tu.convert(
        VTT.encode(), name="call", media_type="text/vtt; charset=utf-8", threshold=0.6
    )
    assert by_type.turns == 2
    # A `.transcript.json` name is the JSON form whatever its media type says.
    json_form, _ = tu.convert(
        _file(), name="Call.Transcript.JSON", media_type="text/vtt", threshold=0.6
    )
    assert json_form.text.endswith("Ana Ruiz: We ship on Friday.")
    with pytest.raises(tu.TranscriptInvalid, match=r"^file: UTF-8 text is required"):
        tu.convert(b"\xff", name="call.vtt", media_type="", threshold=0.6)


def test_a_diarized_transcript_ties_no_label_to_a_participant_of_that_name() -> None:
    upload = tu.parse_transcript_json(
        _file(_turn(speaker="Ben"), participants=[{"name": "Ben", "email": "ben@example.com"}])
    )
    assert [t.speaker_ref for t in tu.upload_turn_map(upload, threshold=0.6).turn_map.turns] == [0]
    diarized = tu.upload_turn_map(upload, threshold=0.6, diarized=True)
    assert [t.speaker_ref for t in diarized.turn_map.turns] == [-1]
    assert [p.email for p in diarized.turn_map.participants] == ["ben@example.com"]


def test_a_decoded_transcript_reads_as_its_file_does() -> None:
    doc = {"turns": [_turn()], "title": "Weekly", "started_at": "2026-11-03T14:00:00Z"}
    assert tu.transcript_of(doc) == tu.parse_transcript_json(json.dumps(doc).encode())
    with pytest.raises(tu.TranscriptInvalid, match=r"^turns: "):
        tu.transcript_of({"turns": []})
