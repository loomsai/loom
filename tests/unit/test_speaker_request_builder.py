"""The request form of a speaker erasure is built in one place per language from a saved
preview: `loom.erasure.speaker_request_from_preview` (SDK and CLI) and the dashboard's
`speakerRequestFromPreview`, kept equal by one shared fixture
(`frontend/src/api/speakerPreview.fixture.json`), which the server's checks accept."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import speaker_entries, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.scopes import parse_speaker_scope
from server.erasure.store import speaker_items

FIXTURE = Path(__file__).parents[2] / "frontend" / "src" / "api" / "speakerPreview.fixture.json"


@pytest.fixture(scope="module")
def fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _scope(request: dict[str, Any]) -> dict[str, Any]:
    return json.loads(request["scope_value"])


def _labels(names: list[str]) -> list[str]:
    return [sm.label_hash("acme", n) for n in names]


def _record(fixture: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """namespace -> address -> the preview record's value, as the preview wrote it."""
    return {
        b["namespace"]: {
            d["source_uri"]: {
                "matched": _labels(d["matched_names"]),
                "names": _labels(d["selected_names"]),
                "turns": [{"hash": h} for h in d["turn_sha256s"]],
            }
            for d in b["documents"]
        }
        for b in fixture["saved"]["answer"]["namespaces"]
    }


def test_the_fixture_answer_hashes_its_own_selection_and_turns(fixture: dict[str, Any]) -> None:
    parts = {
        b["namespace"]: sm.preview_namespace_sha256(
            {d["source_uri"]: _labels(d["selected_names"]) for d in b["documents"]},
            {d["source_uri"]: d["turn_sha256s"] for d in b["documents"] if d["selected_names"]},
        )
        for b in fixture["saved"]["answer"]["namespaces"]
    }
    assert fixture["saved"]["answer"]["preview_sha256"] == sm.preview_sha256(parts)


def test_the_builder_writes_the_fixture_request(fixture: dict[str, Any]) -> None:
    built = speaker_request_from_preview(fixture["saved"], **fixture["choices"])
    assert built == fixture["request"]


def test_the_request_names_what_the_preview_answered(fixture: dict[str, Any]) -> None:
    scope = _scope(fixture["request"])
    # The checked namespaces only: `sales` was left unchecked.
    assert scope["namespaces"] == ["eng", "support"]
    # The resolved and matched chat member ids join the request's, once each, in order;
    # a code-host login, a change-history row and a mirror line enter no request.
    assert scope["identifiers"]["slack_user_ids"] == ["U0123", "U0456", "U0789"]
    assert set(scope["identifiers"]) == {"emails", "slack_user_ids", "speaker_names"}
    assert "octo-ana" not in fixture["request"]["scope_value"]
    assert "acl-" not in fixture["request"]["scope_value"]
    # The preview's record holds the documents and turns: the selection holds only the
    # edits, the skipped document and the one with one of two names selected.
    assert scope["preview_id"] == fixture["saved"]["answer"]["preview_id"]
    assert scope["selection"] == {"eng": {"zoom://eng/2": [], "zoom://eng/3": ["Ana Ruiz"]}}
    assert "preview_turns" not in scope
    # Slack owns a channel's name: its title is not sent.
    assert scope["titles"] == {"eng": {"zoom://eng/1": "retitle", "zoom://eng/3": "keep"}}
    assert fixture["request"]["preview_sha256"] == fixture["saved"]["answer"]["preview_sha256"]


def test_a_keep_title_naming_no_title_refuses(fixture: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="keep_titles names no title of this preview: eng/x"):
        speaker_request_from_preview(fixture["saved"], requester="r", keep_titles=["eng/x"])


def test_a_preview_by_upstream_ids_alone_is_refused_before_anything_is_sent() -> None:
    """Fails when a preview by a code-host login alone, whose change-history rows and
    mirror lines are listed for review only, builds a request the server refuses for
    naming no one."""
    saved = {
        "request": {"identifiers": {"upstream_ids": ["github:octo-ana"]}},
        "answer": {
            "namespaces": [
                {
                    "namespace": "code-app",
                    "matched_ids": [{"kind": "github", "id": "octo-ana", "step": "supplied"}],
                }
            ],
            "preview_sha256": "a" * 64,
        },
    }
    with pytest.raises(ValueError, match="names the person by upstream ids alone"):
        speaker_request_from_preview(saved, requester="r")


def test_a_preview_listing_nothing_still_builds_a_request() -> None:
    saved = {
        "request": {"identifiers": {"emails": ["ana@acme.com"]}},
        "answer": {"namespaces": [{"namespace": "eng"}], "preview_sha256": "a" * 64},
    }
    scope = _scope(speaker_request_from_preview(saved, requester="r"))
    assert scope["selection"] == {}
    assert scope["preview_id"] == ""
    assert scope["identifiers"] == {
        "emails": ["ana@acme.com"],
        "slack_user_ids": [],
        "speaker_names": [],
    }


async def test_the_server_accepts_the_fixture_request(
    fixture: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_entries(org: str, ns: str) -> int:
        return 0

    async def unchanged(org: str, ns: str, scope: Any, person: Any) -> tuple[dict, list]:
        return {}, []

    record = _record(fixture)

    async def read_preview(org: str, preview_id: str, ns: str) -> dict[str, Any] | None:
        assert preview_id == fixture["saved"]["answer"]["preview_id"]
        return record.get(ns)

    monkeypatch.setattr(speaker_entries, "active_count", no_entries)
    monkeypatch.setattr(speaker_saga, "_narrowed", unchanged)
    monkeypatch.setattr(speaker_items, "read_preview", read_preview)
    body = ErasureRequestInput(org="acme", **fixture["request"])
    stored = await speaker_saga.prepare(body, decisions_reach="scope")
    assert stored.preview_sha256 == ""
    scope = parse_speaker_scope(stored.scope_value)
    assert scope.hashed
    assert scope.namespaces == ("eng", "support")


def test_a_report_id_rides_the_request_and_the_server_takes_it(fixture: dict[str, Any]) -> None:
    built = speaker_request_from_preview(fixture["saved"], report_id="rep-1", **fixture["choices"])
    assert built == {**fixture["request"], "report_id": "rep-1"}
    assert ErasureRequestInput(org="acme", **built).report_id == "rep-1"
    # Without one, the request holds no such field: a server a release behind takes it as is.
    assert "report_id" not in speaker_request_from_preview(fixture["saved"], requester="r")
