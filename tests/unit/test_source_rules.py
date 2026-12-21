"""A source's exclusion rules: a typed value parsed into the keys the sync and governance
compare (and every refusal), the occurrence window across daylight-saving changes, a
Slack thread link into its thread's key, a stored row decoded only when its keys are the
value's, a rule matched against what an item says of itself, the field rules (author,
label, container, path, length) and what a fetch and a write add for them, the profile
rows of the rules table, which no reader takes for a rule, and the kinds the dashboard
offers."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.app.source_rules import decoded
from server.knowledge.domain import source_rules as sr
from server.knowledge.domain.discussion import ItemMeta, Participant, Turn, TurnMap, speaker_key
from server.knowledge.domain.source_profile import PROFILE_RULE_KINDS
from server.knowledge.domain.source_rules import (
    Rule,
    RuleSet,
    RulesUnreadable,
    TurnHeader,
    decode_rule,
    default_stored_item_meta,
    occurrence_window,
    parse_rule,
    thread_value,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_rules as store
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)


def _rule(source_kind: str, kind: str, value: dict[str, str], rule_id: str = "r_1") -> Rule:
    k, stored, keys = parse_rule(source_kind, kind, value, "")
    return Rule(rule_id, k, stored, keys, "", "", NOW)


def _meta(**over: Any) -> ItemMeta:
    fields: dict[str, Any] = {
        "item_id": "i1",
        "address": "https://x/i1",
        "item_type": "meeting_transcript",
        "item_time": NOW,
        "title": "",
    }
    return ItemMeta(**(fields | over))


def test_the_migration_constant_names_the_tables_file() -> None:
    names = [p.name for p in (ROOT / "schemas/migrations").glob("*_knowledge_source_rules.sql")]
    assert names == [f"{sr.SOURCE_RULES_MIGRATION:03d}_knowledge_source_rules.sql"]


# ---- parse_rule ----


def test_each_kind_parses_into_its_keys() -> None:
    assert parse_rule("gdrive", "title_contains", {"text": " Salary "}, "") == (
        "title_contains",
        {"text": "Salary"},
        ("t:salary",),
    )
    _, _, keys = parse_rule("recording", "participant", {"email": "Ana@Acme.com"}, "")
    assert keys == (speaker_key("email", "Ana@Acme.com"),)
    _, _, keys = parse_rule("recording", "participant", {"speaker_name": "Ben  Ito"}, "")
    assert keys == (speaker_key("name", "Ben  Ito"),)
    assert parse_rule("recording", "meeting", {"meeting_id": "845 1234 5678"}, "") == (
        "meeting",
        {"meeting_id": "84512345678"},
        ("m:84512345678",),
    )
    _, stored, keys = parse_rule(
        "recording",
        "occurrence",
        {"meeting_id": "84512345678", "date": "2026-12-20", "timezone": "America/Los_Angeles"},
        "",
    )
    assert stored["timezone"] == "America/Los_Angeles"
    assert keys == ("o:84512345678:2026-12-20T08:00:00Z:2026-12-21T08:00:00Z",)
    assert parse_rule("notion", "document", {"address": "https://n/p1"}, "")[2] == (
        "a:https://n/p1",
    )


@pytest.mark.parametrize(
    ("source_kind", "kind", "value", "note", "reason"),
    [
        ("web", "title_contains", {"text": "abc"}, "", "kind_not_ready"),
        ("slack", "meeting", {"meeting_id": "12345678901"}, "", "rule_kind"),
        ("notion", "participant", {"email": "a@b.c"}, "", "rule_kind"),
        ("recording", "thread", {"permalink": "x"}, "", "rule_kind"),
        ("recording", "nope", {"text": "abc"}, "", "rule_kind"),
        ("gdrive", "title_contains", {"text": "abc"}, "x" * 201, "note_long"),
        ("gdrive", "title_contains", {"text": "ab"}, "", "title_short"),
        ("gdrive", "title_contains", {"text": "a" * 65}, "", "title_long"),
        ("gdrive", "title_contains", {"text": ""}, "", "value"),
        ("gdrive", "title_contains", {"title": "abc"}, "", "value"),
        ("recording", "participant", {"email": "a@b.c", "speaker_name": "Ana"}, "", "value"),
        ("recording", "participant", {"email": "not-an-email"}, "", "value"),
        ("recording", "meeting", {"meeting_id": "12345"}, "", "meeting_id"),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "2026-12-20"},
            "",
            "timezone_required",
        ),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "20/12/2026", "timezone": "UTC"},
            "",
            "date",
        ),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "2026-02-30", "timezone": "UTC"},
            "",
            "date",
        ),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "2026-12-20", "timezone": "Mars/Base"},
            "",
            "timezone",
        ),
    ],
)
def test_every_refusal_names_its_reason(
    source_kind: str, kind: str, value: dict[str, str], note: str, reason: str
) -> None:
    with pytest.raises(BadConfigError) as e:
        parse_rule(source_kind, kind, value, note)
    assert e.value.to_detail()["reason"] == reason


def test_titles_compare_through_the_one_normalizer() -> None:
    rule = _rule("gdrive", "title_contains", {"text": "Strasse"})
    rules = RuleSet((rule,), kind="gdrive")
    assert rules.excludes(_meta(item_type="other_document", title="Hauptstraße 4")) == "r_1"
    brackets = _rule("gdrive", "title_contains", {"text": "[privileged]"})
    full_width = _meta(item_type="other_document", title="Board ［privileged］")
    assert RuleSet((brackets,), kind="gdrive").excludes(full_width) == "r_1"


# ---- occurrence_window ----


def test_an_occurrence_window_is_the_local_day_in_utc() -> None:
    start, end = occurrence_window("2026-12-20", "America/Los_Angeles")
    assert (start, end) == (
        datetime(2026, 12, 20, 8, tzinfo=UTC),
        datetime(2026, 12, 21, 8, tzinfo=UTC),
    )
    # The 18:00 instance in Los Angeles is inside its day.
    assert start <= datetime(2026, 12, 21, 2, tzinfo=UTC) < end


def test_an_occurrence_window_spans_23_or_25_hours_across_a_dst_change() -> None:
    spring = occurrence_window("2026-03-29", "Europe/Berlin")
    autumn = occurrence_window("2026-10-25", "Europe/Berlin")
    assert spring[1] - spring[0] == timedelta(hours=23)
    assert autumn[1] - autumn[0] == timedelta(hours=25)


# ---- thread_value ----


@pytest.mark.parametrize(
    ("value", "key"),
    [
        (
            {"permalink": "https://acme.slack.com/archives/C0123ABCD/p1701234567123456"},
            ("C0123ABCD", "1701234567.123456"),
        ),
        (
            {
                "permalink": "https://acme.slack.com/archives/C0123ABCD/p1701239999000100"
                "?thread_ts=1701234567.123456&cid=C0123ABCD"
            },
            ("C0123ABCD", "1701234567.123456"),
        ),
        (
            {"permalink": "https://acme.enterprise.slack.com/archives/C0123ABCD/p1701234567123456"},
            ("C0123ABCD", "1701234567.123456"),
        ),
        (
            {"channel_id": "c0123abcd", "thread_ts": "1701234567.123456"},
            ("C0123ABCD", "1701234567.123456"),
        ),
    ],
)
def test_a_thread_link_or_typed_form_names_its_thread(
    value: dict[str, str], key: tuple[str, str]
) -> None:
    assert thread_value(value) == {"channel_id": key[0], "thread_ts": key[1]}


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ({"permalink": "https://acme.slack.com/archives/G0123ABCD/p1701234567123456"}, "permalink"),
        ({"permalink": "https://acme.slack.com/archives/D0123ABCD/p1701234567123456"}, "permalink"),
        ({"permalink": "https://acme.slack.com/archives/C0123ABCD"}, "permalink"),
        ({"permalink": "https://example.com/archives/C0123ABCD/p1701234567123456"}, "permalink"),
        ({"channel_id": "C0123ABCD", "thread_ts": "1701234567"}, "value"),
    ],
)
def test_a_link_that_names_no_public_thread_is_refused(value: dict[str, str], reason: str) -> None:
    with pytest.raises(BadConfigError) as e:
        thread_value(value)
    assert e.value.to_detail()["reason"] == reason


# ---- decode_rule ----


def _row(kind: str, value: dict[str, str], keys: list[str], **over: Any) -> dict[str, Any]:
    return {
        "rule_id": "r_4",
        "kind": kind,
        "value": json.dumps(value),
        "match_keys": keys,
        "note": "",
        "created_by": "human:ana@acme.com",
        "created_at": NOW.replace(tzinfo=None),
        **over,
    }


def test_a_stored_row_decodes_when_its_keys_are_its_values() -> None:
    rule = decode_rule(
        _row("title_contains", {"text": "Salary"}, ["t:salary"]), source_kind="gdrive"
    )
    assert (rule.rule_id, rule.match_keys, rule.created_at) == ("r_4", ("t:salary",), NOW)


_OCCURRENCE = {"meeting_id": "84512345678", "date": "2026-12-20", "timezone": "Europe/Berlin"}


def test_an_occurrence_row_decodes_whatever_window_its_key_holds() -> None:
    """The key's window comes from the time-zone database, which an update can move; the
    rule still reads, under this build's keys, and matches on its value."""
    shifted = "o:84512345678:2026-12-19T22:00:00Z:2026-12-20T22:00:00Z"
    rule = decode_rule(_row("occurrence", _OCCURRENCE, [shifted]), source_kind="recording")
    assert rule.match_keys == ("o:84512345678:2026-12-19T23:00:00Z:2026-12-20T23:00:00Z",)
    ruleset = RuleSet((rule,), kind="recording")
    at = datetime(2026, 12, 20, 22, 30, tzinfo=UTC)  # 23:30 in Berlin, past the key's window
    assert ruleset.excludes(_meta(meeting_id="84512345678", starts_at=at)) == "r_4"


