"""The speaker suppression a discussion write applies: each active entry's person's turns,
participants and title are removed before the write is stored, a legal hold keeps them
and counts them for the wait rows, and an unreadable namespace stops the write."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import suppression
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, Participant, Turn, TurnMap
from server.knowledge.domain.speaker_text import PLACEHOLDER, remove_turns

ORG = "o"
ADDRESS = "zoom://acme/meetings/m1"
WHEN = datetime(2026, 10, 2, 15, 0, tzinfo=UTC)


def _person(emails: tuple[str, ...] = (), names: tuple[str, ...] = ()) -> sm.HashedPerson:
    request = {
        "namespaces": ["eng"],
        "identifiers": {"emails": list(emails), "speaker_names": list(names)},
    }
    stored = scopes.hash_speaker_scope(
        ORG,
        scopes.parse_speaker_scope(json.dumps(request)),
        preview_sha256="",
        narrowed={},
        decisions_reach="scope",
    )
    return sm.HashedPerson.of_scope(ORG, scopes.parse_speaker_scope(stored))


def _entry(
    entry_id: str,
    person: sm.HashedPerson,
    *,
    retitle_later: bool = False,
    selected: dict[str, frozenset[str]] | None = None,
    kept_titles: frozenset[str] = frozenset(),
) -> sm.SuppressionEntry:
    return sm.SuppressionEntry(
        entry_id=entry_id,
        erasure_id=f"er_{entry_id}",
        reference="T-1",
        person=person,
        retitle_later=retitle_later,
        retitled=frozenset(),
        selected=selected or {},
        kept_titles=kept_titles,
        decision_reach=("eng",),
        include_naming_decisions=False,
        state="active",
    )


ANA = _person(("ana@acme.com",), ("Ana Ruiz",))


def _item(
    participants: list[tuple[str, str]],
    turns: list[tuple[str, int, str]],
    *,
    title: str = "Weekly planning",
    topic: str = "",
) -> DiscussionItem:
    text, spans = "", []
    for speaker, _ref, words in turns:
        if text:
            text += "\n\n"
        start = len(text)
        text += f"{speaker}: {words}"
        spans.append((start, len(text)))
    turn_map = TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=WHEN,
        time_precision="turn",
        recording_start=WHEN,
        recording_link="",
        topic=topic,
        participants=tuple(Participant(n, e, "") for n, e in participants),
        turns=tuple(
            Turn(i + 1, speaker, ref, None, None, None, start, end, "", None)
            for i, ((speaker, ref, _w), (start, end)) in enumerate(zip(turns, spans, strict=True))
        ),
        low_confidence=(),
        confidence_available=False,
    )
    meta = ItemMeta(
        item_id="m1", address=ADDRESS, item_type="meeting_transcript", item_time=WHEN, title=title
    )
    return DiscussionItem(meta=meta, title=title, text=text, turn_map=turn_map, metadata={"k": "v"})


def _meeting(**kw: Any) -> DiscussionItem:
    return _item(
        [("Ana Ruiz", "ana@acme.com"), ("Ben Ode", "ben@acme.com")],
        [("Ana Ruiz", 0, "We ship on Friday"), ("Ben Ode", 1, "Agreed"), ("Ana Ruiz", 0, "Done")],
        **kw,
    )


def test_an_email_entry_drops_the_persons_turns_and_counts_them() -> None:
    item = _meeting()
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA)]).apply(item, held=False)
    assert r.dropped == 2
    assert r.kept_for_holds == 0
    assert r.entries == ("sx_1",)
    assert r.by_entry == {"sx_1": (2, 0)}
    assert r.erasures == {"sx_1": ("er_sx_1", "T-1")}
    assert "We ship on Friday" not in r.item.text
    assert r.item.text.count(PLACEHOLDER) == 2
    assert "Ben Ode: Agreed" in r.item.text
    assert [p.email for p in r.item.turn_map.participants] == ["ben@acme.com"]
    assert r.item.metadata == item.metadata


def test_the_text_is_the_renderers_over_the_matched_turns() -> None:
    item = _meeting()
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA)]).apply(item, held=False)
    m = sm.match_turn_map(ANA, item.turn_map, item.text, selected=None)
    expected = remove_turns(
        item.text,
        item.turn_map,
        item.title,
        turn_ids=m.turn_ids,
        participants=m.participants,
        retitle_at=None,
    )
    assert (r.item.text, r.item.turn_map, r.item.title) == (
        expected.text,
        expected.turn_map,
        expected.title,
    )


def test_a_held_write_is_unchanged_and_counts_the_kept_turns() -> None:
    item = _meeting()
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA)]).apply(item, held=True)
    assert r.item is item
    assert (r.dropped, r.kept_for_holds) == (0, 2)
    assert r.by_entry == {"sx_1": (0, 2)}


def test_a_name_another_persons_email_holds_is_kept() -> None:
    item = _item([("Ana Ruiz", "other@acme.com")], [("Ana Ruiz", 0, "Hello")])
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", _person(names=("Ana Ruiz",)))]).apply(
        item, held=False
    )
    assert r.item is item
    assert r.entries == ()


def test_no_match_answers_the_same_object() -> None:
    item = _item([("Ben Ode", "ben@acme.com")], [("Ben Ode", 0, "Hello")])
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA)]).apply(item, held=False)
    assert r.item is item
    assert (r.dropped, r.entries) == (0, ())


def test_retitle_later_gives_a_later_meeting_a_neutral_title() -> None:
    item = _meeting(title="Interview: Ana Ruiz", topic="Ana Ruiz hiring")
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA, retitle_later=True)]).apply(
        item, held=False
    )
    assert r.item.title == "Meeting · 2026-10-02 15:00 UTC"
    assert r.item.turn_map.topic == ""
    assert r.item.metadata == item.metadata


def test_without_retitle_later_the_title_stays() -> None:
    item = _meeting(title="Interview: Ana Ruiz")
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA)]).apply(item, held=False)
    assert r.item.title == "Interview: Ana Ruiz"
    assert r.dropped == 2


def test_a_kept_title_stays_with_retitle_later() -> None:
    item = _meeting(title="Interview: Ana Ruiz")
    entry = _entry(
        "sx_1", ANA, retitle_later=True, kept_titles=frozenset({address_sha256(ADDRESS)})
    )
    r = suppression.Suppressor.of(ORG, [entry]).apply(item, held=False)
    assert r.item.title == "Interview: Ana Ruiz"


def test_two_entries_apply_in_creation_order() -> None:
    ben = _person(("ben@acme.com",))
    item = _meeting()
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA), _entry("sx_2", ben)]).apply(
        item, held=False
    )
    assert r.entries == ("sx_1", "sx_2")
    assert r.by_entry == {"sx_1": (2, 0), "sx_2": (1, 0)}
    assert r.item.text.count(PLACEHOLDER) == 3


def test_a_document_narrowed_to_one_label_keeps_the_other() -> None:
    item = _item(
        [("Ana Ruiz", "ana@acme.com"), ("Ana R.", "")],
        [("Ana Ruiz", 0, "We ship on Friday"), ("Ana R.", 1, "Ok")],
    )
    selected = {address_sha256(ADDRESS): frozenset({person_hash(ORG, "name", "Ana Ruiz")})}
    entry = _entry("sx_1", _person(("ana@acme.com",), ("Ana Ruiz", "Ana R.")), selected=selected)
    r = suppression.Suppressor.of(ORG, [entry]).apply(item, held=False)
    assert "Ana R.: Ok" in r.item.text
    assert "We ship on Friday" not in r.item.text


def test_a_document_deselected_entirely_is_unchanged() -> None:
    item = _meeting()
    entry = _entry("sx_1", ANA, selected={address_sha256(ADDRESS): frozenset()})
    r = suppression.Suppressor.of(ORG, [entry]).apply(item, held=False)
    assert r.item is item
    assert r.entries == ()


def test_a_thousand_entries_with_no_hit_never_call_the_matcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = suppression.match_turn_map

    def counting(person: Any, *a: Any, **kw: Any) -> Any:
        calls.append("m")
        return real(person, *a, **kw)

    monkeypatch.setattr(suppression, "match_turn_map", counting)
    entries = [_entry(f"sx_{i}", _person((f"p{i}@acme.com",))) for i in range(1000)]
    s = suppression.Suppressor.of(ORG, entries)
    s.apply(_item([("Ben Ode", "ben@acme.com")], [("Ben Ode", 0, "Hi")]), held=False)
    assert calls == []
    s = suppression.Suppressor.of(ORG, [*entries, _entry("sx_ana", ANA)])
    s.apply(_meeting(), held=False)
    assert calls == ["m"]


async def test_a_failed_read_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(org: str, namespace: str) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(suppression.speaker_entries, "active_entries", failing)
    monkeypatch.setattr(suppression.speaker_entries, "entry_ids", failing)
    with pytest.raises(suppression.SuppressionUnreadable):
        await suppression.suppressor(ORG, "eng")
    with pytest.raises(suppression.SuppressionUnreadable):
        await suppression.entry_ids(ORG, "eng")


async def test_after_write_audits_each_entry_and_waits_for_each_held_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import hold_waits

    audited: list[dict[str, Any]] = []
    waits: list[dict[str, Any]] = []

    async def emit_many(event: str, **kw: Any) -> None:
        audited.extend({"event": event, **s} for s in kw["subjects"])

    async def record_waits(*a: Any, **kw: Any) -> None:
        waits.append({"args": a, **kw})

    monkeypatch.setattr(suppression.audit, "emit_many", emit_many)
    monkeypatch.setattr(hold_waits, "record_waits", record_waits)
    ben = _person(("ben@acme.com",))
    s = suppression.Suppressor.of(ORG, [_entry("sx_1", ANA), _entry("sx_2", ben)])
    dropped = s.apply(_meeting(), held=False)
    await suppression.after_write(
        ORG,
        "eng",
        ADDRESS,
        dropped,
        hold_ids=(),
        source_name="zoom",
        source_id="src-1",
        actor="system:sync",
    )
    assert [(a["entry_id"], a["turns"]) for a in audited] == [("sx_1", 2), ("sx_2", 1)]
    assert {a["event"] for a in audited} == {suppression.SUPPRESSED_EVENT}
    assert waits == []

    audited.clear()
    held = s.apply(_meeting(), held=True)
    await suppression.after_write(
        ORG,
        "eng",
        ADDRESS,
        held,
        hold_ids=(7,),
        source_name="zoom",
        source_id="src-1",
        actor="system:sync",
    )
    assert audited == []
    assert [w["suppression_entry"] for w in waits] == ["sx_1", "sx_2"]
    assert waits[0]["source_names"] == {ADDRESS: "zoom"}
    assert waits[0]["turns"] == {ADDRESS: 2}
    assert waits[0]["args"][4] == {ADDRESS: (7,)}
    assert all(w["reopen_done"] for w in waits)


async def test_a_held_silent_attendee_and_a_held_title_each_get_a_wait_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold keeps a person who only attended, and a title that names a person who never
    spoke: the release must find a wait row for each, so it counts no turn but is written."""
    from server.erasure.app import hold_waits

    waits: list[dict[str, Any]] = []

    async def record_waits(*a: Any, **kw: Any) -> None:
        waits.append(kw)

    monkeypatch.setattr(hold_waits, "record_waits", record_waits)
    cy = _person(("cy@acme.com",), ("Cy Dee",))
    dee = _person(names=("Dee Ko",))
    item = _item(
        [("Ben Ode", "ben@acme.com"), ("Cy Dee", "cy@acme.com")],
        [("Ben Ode", 0, "Agreed")],
        title="Interview: Dee Ko",
    )
    s = suppression.Suppressor.of(
        ORG, [_entry("sx_cy", cy), _entry("sx_dee", dee, retitle_later=True)]
    )
    held = s.apply(item, held=True)
    assert held.item is item
    assert held.by_entry == {"sx_cy": (0, 0), "sx_dee": (0, 0)}
    await suppression.record_held(ORG, "eng", ADDRESS, held, hold_ids=(7,), source_name="zoom")
    assert [(w["suppression_entry"], w["turns"]) for w in waits] == [
        ("sx_cy", {ADDRESS: 0}),
        ("sx_dee", {ADDRESS: 0}),
    ]
