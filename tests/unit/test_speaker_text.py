"""Turns read back from a transcript's paragraphs, for a transcript stored without a
turn map or with a turnless one; and the text, map and title with one person's turns
removed: section headings, a Meet export's title and Attendees, low-confidence spans,
and the same answer on its own output. With no placeholder (a chat thread's messages
past retention), the turns are cut and the text reads as a render of the rest."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

from server.knowledge.domain import slack
from server.knowledge.domain.discussion import Participant, TurnMap
from server.knowledge.domain.speaker_text import (
    PLACEHOLDER,
    Rewrite,
    paragraph_turn_map,
    relabel_turns,
    remove_turns,
)
from server.knowledge.domain.transcripts import (
    Entry,
    drive_export_turn_map,
    recording_turn_map,
    transcript_markdown,
)

WHEN = datetime(2026, 10, 2, 15, 0)
ANA = Participant("Ana Ruiz", "ana@acme.com", "")
BEN = Participant("Ben Ode", "ben@acme.com", "")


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


def _sectioned() -> tuple[str, TurnMap]:
    """Two sections: Ana opens the first and Ben answers; Ana alone speaks in the second."""
    return recording_turn_map(
        [
            Entry(0.0, 4.0, "Ana Ruiz", "Ana opens the planning with the export dates."),
            Entry(4.0, 8.0, "Ben Ode", "Ben moves the demo to Monday morning."),
            Entry(400.0, 404.0, "Ana Ruiz", "Ana closes with the hiring numbers."),
        ],
        recording_start=WHEN,
        item_time=WHEN,
        topic="Planning with Ana",
        participants=(ANA, BEN),
    )


def _ana(turn_map: TurnMap) -> list[int]:
    return [t.turn_id for t in turn_map.turns if t.speaker == "Ana Ruiz"]


def _kept_text_is_where_the_map_says(old: str, old_map: TurnMap, r: Rewrite) -> None:
    for before, after in zip(old_map.turns, r.turn_map.turns, strict=True):
        if after.speaker:
            assert (
                r.text[after.char_start : after.char_end]
                == old[before.char_start : before.char_end]
            )
        else:
            assert r.text[after.char_start : after.char_end] == PLACEHOLDER


def test_a_section_heading_over_a_removed_turn_reads_its_first_kept_turn() -> None:
    text, tm = _sectioned()
    assert text.startswith("# 00:00–00:08: Ana opens the planning")
    r = remove_turns(
        text, tm, "Planning with Ana", turn_ids=_ana(tm), participants=[0], retitle_at=None
    )
    assert "Ana opens" not in r.text and "Ana closes" not in r.text
    assert r.text.split("\n\n") == [
        "# 00:00–00:08: Ben moves the demo to Monday morning.",
        PLACEHOLDER,
        "Ben Ode: Ben moves the demo to Monday morning.",
        f"# 06:40–06:44: {PLACEHOLDER}",
        PLACEHOLDER,
    ]
    assert (r.turns_removed, r.participants_removed, r.retitled) == (2, 1, False)
    assert r.title == "Planning with Ana" and r.turn_map.topic == "Planning with Ana"
    assert r.turn_map.participants == (BEN,)
    assert [(t.speaker, t.speaker_ref) for t in r.turn_map.turns] == [
        ("", -1),
        ("Ben Ode", 0),
        ("", -1),
    ]
    _kept_text_is_where_the_map_says(text, tm, r)


def test_a_retitle_names_no_one_and_clears_the_topic() -> None:
    text, tm = _sectioned()
    r = remove_turns(
        text, tm, "Planning with Ana", turn_ids=_ana(tm), participants=[0], retitle_at=WHEN
    )
    assert r.title == "Meeting · 2026-10-02 15:00 UTC"
    assert (r.turn_map.topic, r.retitled) == ("", True)


def test_a_rewrite_of_its_own_output_changes_nothing() -> None:
    text, tm = _sectioned()
    once = remove_turns(
        text, tm, "Planning with Ana", turn_ids=_ana(tm), participants=[0], retitle_at=WHEN
    )
    twice = remove_turns(
        once.text, once.turn_map, once.title, turn_ids=_ana(tm), participants=(), retitle_at=WHEN
    )
    assert (twice.text, twice.turn_map, twice.title) == (once.text, once.turn_map, once.title)
    assert (twice.turns_removed, twice.participants_removed) == (0, 0)


MEET_EXPORT = (
    """## **Planning with Ana Ruiz**

# **Attendees**

