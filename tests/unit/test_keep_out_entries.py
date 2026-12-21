"""A keep-out entry holding a person's upstream ids: its person's turns are kept out of a
chat by the member id the map stores, an entry limited to some documents applies at them
alone, the audit rows name the entry, the source and a fixed reason and never the person,
and a namespace holding more entries than `erasure_keep_out_max_entries` reads as
unreadable."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, get_args

import pytest

from server.core import settings_overrides
from server.core.errors import ValidationError
from server.erasure.api.models_speaker import MatchBasis
from server.erasure.app import speaker_entries
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import suppression
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.discussion import (
    UID_KINDS,
    DiscussionItem,
    ItemMeta,
    Participant,
    Turn,
    TurnMap,
)
from server.settings import KEEP_OUT_MAX_SETTING

ORG = "o"
NS = "eng"
THREAD = "slack://acme/C01/1700000000.000100"
WHEN = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
ANA_UID = person_hash(ORG, "uid", "slack:U02ANA")


@pytest.fixture(autouse=True)
def _no_speaker_suppressions() -> Iterator[None]:
    """The real entry reads: some tests here read them (conftest's fixture fakes them)."""
    yield


def _person(*uids: str) -> sm.HashedPerson:
    return sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset(), uids=frozenset(uids))


def _entry(
    entry_id: str,
    person: sm.HashedPerson,
    *,
    limited: bool = False,
    added: frozenset[str] = frozenset(),
    units: frozenset[str] = frozenset(),
) -> sm.SuppressionEntry:
    return sm.SuppressionEntry(
        entry_id=entry_id,
        erasure_id=f"er_{entry_id}",
        reference="",
        person=person,
        retitle_later=False,
        retitled=frozenset(),
        selected={},
        kept_titles=frozenset(),
        decision_reach=None,
        include_naming_decisions=None,
        state="active",
        added=added,
        units=units,
        limited=limited,
    )


def _thread(*, store_kind: str = "slack", address: str = THREAD) -> DiscussionItem:
    """A chat thread of Ana (member U02ANA, no email) and Ben, as the Slack render maps
    it: each member's store id under its source kind."""
    said = [("Ana", 0, "We ship on Friday"), ("Ben", 1, "Agreed"), ("Ana", 0, "Done")]
    text, spans = "", []
    for speaker, _ref, words in said:
        text += ("\n\n" if text else "") + f"{speaker}: {words}"
        spans.append((len(text) - len(f"{speaker}: {words}"), len(text)))
    turn_map = TurnMap(
        kind="chat",
        item_type="slack_thread",
        item_time=WHEN,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(
            Participant("Ana", "", "U02ANA", store_kind=store_kind),
            Participant("Ben", "", "U03BEN", store_kind=store_kind),
        ),
        turns=tuple(
            Turn(i + 1, s, ref, None, None, WHEN, start, end, "", None)
            for i, ((s, ref, _w), (start, end)) in enumerate(zip(said, spans, strict=True))
        ),
        low_confidence=(),
        confidence_available=False,
    )
    meta = ItemMeta("t1", address, "slack_thread", WHEN, "#eng")
    return DiscussionItem(meta, "#eng", text, turn_map, {})


def test_a_thread_keys_each_member_by_its_upstream_id() -> None:
    keys = _thread().turn_map.speaker_keys()
    assert {"uid:slack:U02ANA", "uid:slack:U03BEN"} <= set(keys)
    assert "slack" in UID_KINDS
    # Without the kind a builder sets, or under a kind no builder keys (not one of
    # UID_KINDS), a store id is no upstream id: no key, and no match.
    for kind in ("", "zoom"):
        item = _thread(store_kind=kind)
        assert not any(k.startswith("uid:") for k in item.turn_map.speaker_keys())
        assert {p.upstream_id for p in item.turn_map.participants} == {""}
    zoom = _person(person_hash(ORG, "uid", "zoom:U02ANA"))
    s = suppression.Suppressor.of(ORG, [_entry("sx_1", zoom)])
    assert s.apply(_thread(store_kind="zoom"), held=False).dropped == 0


def test_an_entry_of_upstream_ids_alone_keeps_the_persons_turns_out() -> None:
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", _person(ANA_UID))]).apply(
        _thread(), held=False
    )
    assert (r.dropped, r.entries) == (2, ("sx_1",))
    assert "We ship on Friday" not in r.item.text and "Ben: Agreed" in r.item.text
    assert [p.store_id for p in r.item.turn_map.participants] == ["U03BEN"]


