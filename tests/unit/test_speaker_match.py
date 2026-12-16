"""The speaker matcher: which turns and participants of a turn map are one person's, by
email, Slack member id or a name no participant ties to another person's email."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.erasure.domain import person_hash as ph
from server.erasure.domain import speaker_match as sm
from server.knowledge.domain.discussion import Kind, Participant, Turn, TurnMap

ANA = sm.ClearPerson.of(["ana@acme.com"], [], ["Ana Ruiz"])


def _map(
    participants: list[tuple[str, str, str]],
    turns: list[tuple[str, int, str]],
    *,
    kind: Kind = "meeting",
) -> tuple[TurnMap, str]:
    """A turn map over `<speaker>: <words>` paragraphs, and its text."""
    text, spans = "", []
    for speaker, _ref, words in turns:
        if text:
            text += "\n\n"
        start = len(text)
        text += f"{speaker}: {words}"
        spans.append((start, len(text)))
    turn_map = TurnMap(
        kind=kind,
        item_type="slack_thread" if kind == "chat" else "meeting_transcript",
        item_time=None,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=tuple(Participant(n, e, s) for n, e, s in participants),
        turns=tuple(
            Turn(i + 1, speaker, ref, None, None, None, start, end, "", None)
            for i, ((speaker, ref, _w), (start, end)) in enumerate(zip(turns, spans, strict=True))
        ),
        low_confidence=(),
        confidence_available=False,
    )
    return turn_map, text


def _match(
    person: sm.PersonKeys,
    turn_map: TurnMap,
    text: str,
    selected: frozenset[str] | None = None,
) -> sm.DocMatch:
    return sm.match_turn_map(person, turn_map, text, selected=selected)


def test_a_participant_with_the_persons_email_matches_by_email() -> None:
    m, text = _map([("Ana Ruiz", "ana@acme.com", "")], [("Ana Ruiz", 0, "hello there")])
    found = _match(ANA, m, text)
    assert (found.basis, found.turn_ids, found.participants) == ("email", (1,), (0,))
    assert found.labels == ("Ana Ruiz",)


def test_a_slack_member_id_matches_in_a_chat_and_not_in_a_meeting() -> None:
    person = sm.ClearPerson.of([], ["U0123ABC"], [])
    chat, text = _map([("ana", "", "U0123ABC")], [("ana", 0, "hi")], kind="chat")
    assert _match(person, chat, text).basis == "slack_id"
    meeting, text = _map([("ana", "", "U0123ABC")], [("ana", 0, "hi")])
    assert _match(person, meeting, text).basis == ""


def test_a_name_another_persons_email_holds_is_not_matched() -> None:
    person = sm.ClearPerson.of([], [], ["Ana R."])
    m, text = _map([("Ana R.", "ana@other.com", "")], [("Ana R.", 0, "hi")])
    found = _match(person, m, text)
    assert (found.basis, found.turn_ids, found.participants) == ("", (), ())


def test_example_a_a_name_tied_to_another_email_matches_nothing() -> None:
    person = sm.ClearPerson.of([], [], ["Ana Ruiz"])
    m, text = _map(
        [("Ana Ruiz", "ana@other.com", ""), ("Ana Ruiz", "", "")], [("Ana Ruiz", -1, "hi")]
    )
    found = _match(person, m, text)
    assert (found.basis, found.turn_ids, found.participants, found.labels) == ("", (), (), ())


def test_example_a_with_the_persons_email_removes_only_that_participant() -> None:
    m, text = _map(
        [("Ana Ruiz", "ana@other.com", ""), ("Ana Ruiz", "ana@acme.com", "")],
        [("Ana Ruiz", -1, "hi")],
    )
    found = _match(ANA, m, text)
    assert (found.basis, found.turn_ids, found.participants) == ("email", (), (1,))
    assert found.labels == ("Ana Ruiz",)
    assert _match(ANA, m, text, frozenset()).participants == ()


def test_an_email_less_participant_of_the_name_is_matched_and_removed() -> None:
    person = sm.ClearPerson.of([], [], ["Ana Ruiz"])
    m, text = _map([("Ana Ruiz", "", "")], [("Ana Ruiz", 0, "hi")])
    found = _match(person, m, text)
    assert (found.basis, found.turn_ids, found.participants) == ("name_only", (1,), (0,))


def test_a_turn_with_no_participant_matches_by_its_label() -> None:
    person = sm.ClearPerson.of([], [], ["Ana Ruiz"])
    m, text = _map([("Ben", "ben@acme.com", "")], [("Ana Ruiz", -1, "hi")])
    found = _match(person, m, text)
    assert (found.basis, found.turn_ids) == ("name_only", (1,))


def test_an_empty_selection_removes_nothing_and_still_lists_the_labels() -> None:
    m, text = _map([("Ana Ruiz", "ana@acme.com", "")], [("Ana Ruiz", 0, "hi")])
    found = _match(ANA, m, text, frozenset())
    assert (found.turn_ids, found.participants, found.turn_hashes) == ((), (), ())
    assert found.labels == ("Ana Ruiz",)
    assert found.basis == "email"


def test_example_b_a_deselected_label_keeps_its_turns_and_participant() -> None:
    person = sm.ClearPerson.of(["ana@acme.com"], [], ["Ana Ruiz", "Ana R."])
    m, text = _map(
        [("Ana Ruiz", "ana@acme.com", ""), ("Ana R.", "", "")],
        [("Ana Ruiz", 0, "one"), ("Ana R.", 1, "two"), ("Ana Ruiz", 0, "three")],
    )
    found = _match(person, m, text, frozenset({person.selection_key("Ana Ruiz")}))
    assert found.turn_ids == (1, 3)
    assert found.participants == (0,)
    assert found.labels == ("Ana Ruiz", "Ana R.")


def test_selected_turns_pointing_at_the_persons_participant_remove_it() -> None:
    person = sm.ClearPerson.of(["ana@acme.com"], [], ["Ana R."])
    m, text = _map([("Ana Ruiz", "ana@acme.com", "")], [("Ana R.", 0, "hi")])
    found = _match(person, m, text, frozenset({person.selection_key("Ana R.")}))
    assert (found.turn_ids, found.participants) == ((1,), (0,))


def test_a_participant_with_no_turn_is_listed_and_follows_the_selection() -> None:
    m, text = _map(
        [("Ana Ruiz", "ana@acme.com", ""), ("Ben", "ben@acme.com", "")], [("Ben", 1, "hi")]
    )
    found = _match(ANA, m, text)
    assert (found.turn_ids, found.participants, found.labels) == ((), (0,), ("Ana Ruiz",))
    assert _match(ANA, m, text, frozenset({"ana ruiz"})).participants == (0,)
    assert _match(ANA, m, text, frozenset()).participants == ()


def test_clear_and_hashed_people_match_alike() -> None:
    clear = sm.ClearPerson.of(["ana@acme.com"], ["U0123ABC"], ["Ana Ruiz", "Ana R."])
    hashed = sm.HashedPerson(
        org="acme",
        emails=frozenset({ph.person_hash("acme", "email", "ana@acme.com")}),
        slack_ids=frozenset({ph.person_hash("acme", "slack_id", "U0123ABC")}),
        names=frozenset({ph.person_hash("acme", "name", n) for n in ("Ana Ruiz", "Ana R.")}),
    )
    m, text = _map(
        [("Ana Ruiz", "ana@acme.com", ""), ("Ana R.", "", "")],
        [("Ana Ruiz", 0, "one"), ("Ana R.", 1, "two")],
    )
    assert _match(clear, m, text, frozenset({clear.selection_key("Ana R.")})) == _match(
        hashed, m, text, frozenset({hashed.selection_key("Ana R.")})
    )


def test_a_turn_hash_ignores_spacing_and_case_and_not_a_word() -> None:
    base = sm.turn_sha256("Ana Ruiz", "We ship on Friday")
    assert sm.turn_sha256("ana  ruiz", "we  SHIP on friday") == base
    assert sm.turn_sha256("Ana Ruiz", "We ship on Monday") != base


def test_the_preview_hash_ignores_key_order() -> None:
    a = sm.preview_sha256(
        {"eng": {"u1": ["Ana", "Ana R."], "u2": []}, "ops": {"u3": ["Ana"]}},
        {"eng": {"u1": ["h2", "h1"]}, "ops": {"u3": ["h3"]}},
    )
    b = sm.preview_sha256(
        {"ops": {"u3": ["Ana"]}, "eng": {"u2": [], "u1": ["Ana R.", "Ana"]}},
        {"ops": {"u3": ["h3"]}, "eng": {"u1": ["h1", "h2"]}},
    )
    assert a == b
    assert a != sm.preview_sha256({"eng": {"u1": ["Ana"]}}, {"eng": {"u1": ["h1"]}})


def test_a_decision_quotes_the_person_from_eight_words_on() -> None:
    runs = sm.quote_runs(["one two three four five six seven eight nine"])
    assert sm.quotes_person(["x one two three four five six seven eight y"], runs)
    assert not sm.quotes_person(["one two three four five six seven"], runs)


def test_a_label_resembles_a_given_name() -> None:
    assert sm.resembles("Ana R.", [("ana", "ruiz")])
    assert sm.resembles("Ana Ruíz", [("ana", "ruiz")])
    assert not sm.resembles("Ben", [("ana", "ruiz")])


@pytest.mark.parametrize("person", ["clear", "hashed"])
def test_key_basis_reads_the_kind_from_the_key(person: str) -> None:
    keys: sm.PersonKeys = ANA
    if person == "hashed":
        keys = sm.HashedPerson(
            org="acme",
            emails=frozenset({ph.person_hash("acme", "email", "ana@acme.com")}),
            slack_ids=frozenset({ph.person_hash("acme", "slack_id", "U0123ABC")}),
            names=frozenset({ph.person_hash("acme", "name", "Ana Ruiz")}),
        )
    else:
        keys = ANA.with_slack(["U0123ABC"])
    assert sm.key_basis(keys, ["email:ana@acme.com", "name:ana ruiz"]) == "email"
    assert sm.key_basis(keys, ["slack_id:u0123abc"]) == "slack_id"
    assert sm.key_basis(keys, ["name:ana ruiz"]) == "name_only"
    assert sm.key_basis(keys, ["email:ben@acme.com", "name:ben"]) == ""


def _doc(
    revision: int,
    hashes: set[str],
    selected: set[str] | None = None,
    kind: str = "meeting",
    labels: dict[str, str] | None = None,
) -> sm.ChangeDoc:
    """A document whose matched turns are `hashes`, each spoken by "ana" unless `labels`
    says otherwise."""
    return sm.ChangeDoc(
        title="Weekly",
        kind=kind,
        revision=revision,
        labels={h: (labels or {}).get(h, "ana") for h in hashes},
        selected=frozenset(hashes if selected is None else selected),
    )


def test_no_earlier_preview_has_no_changes() -> None:
    assert sm.change_lines({}, {}, {"u": _doc(1, {"a"})}, {}) == []


def test_a_changed_turn_is_counted() -> None:
    assert sm.change_lines({"u": ["a", "b"]}, {"u": 1}, {"u": _doc(2, {"a", "c"})}, {}) == [
        "Weekly: 1 of this person's turns changed since the preview",
        "Weekly: 1 new turn by this person",
    ]


def test_a_turn_of_a_label_the_earlier_preview_did_not_select_is_only_selected() -> None:
    """The document moved and "ana r." is matched only now (a name added): her turn may be
    an old one, so it is not called new."""
    now = _doc(2, {"a", "c", "d"}, labels={"c": "ana r.", "d": "ana"})
    assert sm.change_lines({"u": ["a"]}, {"u": 1}, {"u": now}, {}) == [
        "Weekly: 1 new turn by this person",
        "Weekly: 1 more turn of this person is selected",
    ]


def test_a_document_at_the_same_revision_did_not_change() -> None:
    """Left out earlier (no turn hashes), selected now: its turns are not new, nor are the
    turns a name added since matches."""
    assert sm.change_lines({"u": []}, {"u": 1}, {"u": _doc(1, {"a", "b"})}, {}) == []
    assert sm.change_lines({"u": ["a"]}, {"u": 1}, {"u": _doc(1, {"a", "b"})}, {}) == []


def test_a_document_left_out_earlier_that_moved_says_only_that_it_changed() -> None:
    assert sm.change_lines({"u": []}, {"u": 1}, {"u": _doc(2, {"a", "b"})}, {}) == [
        "Weekly changed since the preview"
    ]


def test_new_turns_by_others_are_counted_per_kind() -> None:
    lines = sm.change_lines(
        {"t": ["a"], "m": ["b"], "n": ["c"]},
        {"t": 1, "m": 1, "n": 1},
        {"t": _doc(2, {"a"}, kind="chat"), "m": _doc(3, {"b"}), "n": _doc(4, {"c"})},
        {},
    )
    assert lines == [
        "1 thread has new replies, none by this person",
        "2 transcripts have new turns, none by this person",
    ]


def test_a_moved_document_with_turns_left_out_is_never_said_to_have_turns_by_others_only() -> None:
    """The selection leaves out Ana's "ana r." turns, which are never compared: one of them
    may be new, so the line does not say "none by this person"."""
    now = _doc(2, {"a", "c"}, selected={"a"}, labels={"c": "ana r."})
    assert sm.change_lines({"u": ["a"]}, {"u": 1}, {"u": now}, {}) == [
        "Weekly changed since the preview"
    ]


def test_a_new_document_is_counted() -> None:
    assert sm.change_lines(
        {"u": ["a"]}, {"u": 1}, {"u": _doc(1, {"a"}), "v": _doc(1, {"b"})}, {}
    ) == ["1 new document matches"]


def test_a_deleted_document_is_named_with_its_day() -> None:
    day = datetime(2026, 11, 4, tzinfo=UTC)
    gone = sm.GoneDoc(title="Board prep", revision=1, item_time=day, deleted=True)
    assert sm.change_lines({"u": ["a"]}, {"u": 1}, {}, {"u": gone}) == [
        "Board prep · 2026-11-04 was deleted"
    ]
    assert sm.change_lines({"u": ["a"]}, {"u": 1}, {}, {"u": None}) == [
        "The document at u was deleted"
    ]


def test_a_document_that_no_longer_matches_counts_its_turns_as_changed() -> None:
    gone = sm.GoneDoc(title="Board prep", revision=2, item_time=None, deleted=False)
    assert sm.change_lines({"u": ["a", "b"]}, {"u": 1}, {}, {"u": gone}) == [
        "Board prep: 2 of this person's turns changed since the preview"
    ]
    assert sm.change_lines({"u": []}, {"u": 1}, {}, {"u": gone}) == [
        "Board prep changed since the preview"
    ]


def test_a_document_no_longer_listed_at_the_same_revision_did_not_change() -> None:
    """Other identifiers, or the cap, left it out: its sources did not move."""
    gone = sm.GoneDoc(title="Board prep", revision=1, item_time=None, deleted=False)
    assert sm.change_lines({"u": ["a", "b"]}, {"u": 1}, {}, {"u": gone}) == []
