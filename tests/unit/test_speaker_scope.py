"""The speaker scope: its request form (clear identifiers), its stored form (hashed) and
the fence form a ledger read builds, and what each answers the fences and the pages."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.erasure.domain import scopes
from server.erasure.domain.speaker_match import HashedPerson, label_hash

PREVIEW_ID = "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20"
_REQUEST: dict[str, Any] = {
    "preview_id": PREVIEW_ID,
    "namespaces": ["eng", "support"],
    "identifiers": {
        "emails": ["ana@acme.com"],
        "slack_user_ids": ["U0123"],
        "speaker_names": ["Ana Ruiz", "Ana R."],
    },
    "selection": {"eng": {"kb://eng/m1": ["Ana Ruiz"], "kb://eng/m2": []}},
    "titles": {"eng": {"kb://eng/m1": "retitle"}},
    "include_naming_decisions": False,
    "retitle_later": True,
}


def _request(**changes: Any) -> str:
    return json.dumps({**_REQUEST, **changes})


def _stored(reach: scopes.DecisionReach = "scope") -> str:
    return scopes.hash_speaker_scope(
        "o",
        scopes.parse_speaker_scope(_request()),
        preview_sha256="b" * 64,
        narrowed={"eng": {"kb://eng/m1": [label_hash("o", "Ana Ruiz")]}},
        decisions_reach=reach,
    )


def test_the_request_form_parses_clear() -> None:
    scope = scopes.parse_speaker_scope(_request())
    assert not scope.hashed
    assert scope.namespaces == ("eng", "support")
    assert scope.emails == ("ana@acme.com",)
    assert scope.selection["eng"]["kb://eng/m2"] == ()
    assert scope.preview_id == PREVIEW_ID
    assert scope.retitle_later


def test_the_stored_form_parses_hashed_and_holds_no_clear_identifier() -> None:
    stored = _stored()
    for clear in ("ana@acme.com", "U0123", "Ana Ruiz", "Ana R."):
        assert clear not in stored
    scope = scopes.parse_speaker_scope(stored)
    assert scope.hashed
    assert scope.preview_sha256 == "b" * 64
    assert scope.preview_id == PREVIEW_ID
    assert scope.narrowed["eng"]["kb://eng/m1"] == (label_hash("o", "Ana Ruiz"),)
    assert len(scope.speaker_names) == 2
    assert scope.title_tokens


@pytest.mark.parametrize(
    "changes",
    [
        {"include_mentions": True},  # the field is include_naming_decisions
        {"namespaces": ["*"]},
        {"namespaces": [f"n{i}" for i in range(scopes.MAX_SPEAKER_NAMESPACES + 1)]},
        {"namespaces": []},
        {"selection": {"sales": {"kb://sales/m": []}}},
        {"preview_id": "not-an-id"},
        {"preview_id": PREVIEW_ID.upper()},
        {"titles": {"eng": {"kb://eng/m1": "rename"}}},
        {"identifiers": {"emails": ["no-at-sign"]}},
        {"identifiers": {"slack_user_ids": ["x123"]}},
        {"identifiers": {}},
        {"v": "speaker:v0"},
        {"identifiers": {"speaker_names": ["\u3000 "]}},  # a name that normalizes to blank
        {"selection": {"eng": {"kb://eng/m1": ["  "]}}},
    ],
)
def test_a_shape_outside_the_wire_contract_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError) as err:
        scopes.parse_speaker_scope(_request(**changes))
    assert "ana@acme.com" not in str(err.value)


def test_an_earlier_releases_turns_are_accepted_unread_and_named_ignored() -> None:
    value = _request(preview_turns={"eng": {"kb://eng/m1": ["not a hash"]}})
    assert scopes.parse_speaker_scope(value) == scopes.parse_speaker_scope(_request())
    assert scopes.names_ignored_keys(value) == ["preview_turns"]
    assert scopes.names_ignored_keys(_request()) == []
    assert scopes.names_ignored_keys("not json") == []


def test_a_scope_an_earlier_build_stored_parses_with_no_preview_id() -> None:
    parsed = json.loads(_stored())
    del parsed["preview_id"]
    scope = scopes.parse_speaker_scope(json.dumps(parsed))
    assert scope.hashed and scope.preview_id == ""
    assert scope.selection["eng"]["kb://eng/m2"] == ()


def test_the_summary_counts_identifiers_and_names_no_one() -> None:
    summary = json.loads(scopes.speaker_summary(_stored()))
    assert summary == {
        "namespaces": ["eng", "support"],
        "identifiers": {"emails": 1, "slack_user_ids": 1, "speaker_names": 2},
    }
    assert scopes.shown_scope("speaker", _stored()) == scopes.speaker_summary(_stored())
    assert scopes.speaker_summary("not json") == "{}"


def test_a_speaker_scope_fences_documents_of_its_namespaces_only() -> None:
    for reach in ("scope", "org"):
        stored = _stored(reach)
        assert scopes.may_cover_documents("speaker", stored, "eng")
        assert not scopes.may_cover_documents("speaker", stored, "sales")
        assert not scopes.may_cover("speaker", stored, "eng")
        assert not scopes.may_cover_intake("speaker", stored, "eng", {"s1"})
        assert scopes.names_namespace("speaker", stored, "eng") is None
    # An unreadable value fences every namespace's documents.
    assert scopes.may_cover_documents("speaker", "not json", "sales")


def _fence_form(stored: str) -> str:
    """What `ledger_sql.FENCE_SCOPE_VALUE` builds: the raw namespaces and reach."""
    parsed = json.loads(stored)
    return (
        '{"v":"speaker:fence","namespaces":'
        + json.dumps(parsed["namespaces"])
        + ',"decisions_reach":'
        + json.dumps(parsed["decisions_reach"])
        + "}"
    )


def test_the_fence_of_a_stored_scope_and_of_its_fence_form_agree() -> None:
    stored = _stored("org")
    fence = scopes.speaker_fence_of(stored)
    assert fence == scopes.SpeakerFence(("eng", "support"), "org")
    assert scopes.speaker_fence_of(_fence_form(stored)) == fence
    for selection_key in ("selection", "narrowed", "preview_turns"):
        assert selection_key not in _fence_form(stored)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not json",
        _request(),  # a request form is never a fence
        '{"v":"speaker:fence","namespaces":["eng"],"decisions_reach":"all"}',
        '{"v":"speaker:fence","namespaces":[],"decisions_reach":"scope"}',
    ],
)
def test_an_unreadable_fence_raises(value: str) -> None:
    with pytest.raises(ValueError):
        scopes.speaker_fence_of(value)


@pytest.mark.parametrize("field", ["selection", "narrowed", "title_tokens"])
def test_a_stored_scope_holding_a_clear_name_is_refused(field: str) -> None:
    parsed = json.loads(_stored())
    if field == "title_tokens":
        parsed[field] = ["ana"]
    else:
        parsed[field] = {"eng": {"kb://eng/m1": ["Ana Ruiz"]}}
    with pytest.raises(ValueError):
        scopes.parse_speaker_scope(json.dumps(parsed))


def test_an_unreadable_speaker_scope_announces_every_namespace() -> None:
    from server.erasure.app.saga import _erased_namespaces

    assert _erased_namespaces("speaker", _stored()) == ["eng", "support"]
    assert _erased_namespaces("speaker", "not json") is None


# Fails when a confirmation hashes the person apart from the stored scope a saga reads.
def test_a_requests_person_is_hashed_as_its_stored_scope_names_them() -> None:
    clear = HashedPerson.of_request("o", scopes.parse_speaker_scope(_request()))
    held = HashedPerson.of_scope("o", scopes.parse_speaker_scope(_stored()))
    assert (clear.emails, clear.slack_ids, clear.names) == (held.emails, held.slack_ids, held.names)
    assert held.selection_key("Ana R.") == label_hash("o", "Ana R.") != ""
