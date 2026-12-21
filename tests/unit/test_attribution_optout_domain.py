"""A namespace's attribution opt-out list, pure: how a person is written and hashed, how a
change merges into the stored list, the preview's hash, and the relabel of a meeting map,
which reads a listed person as `Participant` with no name or email left and every word
kept."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from server.core.hashing import sha256_value
from server.erasure.domain.person_hash import person_hash
from server.identity.domain import settings_preview
from server.knowledge.domain.attribution_optout import (
    MAX_NAMES,
    OptOut,
    attribution_hash,
    changed_list,
    decode,
    encode,
    entry_of,
    forget_adder,
    hint_of,
    parse_person,
    relabel,
)
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, Participant
from server.knowledge.domain.transcripts import Entry, recording_turn_map, speaker_ref

AT = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
ANA = Participant("Ana Ruiz", "ana@example.com", "")
BEN = Participant("Ben Ode", "ben@example.com", "")


def _entry(raw: str, at: datetime = AT, actor: str = "human:admin@example.com"):  # type: ignore[no-untyped-def]
    return entry_of("acme", raw, actor=actor, at=at)


def _item(participants: tuple[Participant, ...] = (ANA, BEN)) -> DiscussionItem:
    text, tm = recording_turn_map(
        [
            Entry(0.0, 4.0, "Ana Ruiz", "The export ships on Friday."),
            Entry(4.0, 8.0, "Ben Ode", "The demo moves to Monday."),
            Entry(8.0, 12.0, "Ana Ruiz", "Hiring closes next week."),
        ],
        recording_start=AT,
        item_time=AT,
        topic="Weekly planning",
        participants=participants,
    )
    meta = ItemMeta(
        item_id="m1", address="rec://m1", item_type=tm.item_type, item_time=AT, title="t"
    )
    return DiscussionItem(meta, "Weekly planning", text, tm, {})


def _words(item: DiscussionItem) -> list[str]:
    """Each turn's words, after its `<speaker>: ` label."""
    return [item.text[t.char_start : t.char_end].split(": ", 1)[1] for t in item.turn_map.turns]


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ("ana@example.com", ("ana@example.com", ())),
        ("Ana Ruiz <Ana@Example.com>", ("ana@example.com", ("Ana Ruiz",))),
        ("  Ana   Ruiz  <ana@example.com> ", ("ana@example.com", ("Ana Ruiz",))),
    ],
)
def test_a_person_is_an_email_or_a_name_and_an_email(raw: str, parsed: tuple) -> None:  # type: ignore[type-arg]
    assert parse_person(raw) == parsed


@pytest.mark.parametrize(
    "raw", ["Ana Ruiz", "ana@", "@example.com", "A <ana@example.com>", "x" * 250 + "@example.com"]
)
def test_a_person_with_no_address_or_too_short_a_name_is_refused(raw: str) -> None:
    with pytest.raises(ValueError, match="Write a person as an email"):
        parse_person(raw)


def test_the_hint_shows_the_first_character_and_the_domain() -> None:
    assert hint_of("ana@example.com") == "a•••@example.com"
    entry = _entry("Ana Ruiz <ana@example.com>")
    assert entry.hint == "a•••@example.com"
    assert entry.sha256 == person_hash("acme", "email", "ana@example.com")
    assert entry.name_sha256 == (person_hash("acme", "name", "Ana Ruiz"),)
    assert "ana" not in encode([entry]).replace("a•••", "")


def test_an_added_person_already_listed_keeps_who_added_them_and_gains_names() -> None:
    first = _entry("ana@example.com", actor="human:first@example.com")
    again = _entry("Ana Ruiz <ana@example.com>", at=AT + timedelta(days=1))
    ben = _entry("ben@example.com", at=AT - timedelta(days=1))
    merged = changed_list([first, ben], [again], [])
    assert [e.hint for e in merged] == ["b•••@example.com", "a•••@example.com"]
    ana = merged[1]
    assert (ana.added_by, ana.added_at) == ("human:first@example.com", AT)
    assert ana.name_sha256 == again.name_sha256
    many = [_entry(f"Name{i} Person <ana@example.com>") for i in range(MAX_NAMES + 2)]
    assert len(changed_list([first], many, [])[0].name_sha256) == MAX_NAMES


def test_a_removed_person_leaves_the_list() -> None:
    ana, ben = _entry("ana@example.com"), _entry("ben@example.com")
    assert changed_list([ana, ben], [], [ana.sha256]) == (ben,)


def test_the_stored_list_reads_back_as_written() -> None:
    entries = (_entry("Ana Ruiz <ana@example.com>"), _entry("ben@example.com"))
    assert decode(encode(entries)) == entries
    assert decode("") == () and decode(None) == () and encode(()) == "[]"


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        '[{"sha256": "x"}]',
        '[{"sha256": "' + "a" * 64 + '"}]',
        "[" + "1," * 1000 + "1]",
    ],
)
def test_a_list_this_build_does_not_read_is_refused(raw: str) -> None:
    with pytest.raises(ValueError):
        decode(raw)


