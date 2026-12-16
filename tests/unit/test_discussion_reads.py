"""What another plane reads of a meeting or chat document: its turn maps, the facts a
decision mined from it shows, and its origin (`server.knowledge.app.discussion_reads`)."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import copy_freshness, discussion_reads
from server.knowledge.app.document_state import HeadFacts

T = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
ISO = "2026-11-03T14:00:00Z"


@pytest.mark.asyncio
async def test_turn_maps_answer_as_the_store_answers(monkeypatch):
    answer = {("doc://a", 3): object()}
    seen: list[Any] = []

    async def turn_maps(org, namespace, pairs):
        seen.append((org, namespace, list(pairs)))
        return answer

    monkeypatch.setattr(discussion_reads.discussion_turns, "turn_maps", turn_maps)
    got = await discussion_reads.turn_maps("acme", "team", [("doc://a", 3)])
    assert got is answer
    assert seen == [("acme", "team", [("doc://a", 3)])]


def test_the_module_defines_no_newest_map_reader():
    module = importlib.import_module("server.knowledge.app.discussion_reads")
    assert not hasattr(module, "latest_turn_maps")
    assert not hasattr(module, "TurnMapsTooMany")


def _head(metadata: dict[str, Any], *, deleted: bool = False) -> HeadFacts:
    return HeadFacts(
        version=1,
        deleted=deleted,
        superseded_at=None,
        user_id="-",
        doc_id="d",
        revision=2,
        metadata=metadata,
        tags=(),
    )


@pytest.mark.asyncio
async def test_document_origins_read_the_head_alone(monkeypatch):
    heads = {
        "zoom://m": _head({"ingested_format": "transcript", "source_modified_at": ISO}),
        "slack://t": _head(
            {"source_kind": "slack", "source_item_type": "slack_thread", "source_modified_at": ISO}
        ),
        "doc.md": _head({"ingested_format": "markdown"}, deleted=True),
    }
    calls: list[Any] = []

    async def head_facts(org, namespace, keys):
        calls.append(sorted(keys))
        return heads

    monkeypatch.setattr(discussion_reads.document_state, "head_facts", head_facts)
    got = await discussion_reads.document_origins("acme", "team", list(heads))
    assert got == {
        "zoom://m": ("meeting", "meeting_transcript", T),
        "slack://t": ("chat", "slack_thread", T),
        "doc.md": ("document", "other_document", None),
    }
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_item_facts_join_the_newest_map_and_the_live_head(monkeypatch):
    turns = {
        "zoom://m": {
            "source_uri": "zoom://m",
            "revision": 2,
            "topic": "Weekly",
            "recording_link": "https://zoom.us/rec/share/x",
            "participant_emails": ["Ana@Example.com"],
            "recording_files": 2,
        }
    }
    heads = {
        "zoom://m": {
            "source_uri": "zoom://m",
            "revision": 2,
            "title": "Weekly planning",
            "tags": ["source:zoom-acme", "source:other"],
            "metadata": '{"ingested_format": "transcript", "source_modified_at": "2026-11-03T14:00:00Z"}',
        },
        "doc.md": {
            "source_uri": "doc.md",
            "revision": 1,
            "title": "Plan",
            "tags": [],
            "metadata": {},
        },
    }

    async def item_rows(org, namespace, uris):
        return turns

    async def head_labels(org, namespace, uris):
        return heads

    monkeypatch.setattr(discussion_reads.discussion_turns, "item_rows", item_rows)
    monkeypatch.setattr(discussion_reads.documents_repo, "head_labels", head_labels)
    got = await discussion_reads.item_facts("acme", "team", ["zoom://m", "doc.md", "gone.md"])
    assert set(got) == {"zoom://m", "doc.md"}  # no live head: absent
    meeting = got["zoom://m"]
    assert (meeting.title, meeting.topic, meeting.source_name) == (
        "Weekly planning",
        "Weekly",
        "zoom-acme",
    )
    assert meeting.recording_link == "https://zoom.us/rec/share/x"
    assert meeting.recording_files == 2
    assert meeting.participant_emails == frozenset({"ana@example.com"})
    assert meeting.item_time == T
    plain = got["doc.md"]
    assert (plain.recording_files, plain.recording_link, plain.topic) == (0, "", "")


@pytest.mark.asyncio
async def test_item_facts_of_no_document_read_nothing(monkeypatch):
    async def fail(*_a, **_k):
        raise AssertionError("no read")

    monkeypatch.setattr(discussion_reads.discussion_turns, "item_rows", fail)
    monkeypatch.setattr(discussion_reads.documents_repo, "head_labels", fail)
    assert await discussion_reads.item_facts("acme", "team", []) == {}


_SOURCE = "11111111-2222-4333-8444-555555555555"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held_back",
    [
        copy_freshness.Withheld(pairs=frozenset({("team", _SOURCE)})),
        copy_freshness.Withheld(unread=frozenset({"team"})),
    ],
    ids=["past the bound", "stamps unread"],
)
async def test_item_facts_leave_out_a_withheld_copy_unread(monkeypatch, held_back):
    held = f"source-doc:{_SOURCE}/notes"
    asked: list[list[str]] = []

    async def withheld(org, namespaces, *, ch=None):
        return held_back

    async def item_rows(org, namespace, uris):
        asked.append(list(uris))
        return {}

    async def head_labels(org, namespace, uris):
        asked.append(list(uris))
        return {
            u: {"source_uri": u, "revision": 1, "title": u, "tags": [], "metadata": {}}
            for u in uris
        }

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(discussion_reads.discussion_turns, "item_rows", item_rows)
    monkeypatch.setattr(discussion_reads.documents_repo, "head_labels", head_labels)
    got = await discussion_reads.item_facts("acme", "team", [held, "doc.md"])
    assert set(got) == {"doc.md"}
    assert asked == [["doc.md"], ["doc.md"]]