Ana Ruiz, Ben Ode

# **Transcript**

### 00:05:00

Ana Ruiz: The export ships on Friday.

Ben Ode: The demo moves to Monday.

### 00:09:00

Ana Ruiz: Hiring closes next week.

### Meeting ended after 00:12:00 👋

"""
    "*This editable transcript was computer generated and might contain errors. "
    "People can also change the text after it was created.*\n"
)


def test_a_meet_export_loses_the_name_from_its_title_and_attendees() -> None:
    tm = drive_export_turn_map(MEET_EXPORT, item_time=WHEN)
    assert tm is not None and [p.name for p in tm.participants] == ["Ana Ruiz", "Ben Ode"]
    r = remove_turns(
        MEET_EXPORT,
        tm,
        "Planning with Ana Ruiz",
        turn_ids=_ana(tm),
        participants=[0],
        retitle_at=WHEN,
    )
    assert "Ana" not in r.text and "Ana" not in r.title
    paras = r.text.split("\n\n")
    assert paras[0] == "## **Meeting · 2026-10-02 15:00 UTC**"
    assert paras[2] == "Ben Ode"
    assert paras[5:9] == [
        PLACEHOLDER,
        "Ben Ode: The demo moves to Monday.",
        "### 00:09:00",
        PLACEHOLDER,
    ]
    assert r.turn_map.topic == "" and [p.name for p in r.turn_map.participants] == ["Ben Ode"]
    _kept_text_is_where_the_map_says(MEET_EXPORT, tm, r)


def test_a_meet_export_whose_only_attendee_goes_reads_the_placeholder() -> None:
    text = MEET_EXPORT.replace("Ana Ruiz, Ben Ode", "Ana Ruiz")
    tm = drive_export_turn_map(text, item_time=WHEN)
    assert tm is not None
    r = remove_turns(text, tm, "t", turn_ids=_ana(tm), participants=[0], retitle_at=None)
    paras = r.text.split("\n\n")
    assert paras[0] == "## **Planning with Ana Ruiz**"  # no retitle: the title stays
    assert paras[2] == PLACEHOLDER


def test_a_relabel_keeps_every_word_where_the_map_says() -> None:
    text, tm = _sectioned()
    r = relabel_turns(text, tm, "Planning with Ana", turn_ids=_ana(tm), participants=[0])
    assert (r.turns_removed, r.participants_removed, r.retitled) == (2, 1, False)
    assert r.title == "Planning with Ana" and r.turn_map.topic == "Planning with Ana"
    assert r.turn_map.participants == (BEN,)
    for before, after in zip(tm.turns, r.turn_map.turns, strict=True):
        old = text[before.char_start : before.char_end].split(": ", 1)
        new = r.text[after.char_start : after.char_end].split(": ", 1)
        assert new[1] == old[1]  # the words
        assert new[0] == ("Participant" if before.speaker == "Ana Ruiz" else old[0])
    assert [(t.speaker, t.speaker_ref) for t in r.turn_map.turns] == [
        ("Participant", -1),
        ("Ben Ode", 0),
        ("Participant", -1),
    ]
    again = relabel_turns(r.text, r.turn_map, r.title, turn_ids=_ana(tm), participants=())
    assert (again.text, again.turn_map, again.turns_removed) == (r.text, r.turn_map, 0)


def test_a_relabel_takes_the_name_out_of_a_meet_exports_attendees() -> None:
    tm = drive_export_turn_map(MEET_EXPORT, item_time=WHEN)
    assert tm is not None
    r = relabel_turns(
        MEET_EXPORT, tm, "Planning with Ana Ruiz", turn_ids=_ana(tm), participants=[0]
    )
    paras = r.text.split("\n\n")
    assert paras[0] == "## **Planning with Ana Ruiz**"  # the title is not a speaker key
    assert paras[2] == "Ben Ode"
    assert "Participant: The export ships on Friday." in paras
    assert "Participant: Hiring closes next week." in paras
    alone = MEET_EXPORT.replace("Ana Ruiz, Ben Ode", "Ana Ruiz")
    tm = drive_export_turn_map(alone, item_time=WHEN)
    assert tm is not None
    r = relabel_turns(alone, tm, "t", turn_ids=_ana(tm), participants=[0])
    assert r.text.split("\n\n")[2] == "Participant"


def test_a_low_confidence_span_inside_a_removed_turn_goes_and_a_kept_one_moves() -> None:
    text, tm = _sectioned()
    ana, ben = tm.turns[0], tm.turns[1]
    in_ana = (ana.char_start + 10, ana.char_start + 20, 0.4, 0)
    in_ben = (ben.char_start + 9, ben.char_start + 18, 0.3, 4000)
    tm = dataclasses.replace(tm, low_confidence=(in_ana, in_ben), confidence_available=True)
    r = remove_turns(text, tm, "t", turn_ids=_ana(tm), participants=[0], retitle_at=None)
    [(a, b, score, offset)] = r.turn_map.low_confidence
    assert (score, offset) == (0.3, 4000)
    assert r.text[a:b] == text[in_ben[0] : in_ben[1]]


def test_a_turn_id_the_map_does_not_hold_and_an_index_out_of_range_remove_nothing() -> None:
    text, tm = _sectioned()
    r = remove_turns(text, tm, "t", turn_ids=[99], participants=[7, -1], retitle_at=None)
    assert (r.text, r.turn_map, r.turns_removed, r.participants_removed) == (text, tm, 0, 0)


CHAT_AT = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
CHAT_PEOPLE = {
    "U0123ABCD": slack.Person("U0123ABCD", "Ana Lima"),
    "U0123ABCE": slack.Person("U0123ABCE", "Ben Ode"),
}


def _thread(hours: list[float]) -> tuple[list[dict[str, Any]], slack.Rendered]:
    ts = slack.ts_of(CHAT_AT)
    messages = [
        {
            "type": "message",
            "ts": slack.ts_of(CHAT_AT + timedelta(hours=h)),
            "user": ("U0123ABCD", "U0123ABCE")[i % 2],
            "text": f"message {i} about the export",
            "thread_ts": ts,
        }
        for i, h in enumerate(hours)
    ]
    return messages, _chat_render(messages)


def _chat_render(messages: list[dict[str, Any]]) -> slack.Rendered:
    out = slack.render(
        messages,
        item_type="slack_thread",
        channel_id="C0123ABCD",
        channel_name="design",
        team_url="https://acme.slack.com/",
        thread_ts=str(messages[0]["thread_ts"]),
        people=CHAT_PEOPLE,
    )
    assert out is not None
    return out


def test_a_cut_leaves_no_marker_and_reads_as_a_render_of_the_kept_messages() -> None:
    # Two messages on the first UTC day, one on the next: the first day goes whole, its
    # heading with it.
    messages, r = _thread([0, 1, 30])
    out = remove_turns(
        r.text, r.turn_map, "t", turn_ids=[1, 2], participants=[], retitle_at=None, placeholder=""
    )
    assert out.text == _chat_render(messages[2:]).text
    assert PLACEHOLDER not in out.text and "3 Dec 2026" not in out.text
    assert [t.turn_id for t in out.turn_map.turns] == [3]  # a kept turn keeps its id
    (kept,) = out.turn_map.turns
    old = r.turn_map.turns[2]
    assert out.text[kept.char_start : kept.char_end] == r.text[old.char_start : old.char_end]
    assert (kept.said_at, kept.permalink) == (old.said_at, old.permalink)
    assert (out.turns_removed, out.participants_removed) == (2, 0)


def test_a_cut_inside_a_day_keeps_its_heading_and_the_text_between() -> None:
    messages, r = _thread([0, 1, 2])
    out = remove_turns(
        r.text, r.turn_map, "t", turn_ids=[1], participants=[], retitle_at=None, placeholder=""
    )
    # The day keeps a message: its heading stays, and so does Ana, who wrote the third.
    assert out.text == _chat_render(messages[1:]).text
    assert out.text.startswith("# 3 Dec 2026 UTC\n\n")
    assert [p.store_id for p in out.turn_map.participants] == ["U0123ABCD", "U0123ABCE"]
    for turn in out.turn_map.turns:
        before = r.turn_map.turns[turn.turn_id - 1]
        assert (
            out.text[turn.char_start : turn.char_end] == r.text[before.char_start : before.char_end]
        )


def test_a_cut_of_its_own_output_changes_nothing() -> None:
    _, r = _thread([0, 1, 30])
    once = remove_turns(
        r.text, r.turn_map, "t", turn_ids=[1, 2], participants=[], retitle_at=None, placeholder=""
    )
    twice = remove_turns(
        once.text,
        once.turn_map,
        "t",
        turn_ids=[1, 2],
        participants=[],
        retitle_at=None,
        placeholder="",
    )
    assert (twice.text, twice.turn_map) == (once.text, once.turn_map)
    assert twice.turns_removed == 0