def test_the_preview_hash_is_order_free_and_wrapped_once() -> None:
    ana, ben = _entry("ana@example.com"), _entry("ben@example.com")
    one = attribution_hash(
        "acme", "eng", [ana, ben], ["r1", "r2"], [("rec://a", 1), ("rec://b", 2)]
    )
    two = attribution_hash(
        "acme", "eng", [ben, ana], ["r2", "r1"], [("rec://b", 2), ("rec://a", 1)]
    )
    assert one == two
    assert attribution_hash("acme", "eng", [ana], [], [("rec://a", 2)]) != attribution_hash(
        "acme", "eng", [ana], [], [("rec://a", 1)]
    )
    wrapped = settings_preview.sha256(attribution=one)
    assert wrapped == sha256_value({"attribution": one, "labels": ""}) and wrapped != one


def test_the_list_covers_a_person_by_email_and_by_name_alone() -> None:
    optout = OptOut("acme", (_entry("Ana Ruiz <ana@example.com>"),))
    assert optout.covers("Somebody", "ANA@example.com")
    assert optout.covers("Ana Ruiz", "")
    assert not optout.covers("Ana Ruiz", "other@example.com")  # the email decides
    assert not optout.covers("Ben Ode", "") and not optout.covers("", "")


def test_a_relabel_reads_the_person_as_participant_and_keeps_every_word() -> None:
    item = _item()
    out, relabelled = relabel(item, OptOut("acme", (_entry("ana@example.com"),)))
    assert relabelled == 2
    assert [(t.speaker, t.speaker_ref) for t in out.turn_map.turns] == [
        ("Participant", -1),
        ("Ben Ode", 0),
        ("Participant", -1),
    ]
    assert out.turn_map.participants == (BEN,)
    keys = " ".join(out.turn_map.speaker_keys())
    for gone in ("ana", "ruiz"):
        assert gone not in out.text.lower() and gone not in keys
    assert _words(out) == _words(item)
    assert (out.title, out.turn_map.topic) == (item.title, item.turn_map.topic)


def test_a_name_given_with_the_email_covers_a_transcript_that_shows_only_the_name() -> None:
    nameless = (Participant("Ana Ruiz", "", ""), BEN)
    out, relabelled = relabel(
        _item(nameless), OptOut("acme", (_entry("Ana Ruiz <ana@example.com>"),))
    )
    assert relabelled == 2 and [p.name for p in out.turn_map.participants] == ["Ben Ode"]
    bare, none = relabel(_item(nameless), OptOut("acme", (_entry("ana@example.com"),)))
    assert none == 0 and bare.turn_map.participants == nameless


def test_a_chat_an_empty_list_and_a_map_naming_no_one_come_back_unchanged() -> None:
    item = _item()
    chat = dataclasses.replace(item, turn_map=dataclasses.replace(item.turn_map, kind="chat"))
    listed = OptOut("acme", (_entry("ana@example.com"),))
    assert relabel(chat, listed) == (chat, 0)
    assert relabel(item, OptOut("acme", ())) == (item, 0)
    assert relabel(item, OptOut("acme", (_entry("cy@example.com"),))) == (item, 0)


def test_a_relabel_of_its_own_output_changes_nothing() -> None:
    listed = OptOut("acme", (_entry("ana@example.com"),))
    once, _ = relabel(_item(), listed)
    assert relabel(once, listed) == (once, 0)


def test_a_participant_named_participant_is_never_tied_to_a_turn() -> None:
    who = (Participant("Participant", "p@example.com", ""), BEN)
    assert speaker_ref("Participant", who) == -1
    assert speaker_ref("Ben Ode", who) == 1


def test_an_erasure_blanks_the_adder_and_keeps_the_entry() -> None:
    mine = _entry("ana@example.com", actor="human:Admin@Example.com")
    other = _entry("ben@example.com", actor="human:other@example.com")
    stored, n = forget_adder(encode([mine, other]), frozenset({"human:admin@example.com"}))
    after = decode(stored)
    assert n == 1
    assert [(e.sha256, e.added_by) for e in after] == [
        (mine.sha256, ""),
        (other.sha256, other.added_by),
    ]
    assert forget_adder(stored, frozenset({"human:admin@example.com"}))[1] == 0


def test_an_erasure_run_again_leaves_an_entry_added_after_it_completed() -> None:
    """A replay names the second its erasure completed in: an entry the same person added
    in a later second is a new write and keeps its adder; one added in that second or
    before loses it."""
    completed = AT + timedelta(days=1)
    forms = frozenset({"human:admin@example.com"})
    before = _entry("ana@example.com")
    within = _entry("ben@example.com", at=completed + timedelta(milliseconds=999))
    later = _entry("cy@example.com", at=completed + timedelta(seconds=1))
    stored, n = forget_adder(encode([before, within, later]), forms, completed)
    assert n == 2
    assert [e.added_by for e in decode(stored)] == ["", "", later.added_by]
    assert forget_adder(stored, forms, completed)[1] == 0
    assert forget_adder(stored, forms)[1] == 1  # a saga names no completion