@pytest.mark.parametrize(
    "row",
    [
        _row("title_contains", {"text": "Salary"}, ["t:other"]),  # keys not the value's
        _row("occurrence", _OCCURRENCE, ["o:84599999999:x:y"]),  # another meeting's key
        _row("occurrence", _OCCURRENCE, ["o:84512345678:x:y", "m:84512345678"]),  # two keys
        _row("future_kind", {"x": "y"}, ["x:y"]),  # a kind this build does not read
        {**_row("title_contains", {"text": "Salary"}, ["t:salary"]), "value": "not json"},
        _row("title_contains", {"text": "Salary"}, ["t:salary"], created_at="yesterday"),
        {"rule_id": "r_4"},
    ],
)
def test_a_row_this_build_cannot_read_is_unreadable_never_no_rule(row: dict[str, Any]) -> None:
    with pytest.raises(RulesUnreadable):
        decode_rule(row, source_kind="recording")


# ---- profile rows ----

SID = "11111111-2222-4333-8444-555555555555"
DECKS = KnowledgeSource(org="o", namespace="n", name="decks", kind="gdrive", source_id=SID)


def _stored(rule_id: str, kind: str, value: dict[str, str], keys: list[str], v: int) -> Any:
    return _row(kind, value, keys, rule_id=rule_id, source_id=SID, version=v)


