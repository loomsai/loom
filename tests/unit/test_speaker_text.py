"""Turns read back from a transcript's paragraphs, for a transcript stored without a
turn map or with a turnless one."""

from __future__ import annotations

from server.knowledge.domain.speaker_text import paragraph_turn_map
from server.knowledge.domain.transcripts import Entry, transcript_markdown


def test_each_labelled_paragraph_of_a_transcript_is_one_turn() -> None:
    text = transcript_markdown(
        [
            Entry(0.0, 2.0, "Ana Ruiz", "We ship on Friday."),
            Entry(2.0, 4.0, "Ben", "Agreed."),
            Entry(4.0, 6.0, "Ana Ruiz", "Then the review."),
        ]
    )
    turn_map = paragraph_turn_map(text)
    assert turn_map is not None
    assert turn_map.time_precision == "section"
    assert [t.speaker for t in turn_map.turns] == ["Ana Ruiz", "Ben", "Ana Ruiz"]
    assert [t.turn_id for t in turn_map.turns] == [1, 2, 3]
    assert all(t.speaker_ref == -1 for t in turn_map.turns)
    for turn in turn_map.turns:
        assert text[turn.char_start : turn.char_end].startswith(f"{turn.speaker}: ")
    assert text[turn_map.turns[1].char_start : turn_map.turns[1].char_end] == "Ben: Agreed."


def test_a_text_with_no_labelled_paragraph_has_no_map() -> None:
    assert paragraph_turn_map("Notes from the call.\n\nNothing else.") is None
    assert paragraph_turn_map("") is None