def test_an_upstream_id_of_another_source_kind_keeps_nothing_out() -> None:
    other = _person(person_hash(ORG, "uid", "github:U02ANA"))
    item = _thread()
    r = suppression.Suppressor.of(ORG, [_entry("sx_1", other)]).apply(item, held=False)
    assert r.item is item and r.dropped == 0


def test_the_upstream_id_matches_with_the_case_the_store_wrote() -> None:
    lower = _person(person_hash(ORG, "uid", "slack:u02ana"))
    assert suppression.Suppressor.of(ORG, [_entry("sx_1", lower)]).hits(_thread()) == ()


def test_a_limited_entry_applies_only_at_the_documents_it_names() -> None:
    elsewhere = "slack://acme/C01/1700000999.000100"
    at_unit = _entry(
        "sx_1", _person(ANA_UID), limited=True, units=frozenset({address_sha256(THREAD)})
    )
    at_added = _entry(
        "sx_2", _person(ANA_UID), limited=True, added=frozenset({address_sha256(THREAD)})
    )
    everywhere = _entry("sx_3", _person(ANA_UID))
    s = suppression.Suppressor.of(ORG, [at_unit, at_added, everywhere])
    assert [e.entry_id for e in s.hits(_thread())] == ["sx_1", "sx_2", "sx_3"]
    assert [e.entry_id for e in s.hits(_thread(address=elsewhere))] == ["sx_3"]
    assert [e.entry_id for e in s.named_by(["uid:slack:U02ANA"], elsewhere)] == ["sx_3"]


def test_named_by_answers_the_entries_one_key_names_in_creation_order() -> None:
    ben = person_hash(ORG, "uid", "slack:U03BEN")
    s = suppression.Suppressor.of(
        ORG, [_entry("sx_1", _person(ben)), _entry("sx_2", _person(ANA_UID, ben))]
    )
    assert [e.entry_id for e in s.named_by(["uid:slack:U03BEN"], THREAD)] == ["sx_1", "sx_2"]
    assert [e.entry_id for e in s.named_by(["uid:slack:U02ANA", ""], THREAD)] == ["sx_2"]
    assert s.named_by(["uid:slack:U09EVE"], THREAD) == ()


def test_every_basis_a_match_answers_is_a_wire_match_basis() -> None:
    assert get_args(MatchBasis) == (*sm.STRONG_BASES, "name_only")


# ---- audit rows ----


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def emit_many(event: str, **kw: Any) -> None:
        rows.extend({"event": event, "actor": kw["actor"], **s} for s in kw["subjects"])

    monkeypatch.setattr(suppression.audit, "emit_many", emit_many)
    return rows


async def test_a_dropped_turn_is_audited_with_the_source_and_the_reason(
    audited: list[dict[str, Any]],
) -> None:
    s = suppression.Suppressor.of(ORG, [_entry("sx_1", _person(ANA_UID))])
    result = s.apply(_thread(), held=False)
    await suppression.audit_dropped(
        ORG, NS, THREAD, result, actor="process:sync", source_id="src-1"
    )
    assert audited == [
        {
            "event": suppression.SUPPRESSED_EVENT,
            "actor": "process:sync",
            "entry_id": "sx_1",
            "erasure_id": "er_sx_1",
            "address_sha256": address_sha256(THREAD),
            "turns": 2,
            "comments": 0,
            "source_id": "src-1",
            "reason": "excluded: person",
        }
    ]
    assert ANA_UID not in json.dumps(audited) and "U02ANA" not in json.dumps(audited)


async def test_kept_rows_are_audited_once_per_entry_change_and_kind(
    audited: list[dict[str, Any]],
) -> None:
    pr, issue = "https://github.com/acme/app/pull/7", "https://github.com/acme/app/issues/8"
    entry = _entry("sx_1", _person(ANA_UID))
    kept = suppression.KeptRows()
    kept.add([entry], pr, "item")
    kept.add([entry], pr, "review_comment")
    kept.add([entry], pr, "review_comment")
    kept.add([entry], issue, "item")
    await suppression.audit_rows(ORG, NS, kept, actor="worker:x", source_id="repo-1")
    assert sorted((a["address_sha256"], a["kind"], a["comments"], a["turns"]) for a in audited) == (
        sorted(
            [
                (address_sha256(pr), "item", 1, 0),
                (address_sha256(pr), "review_comment", 2, 0),
                (address_sha256(issue), "item", 1, 0),
            ]
        )
    )
    assert {a["reason"] for a in audited} == {"excluded: person"}
    assert {a["source_id"] for a in audited} == {"repo-1"}
    audited.clear()
    await suppression.audit_rows(ORG, NS, suppression.KeptRows(), actor="worker:x", source_id="")
    assert audited == []