def test_decoded_skips_profile_rows() -> None:
    """A profile row is neither a rule nor unreadable, and adds no version a caller
    compares."""
    rows = [_stored("r_1", "title_contains", {"text": "Salary"}, ["t:salary"], 10)]
    rows += [
        _stored(f"p_{kind}_a", kind, {"pattern": "ACME-[0-9]+"}, [], 20 + n)
        for n, kind in enumerate(PROFILE_RULE_KINDS)
    ]
    rules, bad = decoded(DECKS, rows)
    assert [r.rule_id for r in rules.rules] == ["r_1"]
    assert rules.versions == (("r_1", 10),)
    assert bad == []


def test_decoded_still_refuses_an_unknown_kind() -> None:
    rows = [
        _stored("r_1", "title_contains", {"text": "Salary"}, ["t:salary"], 10),
        _stored("r_2", "future_kind", {"x": "y"}, ["x:y"], 11),
    ]
    rules, bad = decoded(DECKS, rows)
    assert [r.rule_id for r in rules.rules] == ["r_1"]
    assert bad == ["r_2"]


@pytest.mark.source_controls  # the real statements, not the unit stubs
async def test_every_exclusion_reader_skips_profile_kinds() -> None:
    """The filter is in the statement, so profile rows use up no read limit; the read
    that blanks a removed source's rows takes them too."""
    ch = RecordingCH(strict=False)
    await store.read_active("o", "n", ["decks"], ch=ch)
    await store.active_rule_ids("o", [("n", "decks")], ch=ch)
    await store.rules_version("o", "n", "decks", ch=ch)
    await store.ruled_sources(ch=ch)
    await store.read_active("o", "n", ["decks"], with_profile=True, ch=ch)
    *readers, blanking = ch.calls
    for call in readers:
        assert "kind NOT IN {profile_kinds:Array(String)}" in call.sql, call.sql
        assert call.params["profile_kinds"] == list(PROFILE_RULE_KINDS)
    assert "profile_kinds" not in blanking.sql and "profile_kinds" not in blanking.params


# ---- matching ----


def test_the_first_rule_by_number_excludes() -> None:
    a = _rule("gdrive", "title_contains", {"text": "salary"}, "r_2")
    b = _rule("gdrive", "title_contains", {"text": "review"}, "r_5")
    meta = _meta(item_type="other_document", title="Salary review")
    assert RuleSet((a, b), kind="gdrive").excludes(meta) == "r_2"


def test_a_recording_title_rule_reads_the_topic_alone() -> None:
    rule = _rule("recording", "title_contains", {"text": "1:1"})
    rules = RuleSet((rule,), kind="recording")
    listed = _meta(title="Meeting 123456789 2026-11-04 11:15 UTC")
    assert rules.match(rule, listed) is None
    assert rules.why_unchecked(rule, listed) == "no_topic"
    assert rules.match(rule, _meta(title=listed.title, topic="Board sync")) is None
    assert rules.why_unchecked(rule, _meta(topic="Board sync")) == ""
    hit = rules.match(rule, _meta(title=listed.title, topic="Weekly 1:1"))
    assert hit is not None and hit.field == "topic"
    for text in ("utc", "meeting", "2026-11-04", "23456"):
        r = _rule("recording", "title_contains", {"text": text})
        assert (
            RuleSet((r,), kind="recording").match(r, _meta(title=listed.title, topic="Board sync"))
            is None
        )
    retitled = _meta(title="Meeting · 2026-11-04 11:15 UTC")
    assert rules.match(rule, retitled) is None and rules.why_unchecked(rule, retitled) == "no_topic"
    # A Drive title rule reads the title.
    drive = _rule("gdrive", "title_contains", {"text": "1:1"})
    hit = RuleSet((drive,), kind="gdrive").match(drive, _meta(title="Weekly 1:1"))
    assert hit is not None and hit.field == "title"


