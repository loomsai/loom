"""A recording's transcript keeps its text and gains a turn map: one turn per paragraph of
one speaker, its char range in that unchanged text and its offsets into the recording."""

from __future__ import annotations

import random
from datetime import UTC, datetime

from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.transcripts import (
    HEADING_WORDS,
    SECTION_SECONDS,
    Entry,
    _line,
    clock,
    layout_transcript,
    parse_time,
    recording_turn_map,
    transcript_markdown,
    transcript_markdown_with_turns,
)


def _reference_section(entries: list[Entry]) -> str:
    first = " ".join(entries[0].text.split()[:HEADING_WORDS])
    heading = f"# {clock(entries[0].start)}–{clock(max(e.end for e in entries))}: {first}"
    turns: list[tuple[str, list[str]]] = []
    for entry in entries:
        if turns and turns[-1][0] == entry.speaker:
            turns[-1][1].append(entry.text)
        else:
            turns.append((entry.speaker, [entry.text]))
    body = [
        _line(f"{speaker}: {' '.join(said)}" if speaker else " ".join(said))
        for speaker, said in turns
    ]
    return "\n\n".join([heading, *body])


def _reference_transcript_markdown(entries: list[Entry]) -> str:
    """The rendering before turn maps, kept as the oracle: a map never changes the text."""
    ordered = sorted((e for e in entries if e.text.strip()), key=lambda e: e.start)
    sections: list[list[Entry]] = []
    for entry in ordered:
        if sections and entry.start - sections[-1][0].start < SECTION_SECONDS:
            sections[-1].append(entry)
        else:
            sections.append([entry])
    return "\n\n".join(_reference_section(s) for s in sections)


MEETING = [
    Entry(1.0, 4.0, "Ana", "Shall we start?"),
    Entry(5.0, 9.0, "Ben", "I think latency is fine."),
    Entry(10.0, 14.5, "Ben", "And memory too."),
    Entry(330.0, 333.0, "Ana", "Next topic."),
]


def test_a_meeting_has_a_turn_per_speaker_paragraph() -> None:
    text, turns = transcript_markdown_with_turns(MEETING)
    assert text == _reference_transcript_markdown(MEETING)
    assert text == (
        "# 00:01–00:14: Shall we start?\n\nAna: Shall we start?\n\n"
        "Ben: I think latency is fine. And memory too.\n\n"
        "# 05:30–05:33: Next topic.\n\nAna: Next topic."
    )
    assert [(t.speaker, t.offset_start_ms, t.offset_end_ms) for t in turns] == [
        ("Ana", 1000, 4000),
        ("Ben", 5000, 14500),
        ("Ana", 330000, 333000),
    ]
    assert [text[t.char_start : t.char_end] for t in turns] == [
        "Ana: Shall we start?",
        "Ben: I think latency is fine. And memory too.",
        "Ana: Next topic.",
    ]
    assert all(t.said_at is None and t.recording_file == 1 for t in turns)


def test_a_known_recording_start_dates_each_turn() -> None:
    start = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
    text, tm = recording_turn_map(MEETING, recording_start=start, item_time=start)
    assert text == transcript_markdown(MEETING)
    assert tm.turns[1].said_at == datetime(2026, 11, 3, 14, 0, 5, tzinfo=UTC)
    assert (tm.time_precision, tm.recording_files, tm.kind) == ("turn", 1, "meeting")
    _text, unknown = recording_turn_map(MEETING, recording_start=None, item_time=None)
    assert unknown.turns[1].said_at is None
    assert unknown.time_precision == "turn"


def test_a_store_s_time_reads_in_utc() -> None:
    # An offset is converted, a time without one is read as UTC, and anything else is None.
    want = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
    for stamp in ("2026-11-03T15:00:00+01:00", "2026-11-03T14:00:00Z", "2026-11-03T14:00:00"):
        t = parse_time(stamp)
        assert t == want and t is not None and t.tzinfo is UTC
    assert parse_time("") is None and parse_time("yesterday") is None


def test_a_speaker_name_never_decides_between_two_people() -> None:
    two = (Participant("Ana", "", ""), Participant("ana", "a@x.io", ""))
    _text, tm = recording_turn_map(MEETING, recording_start=None, item_time=None, participants=two)
    assert tm.turns[0].speaker_ref == -1
    one = (Participant("Ben", "", ""), Participant("Ana Ruiz", "", ""))
    _text, tm = recording_turn_map(MEETING, recording_start=None, item_time=None, participants=one)
    assert [t.speaker_ref for t in tm.turns] == [-1, 0, -1]


def test_a_speaker_that_reads_as_markdown_is_escaped_inside_the_turn() -> None:
    entries = [Entry(0.0, 2.0, "# Bob", "hello there")]
    layout = layout_transcript(entries)
    (start, end, *_rest) = layout.runs[0]
    paragraph = layout.text[start:end]
    assert paragraph == "\\# Bob: hello there"
    a, b = layout.entry_spans[0]
    assert layout.text[a:b] == "hello there"
    assert start < a and b == end


def _random_entries(rng: random.Random) -> list[Entry]:
    speakers = ["Ana", "Ben", "", "# Head", "> quote", "- item", "Zoë 👋"]
    words = ["latency", "fine", "", "  ", "memory", "#", "ok", "🙂"]
    entries: list[Entry] = []
    for _ in range(rng.randint(0, 40)):
        start = rng.choice([0.0, 1.0, 1.0, rng.uniform(0, 7200)])
        text = " ".join(rng.choice(words) for _ in range(rng.randint(0, 5)))
        entries.append(Entry(start, start + rng.uniform(0, 30), rng.choice(speakers), text))
    return entries


def test_the_text_is_unchanged_and_turns_are_disjoint_paragraphs() -> None:
    rng = random.Random(3495)
    for _ in range(400):
        entries = _random_entries(rng)
        layout = layout_transcript(entries)
        assert layout.text == _reference_transcript_markdown(entries)
        paragraphs = layout.text.split("\n\n") if layout.text else []
        previous = 0
        for start, end, *_ in layout.runs:
            assert start >= previous
            previous = end
            assert layout.text[start:end] in paragraphs
            assert start == 0 or layout.text[start - 2 : start] == "\n\n"
            assert end == len(layout.text) or layout.text[end : end + 2] == "\n\n"
        for i, (a, b) in enumerate(layout.entry_spans):
            if a >= 0:
                assert layout.text[a:b] == entries[i].text