# ---- the namespace's read, bounded by the setting ----


def _row(i: int, **over: Any) -> dict[str, Any]:
    return {
        "entry_id": f"sx_{i}",
        "erasure_id": f"er_{i}",
        "email_sha256": [],
        "slack_id_sha256": [],
        "name_sha256": [],
        "title_token_sha256": [],
        **over,
    }


def test_an_entry_decodes_its_upstream_ids_documents_and_forms() -> None:
    added, unit = address_sha256("gdrive://acme/f/1"), address_sha256(THREAD)
    row = _row(
        1,
        uid_sha256=[ANA_UID],
        added_sha256=[added],
        form_sha256=["f" * 64],
        unit_sha256=[unit],
        limited=1,
    )
    e = speaker_entries.decode(ORG, row)
    assert (e.person.uids, e.added, e.forms, e.units, e.limited) == (
        frozenset({ANA_UID}),
        frozenset({added}),
        frozenset({"f" * 64}),
        frozenset({unit}),
        True,
    )
    # A row an earlier release wrote, without the columns, applies everywhere.
    old = speaker_entries.decode(ORG, _row(2))
    assert (old.person.uids, old.added, old.limited) == (frozenset(), frozenset(), False)
    with pytest.raises(ValueError):
        speaker_entries.decode(ORG, _row(3, added_sha256="not-a-list"))


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The store's rows of the namespace, the bound at its minimum, and the limits read."""
    state: dict[str, Any] = {"rows": [], "limits": []}

    async def active_entries(org: str, ns: str, *, limit: int, ch: Any = None) -> list[Any]:
        state["limits"].append(limit)
        return state["rows"][:limit]

    async def entry_ids(org: str, ns: str, *, limit: int, ch: Any = None) -> list[str]:
        state["limits"].append(limit)
        return [r["entry_id"] for r in state["rows"][:limit]]

    monkeypatch.setattr(speaker_entries.store, "active_entries", active_entries)
    monkeypatch.setattr(speaker_entries.store, "entry_ids", entry_ids)
    monkeypatch.setattr(speaker_entries.settings, KEEP_OUT_MAX_SETTING, 1_000)
    return state


async def test_a_namespace_at_the_bound_reads_every_entry(stored: dict[str, Any]) -> None:
    stored["rows"] = [_row(i) for i in range(1_000)]
    s = await suppression.suppressor(ORG, NS)
    assert len(s.entries) == 1_000
    assert len(await suppression.entry_ids(ORG, NS)) == 1_000
    # One row past the bound is asked for, so a longer list is seen.
    assert stored["limits"] == [1_001, 1_001]


async def test_a_namespace_past_the_bound_is_unreadable(stored: dict[str, Any]) -> None:
    stored["rows"] = [_row(i) for i in range(1_001)]
    with pytest.raises(suppression.SuppressionUnreadable) as e:
        await suppression.suppressor(ORG, NS)
    assert KEEP_OUT_MAX_SETTING in str(e.value.__cause__)
    with pytest.raises(suppression.SuppressionUnreadable):
        await suppression.entry_ids(ORG, NS)


@pytest.mark.parametrize(
    ("value", "ok"), [(999, False), (1_000, True), (50_000, True), (50_001, False)]
)
def test_the_bound_is_checked_at_save(value: int, ok: bool) -> None:
    if ok:
        assert settings_overrides.check_field(KEEP_OUT_MAX_SETTING, value) == value
    else:
        with pytest.raises(ValidationError, match=KEEP_OUT_MAX_SETTING):
            settings_overrides.check_field(KEEP_OUT_MAX_SETTING, value)


def test_the_gate_migration_is_the_file_that_adds_the_columns() -> None:
    """A renumbered migration fails here, not silently in the setting's fleet gate."""
    from server.core.paths import MIGRATIONS_DIR
    from server.erasure.domain.keep_out import KEEP_OUT_UIDS_MIGRATION

    sql = MIGRATIONS_DIR / f"{KEEP_OUT_UIDS_MIGRATION:03d}_keep_out_upstream_ids.sql"
    assert "uid_sha256" in sql.read_text()