def test_a_participant_rule_needs_participant_data_of_its_identifier() -> None:
    email = _rule("recording", "participant", {"email": "ana@acme.com"})
    rules = RuleSet((email,), kind="recording")
    assert rules.why_unchecked(email, _meta()) == "no_participant_data"
    known = _meta(participants_known=True, participant_names=("Ana",))
    assert rules.why_unchecked(email, known) == "no_participant_emails"
    with_email = _meta(participants_known=True, participant_emails=("ANA@acme.com",))
    hit = rules.match(email, with_email)
    assert hit is not None and hit.field == "participant"
    # An other_document is never unchecked: it has no participants to read.
    assert rules.unchecked(_meta(item_type="other_document")) == ()


def test_a_channel_day_is_judged_by_item_rules_only() -> None:
    person = _rule("recording", "participant", {"email": "ana@acme.com"})
    title = _rule("gdrive", "title_contains", {"text": "general"}, "r_2")
    document = _rule("gdrive", "document", {"address": "slack://T1/C1/2026-12-01"}, "r_3")
    day = _meta(
        item_type="slack_channel_day",
        address="slack://T1/C1/2026-12-01",
        title="#general 2026-12-01",
        participants_known=True,
        participant_emails=("ana@acme.com",),
        item_rules_only=True,
    )
    rules = RuleSet((person, title, document))
    assert rules.match(person, day) is None and rules.match(title, day) is None
    assert rules.unchecked(day) == ()
    assert rules.excludes(day) == "r_3"
    whole = _meta(
        item_type="slack_thread", participants_known=True, participant_emails=("ana@acme.com",)
    )
    assert rules.match(person, whole) is not None


def test_participant_keys_are_speaker_keys() -> None:
    for field, ident, kind in (
        ("email", "Ana@Acme.com", "email"),
        ("slack_user_id", "U0ABC", "slack_id"),
        ("speaker_name", "Ben Ito", "name"),
    ):
        _, _, keys = parse_rule("recording", "participant", {field: ident}, "")
        assert keys == (speaker_key(kind, ident),)  # type: ignore[arg-type]
        assert keys[0].startswith(f"{kind}:")


# ---- stored items as their rules read them ----


def test_a_stored_item_reads_its_topic_and_participants_from_the_turn_map_header() -> None:
    header = TurnHeader(
        topic="Weekly 1:1",
        participant_emails=("ana@acme.com",),
        speaker_keys=("email:ben@acme.com", "slack_id:u0abc", "name:carla"),
    )
    md = {
        "source_item_type": "meeting_transcript",
        "topic": "ignored",
        "source_meeting_id": "84512345678",
        "ingested_format": "transcript",
        "source_modified_at": NOW.isoformat(),
    }
    meta = default_stored_item_meta(uri="zoom://u1", title="t", metadata=md, header=header)
    assert meta.topic == "Weekly 1:1" and meta.meeting_id == "84512345678"
    assert meta.participant_emails == ("ana@acme.com", "ben@acme.com")
    assert (meta.participant_slack_ids, meta.participant_names) == (("u0abc",), ("carla",))
    assert meta.participants_known and meta.starts_at == NOW
    bare = default_stored_item_meta(
        uri="zoom://u2",
        title="Meeting 84512345678 2026-11-04 11:15 UTC",
        metadata={"source_item_type": "meeting_transcript", "topic": "ignored"},
        header=None,
    )
    assert bare.topic == "" and not bare.participants_known
    assert bare.meeting_id == "84512345678"
    assert (
        default_stored_item_meta(uri="u", title="Notes", metadata={}, header=None).meeting_id == ""
    )


def test_each_rule_row_is_its_tables_columns() -> None:
    """FINAL serves a rule's newest row whole: a column a builder leaves out lands its
    DEFAULT over the stored value (the added row, the removed row, and a note rewrite's
    row, which carries the version it is written at)."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import source_rules as store
    from tests.unit.schema_ddl import column_names

    sid = "11111111-2222-4333-8444-555555555555"
    src = KnowledgeSource(org="o", namespace="n", name="calls", kind="recording", source_id=sid)
    rule = Rule("r_1", "title_contains", {"text": "Salary"}, ("t:salary",), "", "", NOW)
    added = store.rule_row(src, rule, actor="ana", version=1)
    removed = store.removed_row(
        src, "r_1", "title_contains", created_by="ana", created_at=NOW, actor="ana", version=2
    )
    rewritten = {**store._stored("o", "n", {**added, "created_at": NOW}), "version": 3}
    schema = set(column_names("knowledge_source_rules", materialized=False))
    for row in (added, removed, rewritten):
        assert set(row) == schema, set(row) ^ schema


# ---- field rules ----

WIKI = {"label": "listing", "path_prefix": "listing", "min_length": "fetch"}


@pytest.fixture
def wiki(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `wiki` kind whose native spec takes label and path rules on its listing and a
    length rule at write, as a native kind declares them (`KindSpec.admission`)."""
    real = sr.kinds.spec

    def spec(kind: str) -> Any:
        return SimpleNamespace(admission=WIKI) if kind == "wiki" else real(kind)

    monkeypatch.setattr(sr.kinds, "spec", spec)


