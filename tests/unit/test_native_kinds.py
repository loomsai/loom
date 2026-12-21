"""The native kinds' specs (`server.knowledge.domain.kinds`): one per kind Loom reads
itself, every capability word stated and the held ones those the source contract declares,
the options the wire model carries, the author-tag switch and default, each kind's origin
locator and `synced_at`, and the author kept only while a meeting or chat still names
them."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import KnowledgeSourceKindOptions
from server.knowledge.domain import kinds, slack, source_contract
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.kinds import AUTHOR_TAGS, SPECS, KindLag
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import KINDS, KnowledgeSource
from server.transport import mcp_op

# Each option key as a row stores it; a slice that declares an option adds its sample.
STORED_SAMPLES: dict[str, Any] = {
    "author_tags": True,
    "include_comments": True,
    "private_channels": {"access": "members"},
    "audience_attested": {"at": "2026-12-01T00:00:00+00:00", "sha256": "0" * 64},
}

MINUTE, HOUR = 60, 3600
LAG = {
    "gdrive": KindLag(30 * MINUTE, 26 * HOUR, HOUR),
    "linear": KindLag(30 * MINUTE, 26 * HOUR, HOUR),
    "notion": KindLag(HOUR, 26 * HOUR, None),
    "recording": KindLag(None, 26 * HOUR, None),
    "slack": KindLag(30 * MINUTE, 26 * HOUR, None),
}


def _source(kind: str, mode: str = "shared", **kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="team",
        kind=kind,
        source_id="s1",
        credential_mode=mode,
        **kw,
    )


def test_every_served_kind_has_one_spec() -> None:
    assert set(SPECS) == set(KINDS)
    assert all(kinds.spec(k) is SPECS[k] and SPECS[k].kind == k for k in KINDS)
    assert kinds.spec("mcp") is None


@pytest.mark.parametrize("kind", KINDS)
def test_a_spec_states_every_capability_word(kind: str) -> None:
    words = SPECS[kind].capabilities
    assert tuple(words) == kinds.CAPABILITY_WORDS
    assert set(words.values()) <= {"Y", "P", "N", "-"}
    # Content meant for the whole namespace needs no search, relations or facets word.
    assert [words[w] for w in ("search", "relations", "facets")] == ["-", "-", "-"]


@pytest.mark.parametrize("kind", sorted(set(KINDS) - {"recording"}))
def test_a_held_word_is_one_the_source_contract_declares(kind: str) -> None:
    """Fails when a spec holds a word the source contract does not declare for its kind,
    or leaves one out (`recording`, for which it declares none, states what its reader
    does)."""
    words = SPECS[kind].capabilities
    assert {w for w, s in words.items() if s in ("Y", "P")} == source_contract.NATIVE_WORDS[kind]
    partial = source_contract.PARTIAL_WORDS.get(kind, frozenset())
    assert {w for w, s in words.items() if s == "P"} == partial


def test_an_unknown_capability_word_is_refused() -> None:
    with pytest.raises(ValueError, match="not a capability word: searching"):
        kinds.base.capabilities(searching="Y")


@pytest.mark.parametrize("kind", KINDS)
def test_a_spec_declares_its_lag_bounds_and_author_default(kind: str) -> None:
    spec = SPECS[kind]
    assert spec.lag == LAG[kind]
    # The freshness target is the source contract's, where it sets one.
    assert spec.lag.freshness_target_s == source_contract.FRESHNESS_TARGET_S.get(kind)
    # Drive copies are kept 30 days at most; every other kind's terms bound none.
    assert spec.ceiling == (Terms("bounded", 30) if kind == "gdrive" else Terms("allowed"))
    assert spec.author_tags_default <= spec.document_item_types
    assert spec.options[0] is AUTHOR_TAGS
    assert set(kinds.FACET_PREFIXES) <= set(spec.facet_prefixes)


def test_the_option_keys_are_the_wire_model_s_fields() -> None:
    keys = {o.key for s in SPECS.values() for o in s.options}
    assert keys == set(KnowledgeSourceKindOptions.model_fields)
    assert keys == set(STORED_SAMPLES), "add a stored sample for each new option"


@pytest.mark.parametrize("kind", KINDS)
def test_every_option_s_answer_fits_the_wire_model(kind: str) -> None:
    for o in SPECS[kind].options:
        KnowledgeSourceKindOptions(**{o.key: o.answer(STORED_SAMPLES[o.key])})
        KnowledgeSourceKindOptions(**{o.key: o.answer(o.default)})


def test_takes_options_holds_for_a_shared_native_source_alone() -> None:
    assert all(kinds.takes_options(k, "shared") for k in KINDS)
    assert not kinds.takes_options("gdrive", "connected")
    assert not kinds.takes_options("gdrive", "crawl")
    assert not kinds.takes_options("gdrive", "shared", worker=True)
    assert not kinds.takes_options("mcp", "shared")


def test_parse_keeps_unknown_stored_keys_and_refuses_unknown_sent_ones() -> None:
    prior = {"later_option": 3}
    out = kinds.parse_kind_options("notion", {"author_tags": True}, prior=prior)
    assert out == {"later_option": 3, "author_tags": True} and prior == {"later_option": 3}
    # null keeps what is stored.
    kept = kinds.parse_kind_options("notion", {"author_tags": None}, prior=out)
    assert kept == out
    with pytest.raises(
        BadConfigError, match=r"^kind_options\.nope: not an option of a notion source"
    ):
        kinds.parse_kind_options("notion", {"nope": 1}, prior={})
    with pytest.raises(BadConfigError, match=r"^kind_options\.author_tags: true or false$"):
        kinds.parse_kind_options("notion", {"author_tags": "yes"}, prior={})
    with pytest.raises(BadConfigError, match="true or false"):
        kinds.parse_kind_options("notion", {"author_tags": 1}, prior={})


def test_the_refusal_names_the_first_option_that_cannot_be_set() -> None:
    assert kinds.parse_kind_options("slack", {"nope": None, "author_tags": None}, prior={}) == {}
    with pytest.raises(BadConfigError, match=r"^kind_options\.author_tags: true or false$") as e:
        kinds.parse_kind_options("slack", {"author_tags": "true", "nope": 1}, prior={})
    assert e.value.to_detail()["reason"] == "kind_options"


def test_entry_options_answer_declared_options_alone() -> None:
    src = _source("gdrive", kind_options={"author_tags": False, "later_option": 3})
    assert kinds.entry_options(src) == {"author_tags": False, "include_comments": False}
    # Unset answers the default: null for the author tags, whose default is per document
    # item type, never one value.
    assert kinds.entry_options(_source("gdrive")) == {
        "author_tags": None,
        "include_comments": False,
    }
    assert kinds.entry_options(_source("gdrive", "connected")) is None
    with pytest.raises(KeyError):
        kinds.option(src, "later_option")


@pytest.mark.parametrize("kind", KINDS)
def test_author_types_follow_the_switch(kind: str) -> None:
    spec = SPECS[kind]
    assert kinds.author_types(_source(kind)) == frozenset()
    on = _source(kind, kind_options={"author_tags": True})
    assert kinds.author_types(on) == spec.document_item_types
    assert kinds.author_types(_source(kind, kind_options={"author_tags": False})) == frozenset()
    assert kinds.author_types(_source(kind, "connected", kind_options={"author_tags": True})) == (
        frozenset()
    )


def test_slack_tags_both_its_document_types_once_switched_on() -> None:
    on = _source("slack", kind_options={"author_tags": True})
    assert kinds.author_types(on) == {"slack_thread", "slack_channel_day"}
    assert kinds.author_tags_on(on, "slack_thread")
    assert not kinds.author_tags_on(_source("slack"), "slack_thread")


def test_an_author_tag_is_cut_and_none_without_an_author() -> None:
    assert kinds.author_tags("Ann Lee", on=True) == ("author:Ann Lee",)
    assert kinds.author_tags("Ann Lee", on=False) == ()
    assert kinds.author_tags("", on=True) == ()
    (tag,) = kinds.author_tags("x" * 300, on=True)
    assert len(tag) == kinds.AUTHOR_TAG_MAX_CHARS and tag.startswith("author:x")


def _turns(*speakers: str, participants: tuple[str, ...] = ()) -> TurnMap:
    turns = tuple(
        Turn(i + 1, s, -1, None, None, None, i * 10, i * 10 + 9, "", None)
        for i, s in enumerate(speakers)
    )
    people = tuple(Participant(p, "", "") for p in participants)
    return TurnMap(
        "meeting", "meeting_transcript", None, "turn", None, "", "", people, turns, (), False
    )


def test_an_author_is_kept_while_the_text_still_names_them() -> None:
    assert kinds.author_after("Ann Lee", _turns("ann lee", "Bo")) == "Ann Lee"
    assert kinds.author_after("Ann Lee", _turns("Bo", participants=("Ann Lee",))) == "Ann Lee"
    # Their turns and their participant entry were taken out.
    assert kinds.author_after("Ann Lee", _turns("Bo")) == ""
    assert kinds.author_after("", _turns("Bo")) == ""


def test_a_rewrite_keeps_the_author_while_they_are_in_the_text() -> None:
    metadata = {"source_author": "Ann Lee", "source_kind": "slack"}
    tags = ["source:team", "author:Ann Lee", "channel:design"]
    kept = kinds.author_kept(metadata, tags, _turns("Bo", "Ann Lee"))
    assert kept == (metadata, tags)
    # Their turns and participant entry went: the key and the tag go, the rest stays.
    assert kinds.author_kept(metadata, tags, _turns("Bo")) == (
        {"source_kind": "slack"},
        ["source:team", "channel:design"],
    )
    # A document with no author is kept as it is, its other author tags included.
    assert kinds.author_kept({}, ["author:Ann Lee"], _turns("Bo")) == ({}, ["author:Ann Lee"])


def test_each_kind_locates_a_document_s_origin() -> None:
    meta = {"ingested_from": "F1"}
    assert SPECS["gdrive"].document_id("https://drive.example.com/f", meta) == {"file_id": "F1"}
    assert SPECS["notion"].document_id("https://notion.example.com/p", meta) == {"page_id": "F1"}
    assert SPECS["linear"].document_id("https://linear.example.com/d", meta) == {"id": "F1"}
    assert SPECS["gdrive"].document_id("https://drive.example.com/f", {}) is None
    recording = SPECS["recording"].document_id
    assert recording("zoom://x", {"ingested_from": "U1"}) == {"instance_id": "U1"}
    stated = {"ingested_from": "U1", "source_meeting_id": "123456789"}
    assert recording("zoom://x", stated) == {"instance_id": "U1", "meeting_id": "123456789"}
    thread = slack.thread_address("T0ACME01", "C1", "1700000000.000100")
    day = slack.day_address("T0ACME01", "C1", date(2026, 3, 4))
    assert SPECS["slack"].document_id(thread, {}) == {
        "team": "T0ACME01",
        "channel": "C1",
        "thread_ts": "1700000000.000100",
    }
    assert SPECS["slack"].document_id(day, {}) == {
        "team": "T0ACME01",
        "channel": "C1",
        "day": "2026-03-04",
    }
    assert SPECS["slack"].document_id("https://drive.example.com/f", {}) is None


def test_slack_synced_at_reads_the_recent_listing_or_the_walk() -> None:
    since = datetime(2026, 3, 10, 12, tzinfo=UTC)
    walked = datetime(2026, 3, 1, tzinfo=UTC)
    detail = {
        "slack_channels": {"C1": {"since": slack.ts_of(since), "walked_at": walked.isoformat()}}
    }
    recent = slack.thread_address("T0ACME01", "C1", slack.ts_of(datetime(2026, 3, 9, tzinfo=UTC)))
    old = slack.day_address("T0ACME01", "C1", date(2026, 2, 20))
    other = slack.thread_address("T0ACME01", "C2", slack.ts_of(since))
    synced_at = SPECS["slack"].synced_at
    assert synced_at(detail, recent) == since
    assert synced_at(detail, old) == walked
    assert synced_at(detail, other) is None


@pytest.mark.parametrize("kind", ["gdrive", "linear", "notion", "recording"])
def test_synced_at_of_another_kind_is_its_last_complete_turn(kind: str) -> None:
    at = datetime(2026, 3, 10, 12, tzinfo=UTC)
    assert SPECS[kind].synced_at({"last_complete_at": at.isoformat()}, "any") == at
    assert SPECS[kind].synced_at({}, "any") is None
    assert SPECS[kind].synced_at({"last_complete_at": "2026-03-10T12:00:00"}, "any") is None


def test_an_attestation_answers_true_once_stored_and_a_secret_answers_nothing() -> None:
    assert kinds.answer_attested({"at": "2026-12-01T10:00:00+00:00", "sha256": "ab"}) is True
    assert kinds.answer_attested({}) is None and kinds.answer_attested(None) is None
    assert kinds.answer_withheld("stored") is None


def test_a_composed_document_stamps_what_is_known_of_it() -> None:
    doc = kinds.NativeDocument(
        source_uri="https://docs.example.com/d/1",
        item_id="1",
        title="Plan",
        text="Plan",
        link="https://docs.example.com/d/1",
        tags=(),
        revision="r1",
        ingested_format="markdown",
        modified_at=None,
        created_at=datetime(2026, 3, 4, 10, 0, tzinfo=UTC),
        author="Ann Lee",
        author_kind="person",
        status="current",
        item_type="",
        turn_map=None,
        access=None,
        counts={},
    )
    assert kinds.stamp_metadata(doc, terms="index") == {
        "source_created_at": "2026-03-04T10:00:00+00:00",
        "source_author": "Ann Lee",
        "source_status": "current",
        "source_terms": "index",
    }


def test_an_option_only_a_person_sends_keeps_the_update_off_an_agent_s_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
    from server.knowledge.api.ops_sources import _update_person_fields

    body = KnowledgeSourceUpdateInput(
        org="acme", namespace="docs", name="team", kind_options={"author_tags": True}
    )
    # Each one names what to do instead on the MCP refusal.
    assert kinds.PERSON_ONLY <= set(mcp_op._PERSON_FIELD_INSTEAD)
    assert _update_person_fields(body) == ()
    monkeypatch.setattr(kinds, "PERSON_ONLY", frozenset({"author_tags"}))
    assert _update_person_fields(body) == ("author_tags",)