def test_the_rule_kinds_migration_names_its_file_and_holds_no_statement() -> None:
    files = list((ROOT / "schemas/migrations").glob("*_source_rule_kinds_gate.sql"))
    assert [p.name for p in files] == [f"{sr.RULE_KINDS_MIGRATION:03d}_source_rule_kinds_gate.sql"]
    lines = [ln for ln in files[0].read_text().splitlines() if ln.strip()]
    assert all(ln.startswith("--") for ln in lines)


@pytest.mark.usefixtures("wiki")
def test_each_field_kind_parses_into_its_key() -> None:
    assert parse_rule("slack", "author", {"author_id": " U0123ABCD "}, "") == (
        "author",
        {"author_id": "U0123ABCD"},
        ("u:u0123abcd",),
    )
    assert parse_rule("slack", "author", {"non_human": "true"}, "")[2] == (sr.BOT_AUTHOR,)
    assert parse_rule("slack", "container", {"container_id": "C0123ABCD"}, "")[1:] == (
        {"container_id": "C0123ABCD"},
        ("k:C0123ABCD",),
    )
    assert parse_rule("recording", "min_length", {"chars": "0500"}, "")[1:] == (
        {"chars": "500"},
        ("n:500",),
    )
    _, stored, keys = parse_rule("wiki", "label", {"label": "Security  Review"}, "")
    assert stored == {"label": "Security  Review"} and keys == ("l:security review",)
    assert parse_rule("wiki", "path_prefix", {"path": "eng//runbooks/"}, "")[1:] == (
        {"path": "/eng/runbooks"},
        ("p:/eng/runbooks",),
    )
    # The limits themselves are taken.
    for kind, value in (
        ("author", {"author_id": "a" * sr.ID_MAX}),
        ("container", {"container_id": "c" * sr.ID_MAX}),
        ("min_length", {"chars": str(sr.MIN_LENGTH_MAX)}),
        ("min_length", {"chars": "1"}),
    ):
        parse_rule("slack", kind, value, "")
    parse_rule("wiki", "label", {"label": "l" * sr.LABEL_MAX}, "")
    parse_rule("wiki", "path_prefix", {"path": "/" + "p" * (sr.PATH_MAX - 1)}, "")


@pytest.mark.usefixtures("wiki")
@pytest.mark.parametrize(
    ("source_kind", "kind", "value", "reason"),
    [
        ("recording", "author", {"author_id": "ana"}, "rule_kind"),
        ("slack", "label", {"label": "security"}, "rule_kind"),
        ("slack", "path_prefix", {"path": "/eng"}, "rule_kind"),
        ("gdrive", "container", {"container_id": "F1"}, "rule_kind"),
        ("slack", "author", {"author_id": "a" * (sr.ID_MAX + 1)}, "value"),
        ("slack", "author", {"author_id": "ana ito"}, "value"),
        ("slack", "author", {"author_id": "*bot"}, "value"),
        ("slack", "author", {"non_human": "yes"}, "value"),
        ("slack", "author", {"author_id": "U1", "non_human": "true"}, "value"),
        ("slack", "container", {"container_id": "c" * (sr.ID_MAX + 1)}, "value"),
        ("slack", "container", {"channel_id": "C1"}, "value"),
        ("slack", "min_length", {"chars": "0"}, "min_length"),
        ("slack", "min_length", {"chars": "abc"}, "min_length"),
        ("slack", "min_length", {"chars": "-5"}, "min_length"),
        ("slack", "min_length", {"chars": str(sr.MIN_LENGTH_MAX + 1)}, "min_length"),
        ("slack", "min_length", {"chars": "\u0661\u0662"}, "min_length"),
        ("wiki", "label", {"label": "l" * (sr.LABEL_MAX + 1)}, "label_long"),
        ("wiki", "path_prefix", {"path": "/" + "p" * sr.PATH_MAX}, "path_long"),
        # Bounded as stored, with the leading `/` it gains.
        ("wiki", "path_prefix", {"path": "p" * sr.PATH_MAX}, "path_long"),
        ("wiki", "label", {"label": "  "}, "value"),
    ],
)
def test_every_field_rule_refusal_names_its_reason(
    source_kind: str, kind: str, value: dict[str, str], reason: str
) -> None:
    with pytest.raises(BadConfigError) as e:
        parse_rule(source_kind, kind, value, "")
    assert e.value.to_detail()["reason"] == reason


def test_an_existing_kind_s_preview_form_is_unchanged() -> None:
    """A dry run made before the field kinds shipped hashes the same added rule."""
    form = json.dumps(sr.canonical("title_contains", {"text": "Salary"}), sort_keys=True)
    assert form == '{"kind": "title_contains", "value": {"text": "Salary"}}'


def test_the_kinds_each_source_kind_takes() -> None:
    assert sr.kinds_of("slack") == {"thread", "participant", "title_contains", "document"} | {
        "author",
        "container",
        "min_length",
    }
    assert sr.kinds_of("recording") - sr.KINDS_OF["recording"] == {"min_length"}
    assert sr.kinds_of("web") == frozenset()


def test_an_author_rule_compares_ids_without_case_and_a_bot_rule_any_bot() -> None:
    person = _rule("slack", "author", {"author_id": "U0123ABCD"})
    bot = _rule("slack", "author", {"non_human": "true"}, "r_2")
    rules = RuleSet((person, bot), kind="slack")
    thread = _meta(item_type="slack_thread", author_id="u0123abcd", author_non_human=False)
    hit = rules.match(person, thread)
    assert hit is not None and (hit.field, hit.text) == ("author", "u0123abcd")
    assert rules.match(bot, thread) is None
    assert rules.excludes(_meta(item_type="slack_thread", author_non_human=True)) == "r_2"
    long_id = "B" + "0" * sr.MATCHED_CHARS
    by_bot = rules.match(bot, _meta(author_id=long_id, author_non_human=True))
    assert by_bot is not None and by_bot.text == long_id[: sr.MATCHED_CHARS]
    other = _meta(item_type="slack_thread", author_id="U9", author_non_human=False)
    assert rules.excludes(other) is None
    unknown = _meta(item_type="slack_thread")
    assert rules.unchecked(unknown) == ("r_1", "r_2")
    assert rules.why_unchecked(person, unknown) == "no_author"
    # A channel-day's author is each message's, judged by its parts.
    day = _meta(item_type="slack_channel_day", author_id="U0123ABCD", item_rules_only=True)
    assert rules.match(person, day) is None and rules.unchecked(day) == ()


def test_a_channel_day_takes_part_kinds_by_its_parts_and_every_other_kind_whole() -> None:
    """Fails when the gate's match and the preview disagree on whether a kind judges a
    channel-day whole: both read PART_KINDS."""
    assert sr.PART_KINDS == {"participant", "title_contains", "author", "thread"}
    day = _meta(
        item_type="slack_channel_day",
        channel_id="C0123ABCD",
        thread_ts="1700000000.000100",
        first_line="salary review",
        participant_slack_ids=("U0123ABCD",),
        author_id="U0123ABCD",
        item_rules_only=True,
        fetched=True,
        chars=5,
    )
    rules = {
        "thread": _rule("slack", "thread", {"channel_id": "C0123ABCD", "thread_ts": day.thread_ts}),
        "participant": _rule("slack", "participant", {"slack_user_id": "U0123ABCD"}),
        "title_contains": _rule("slack", "title_contains", {"text": "salary"}),
        "author": _rule("slack", "author", {"author_id": "U0123ABCD"}),
        "container": _rule("slack", "container", {"container_id": "C0123ABCD"}),
        "min_length": _rule("slack", "min_length", {"chars": "10"}),
    }
    ruleset = RuleSet(tuple(rules.values()), kind="slack")
    judged_whole = {kind for kind, r in rules.items() if ruleset.match(r, day) is not None}
    assert judged_whole == set(rules) - sr.PART_KINDS


def test_a_container_rule_reads_a_chat_item_s_channel() -> None:
    rule = _rule("slack", "container", {"container_id": "C0123ABCD"})
    rules = RuleSet((rule,), kind="slack")
    assert rules.excludes(_meta(item_type="slack_thread", channel_id="C0123ABCD")) == "r_1"
    assert rules.excludes(_meta(item_type="slack_thread", channel_id="c0123abcd")) is None
    day = _meta(item_type="slack_channel_day", channel_id="C0123ABCD", item_rules_only=True)
    assert rules.excludes(day) == "r_1"
    assert rules.why_unchecked(rule, _meta(item_type="slack_thread")) == "no_container"


@pytest.mark.usefixtures("wiki")
def test_a_label_and_a_path_rule_match_what_the_item_says() -> None:
    label = _rule("wiki", "label", {"label": "Security"})
    path = _rule("wiki", "path_prefix", {"path": "/eng/runbooks"}, "r_2")
    rules = RuleSet((label, path), kind="wiki")
    page = _meta(item_type="other_document", labels=("public", "SECURITY"), path="/docs/a")
    hit = rules.match(label, page)
    assert hit is not None and (hit.field, hit.text) == ("label", "SECURITY")
    assert rules.match(path, page) is None
    for under in ("/eng/runbooks", "eng/runbooks/deploy.md", "/eng//runbooks/x/"):
        assert rules.match(path, _meta(path=under, labels=())) is not None, under
    for beside in ("/eng/runbooks-old", "/eng", "/other/eng/runbooks"):
        assert rules.match(path, _meta(path=beside, labels=())) is None, beside
    everything = _rule("wiki", "path_prefix", {"path": "/"})
    assert RuleSet((everything,), kind="wiki").match(everything, _meta(path="a")) is not None
    silent = _meta(item_type="other_document")
    assert rules.unchecked(silent) == ("r_1", "r_2")
    assert [rules.why_unchecked(r, silent) for r in (label, path)] == ["no_labels", "no_path"]
    assert rules.unchecked(_meta(labels=(), path="/x")) == ()


def test_a_length_rule_is_decided_at_write_never_counted_unchecked_on_a_listing() -> None:
    rule = _rule("recording", "min_length", {"chars": "500"})
    rules = RuleSet((rule,), kind="recording")
    listed = _meta()
    assert rules.why_unchecked(rule, listed) == sr.AT_WRITE
    assert rules.unchecked(listed) == () and rules.excludes(listed) is None
    short = sr.Fetched(chars=499).onto(listed)
    hit = rules.match(rule, short)
    assert hit is not None and (hit.field, hit.text) == ("length", "499")
    assert rules.excludes(sr.Fetched(chars=500).onto(listed)) is None
    # A fetched item whose length is not known (a stored copy read without it) is unchecked.
    assert rules.why_unchecked(rule, _meta(fetched=True)) == "no_chars"


def _chat_map(who: Participant, author_kind: str = "") -> TurnMap:
    turn = Turn(1, who.name, 0, None, None, None, 0, 5, "", None, author_kind=author_kind)  # type: ignore[arg-type]
    return TurnMap(
        kind="chat",
        item_type="slack_thread",
        item_time=None,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(who,),
        turns=(turn,),
        low_confidence=(),
        confidence_available=False,
    )


def test_a_turn_s_writer_is_its_participant_s_id_and_kind() -> None:
    person = _chat_map(Participant("Ana", "", "U0123ABCD"), "person")
    assert person.author_of(person.turns[0]) == ("U0123ABCD", False)
    bot = _chat_map(Participant("Build bot", "", "B0000BOT1"), "bot")
    assert bot.author_of(bot.turns[0]) == ("B0000BOT1", True)
    agent = _chat_map(Participant("Helper", "", "A0000AGT1"), "agent")
    assert agent.author_of(agent.turns[0]) == ("A0000AGT1", True)
    marked = _chat_map(Participant("Hook", "", "", non_human=True))
    assert marked.author_of(marked.turns[0]) == (None, True)
    unsaid = _chat_map(Participant("Ana", "", ""))
    assert unsaid.author_of(unsaid.turns[0]) == (None, None)


def test_a_fetch_adds_its_length_and_keeps_who_the_item_says_started_it() -> None:
    seen = sr.Fetched.of("slack", "hello world", ("label:security",))
    assert (seen.chars, seen.labels) == (11, None)  # a slack item carries no labels
    listed = _meta(item_type="slack_thread", author_id="U0123ABCD", author_non_human=False)
    read = seen.onto(listed)
    assert read.fetched and read.chars == 11
    assert (read.author_id, read.author_non_human) == ("U0123ABCD", False)
    assert (seen.onto(_meta()).author_id, seen.onto(_meta()).author_non_human) == (None, None)


@pytest.mark.usefixtures("wiki")
def test_a_fetch_reads_labels_from_the_kind_s_label_tags() -> None:
    seen = sr.Fetched.of(
        "wiki", "text", ("label:Security", "space:ENG", "label: ", "label:Security")
    )
    assert seen.labels == ("Security",)
    assert seen.onto(_meta(labels=("public",))).labels == ("public",)
    assert sr.labels_of(()) == ()


def test_a_write_records_container_labels_and_path_never_the_author() -> None:
    meta = _meta(
        container="PRJ-12",
        labels=tuple(f"label {n}" for n in range(60)) + ("x" * 150,),
        path="/eng/runbooks",
        author_id="U0123ABCD",
    )
    md = sr.recorded_fields(meta)
    assert set(md) == {sr.CONTAINER_KEY, sr.LABELS_KEY, sr.PATH_KEY}
    assert md[sr.CONTAINER_KEY] == "PRJ-12" and md[sr.PATH_KEY] == "/eng/runbooks"
    assert md[sr.LABELS_KEY] == [f"label {n}" for n in range(sr.STORED_LABELS)]
    assert "U0123ABCD" not in json.dumps(md)
    assert sr.recorded_fields(_meta()) == {}


@pytest.mark.usefixtures("wiki")
def test_a_copy_known_to_carry_no_label_reads_back_as_none_not_unknown() -> None:
    """Fails when an item known to carry no label is stored as one that never said, so
    a preview or sweep counts its copy unchecked (`no_labels`) though the write decided
    every label rule on it."""
    md = sr.recorded_fields(_meta(labels=()))
    assert md == {sr.LABELS_KEY: []}
    copy = sr.stored_meta(_meta(), md, chars=None)
    assert copy.labels == ()
    rule = _rule("wiki", "label", {"label": "security"})
    rules = RuleSet((rule,), kind="wiki")
    assert rules.why_unchecked(rule, copy) == "" and rules.excludes(copy) is None


@pytest.mark.usefixtures("wiki")
def test_a_write_records_no_value_a_cut_could_match_wrongly() -> None:
    """Fails when a container or label longer than a rule may name is stored cut, where
    the cut could equal a rule the whole value does not, or when a long path's record
    matches other path rules than the whole path does."""
    container, label = "C" * (sr.ID_MAX + 1), "x" * (sr.LABEL_MAX + 1)
    md = sr.recorded_fields(_meta(container=container, labels=(label, "ok")))
    assert sr.CONTAINER_KEY not in md and md[sr.LABELS_KEY] == ["ok"]
    # No rule can name a label that long, so its item is known to carry none a rule names.
    assert sr.recorded_fields(_meta(labels=(label,))) == {sr.LABELS_KEY: []}
    folder = "/" + "a" * 600
    long_path = f"{folder}//{'b' * 600}/c.md"
    assert sr.recorded_fields(_meta(path=long_path))[sr.PATH_KEY] == folder
    first = "/" + "z" * (sr.PATH_MAX + 5) + "/c"
    assert sr.recorded_fields(_meta(path=first))[sr.PATH_KEY] == "/"
    stored = sr.stored_meta(_meta(), sr.recorded_fields(_meta(path=long_path)), chars=None)
    for prefix, hit in ((folder, True), ("/" + "a" * 599, False), ("/other", False), ("/", True)):
        rule = _rule("wiki", "path_prefix", {"path": prefix})
        rules = RuleSet((rule,), kind="wiki")
        whole = rules.match(rule, _meta(path=long_path)) is not None
        assert whole is hit and (rules.match(rule, stored) is not None) is hit, prefix


def test_a_stored_copy_reads_what_its_write_recorded() -> None:
    md = {sr.CONTAINER_KEY: "PRJ-12", sr.LABELS_KEY: ["security"], sr.PATH_KEY: "/eng"}
    copy = sr.stored_meta(_meta(), md, chars=40)
    assert (copy.container, copy.labels, copy.path, copy.chars) == (
        "PRJ-12",
        ("security",),
        "/eng",
        40,
    )
    assert copy.fetched
    bare = sr.stored_meta(_meta(), {sr.LABELS_KEY: "security", sr.PATH_KEY: ""}, chars=None)
    assert (bare.container, bare.labels, bare.path, bare.chars) == (None, None, None, None)
    # What the kind's own meta says wins over the metadata.
    assert sr.stored_meta(_meta(container="C1"), md, chars=None).container == "C1"


@pytest.mark.usefixtures("wiki")
def test_a_stored_field_rule_decodes_only_with_its_value_s_keys() -> None:
    rule = decode_rule(_row("path_prefix", {"path": "/eng"}, ["p:/eng"]), source_kind="wiki")
    assert rule.match_keys == ("p:/eng",)
    bot = decode_rule(_row("author", {"non_human": "true"}, ["u:*bot"]), source_kind="slack")
    assert bot.match_keys == (sr.BOT_AUTHOR,)
    for row, kind in (
        (_row("author", {"author_id": "U1"}, ["u:U1"]), "slack"),  # the key is lower case
        (_row("path_prefix", {"path": "eng/"}, ["p:/eng"]), "wiki"),  # not as stored
        (_row("min_length", {"chars": "05"}, ["n:5"]), "slack"),
        (_row("min_length", {"chars": "5"}, ["n:5"]), "web"),  # the kind takes no rule
        (_row("label", {"label": "x"}, ["l:x"]), "slack"),
    ):
        with pytest.raises(RulesUnreadable):
            decode_rule(row, source_kind=kind)


def test_the_dashboard_offers_each_source_kind_the_rules_it_takes() -> None:
    """Fails when Add a rule (frontend/src/lib/sourceRules.ts `RULE_CHOICES`) offers a kind
    the server refuses on a source kind, or leaves one out; a document rule is added from
    the Library instead."""
    text = (ROOT / "frontend/src/lib/sourceRules.ts").read_text(encoding="utf-8")
    block = text[text.index("export const RULE_CHOICES") :]
    block = block[: block.index("\n};\n")]
    offered: dict[str, set[str]] = {}
    for line in block.splitlines()[1:]:
        if m := re.match(r"\s{2}(\w+): \[", line):
            source_kind = m.group(1)
            offered[source_kind] = set()
        offered[source_kind] |= set(re.findall(r'kind: "(\w+)"', line))
    served = set(sr.KINDS_OF) | set(sr.STAGE)
    assert offered == {k: set(sr.kinds_of(k)) - {"document"} for k in served}
