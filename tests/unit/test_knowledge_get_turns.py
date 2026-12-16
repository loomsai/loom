"""`knowledge.get` serves a meeting's or chat's `discussion`, and with `include_turns` a
page of 200 turns at a time; it refuses turns it cannot place in the text it serves."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import (
    CursorFiltersChangedError,
    PastTimeUnsupportedError,
    ValidationError,
)
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import discussion_hits, document_reads, source_access
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS

WHEN = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)


def _row(**over: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "source_uri": "zoom://m/1",
        "doc_id": "d1",
        "title": "Weekly",
        "content": "x" * 5000,
        "version": 3,
        "revision": 2,
        "ingested_at": WHEN,
        "metadata": json.dumps({"ingested_format": "transcript"}),
    }
    return DocumentRow(**(base | over))


def _map(n: int) -> TurnMap:
    turns = tuple(
        Turn(i, "Ana", 0, i * 1000, None, None, i * 10, i * 10 + 5, "", None, 1)
        for i in range(1, n + 1)
    )
    people = (Participant("Ana Ruiz", "ana@acme.com", ""), Participant("Ben", "", ""))
    return TurnMap(
        "meeting",
        "meeting_transcript",
        WHEN,
        "turn",
        WHEN,
        "",
        "Weekly",
        people,
        turns,
        ((12, 14, 0.4, 2000),),
        True,
        1,
    )


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "maps": {("team", "zoom://m/1", 2): _map(450)},
        "reads": [],
        "sequential": [],
        "fail": None,
        "admin": True,
    }

    async def turn_maps_many(org: str, keys: Any, *, with_turns: bool = True, **_: Any) -> Any:
        state["reads"].append((list(keys), with_turns))
        state["sequential"].append(sequential_reads_active())
        if state["fail"] is not None:
            raise state["fail"]
        return {k: state["maps"][k] for k in keys if k in state["maps"]}

    async def row_reach(org: str, ns: str, role: Any) -> bool | None:
        return state["admin"]

    monkeypatch.setattr(discussion_hits.discussion_turns, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(discussion_hits.authz, "row_reach", row_reach)
    return state


def _discussion(row: DocumentRow, *, include_turns: bool = True, cursor: str | None = None) -> Any:
    start = discussion_hits.turns_start(row, cursor)
    return asyncio.run(
        discussion_hits.document_discussion("acme", row, include_turns=include_turns, start=start)
    )


def test_turns_come_200_a_page_until_the_last(stored: dict[str, Any]) -> None:
    pages, cursor = [], None
    while True:
        d = _discussion(_row(), cursor=cursor)
        pages.append([t.turn_id for t in d.turns])
        cursor = d.next_turns_cursor
        if cursor is None:
            break
    assert [len(p) for p in pages] == [200, 200, 50]
    assert pages[1][0] == 201 and pages[2][-1] == 450
    assert d.time_precision == "turn" and d.recording_files == 1
    # Read as the row is: a replica with the row but not yet its map would read `section`.
    assert stored["sequential"] == [True, True, True]


def test_without_include_turns_no_turn_is_read(stored: dict[str, Any]) -> None:
    d = _discussion(_row(), include_turns=False)
    assert d.turns == [] and d.next_turns_cursor is None
    assert d.low_confidence_spans == []
    assert stored["reads"] == [([("team", "zoom://m/1", 2)], False)]


def test_a_cursor_after_a_rewrite_starts_again(stored: dict[str, Any]) -> None:
    cursor = _discussion(_row()).next_turns_cursor
    stored["maps"][("team", "zoom://m/1", 3)] = _map(450)
    with pytest.raises(CursorFiltersChangedError):
        _discussion(_row(revision=3), cursor=cursor)


def test_a_cursor_after_a_rewrite_without_a_map_is_refused_too(stored: dict[str, Any]) -> None:
    # The new revision has no map (an older build wrote it): no empty page answers.
    cursor = _discussion(_row()).next_turns_cursor
    stored["reads"].clear()
    with pytest.raises(CursorFiltersChangedError):
        _discussion(_row(revision=3), cursor=cursor)
    assert stored["reads"] == []


def test_emails_go_to_namespace_admins_only(stored: dict[str, Any]) -> None:
    assert [p.email for p in _discussion(_row()).participants] == ["ana@acme.com", None]
    for refused in (False, None):
        stored["admin"] = refused
        assert [p.email for p in _discussion(_row()).participants] == [None, None]


def test_a_page_lists_the_low_confidence_words_in_its_turns(stored: dict[str, Any]) -> None:
    (span,) = _discussion(_row()).low_confidence_spans
    assert (span.char_start, span.char_end, span.asr_confidence, span.offset_ms) == (
        12,
        14,
        0.4,
        2000,
    )


def test_other_documents_answer_no_discussion_and_unmapped_ones_section(
    stored: dict[str, Any],
) -> None:
    assert _discussion(_row(metadata="{}")) is None
    stored["maps"].clear()
    d = _discussion(
        _row(
            metadata=json.dumps(
                {"ingested_format": "transcript", "source_modified_at": "2026-11-03T14:00:00Z"}
            )
        )
    )
    assert (d.kind, d.time_precision, d.turns, d.title) == ("meeting", "section", [], "Weekly")
    assert d.item_time == WHEN


def _get(**over: Any) -> Any:
    body = KnowledgeGetInput(org="acme", namespace="team", source_uri="zoom://m/1", **over)
    return asyncio.run(document_reads.handle_knowledge_get(body))


def test_turns_are_refused_where_they_cannot_be_placed(stored: dict[str, Any]) -> None:
    with pytest.raises(PastTimeUnsupportedError):
        _get(include_turns=True, revision=1)
    with pytest.raises(PastTimeUnsupportedError):
        _get(turns_cursor="c", known_as_of="2026-11-03T14:00:00Z")
    with pytest.raises(ValidationError) as lines:
        _get(include_turns=True, lines={"start": 1, "end": 2})
    assert lines.value.to_detail()["reason"] == "include_turns_with_lines"
    with pytest.raises(ValidationError) as alone:
        _get(turns_cursor="c")
    assert alone.value.to_detail()["reason"] == "turns_cursor_alone"
    assert stored["reads"] == []  # refused before any read


def test_lines_alone_serve_their_slice_beside_the_discussion(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "# 00:00–00:05: hi\n\nAna: hi\n\nBen: yes"
    plan = SimpleNamespace(marked=False)
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=plan))
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=_row(content=text)))
    out = _get(lines={"start": 3, "end": 3})
    assert (out.content, out.line_count) == ("Ana: hi", 5)
    assert out.discussion.time_precision == "turn" and out.discussion.turns == []
    assert stored["reads"] == [([("team", "zoom://m/1", 2)], False)]  # no turn array read


async def test_a_discussion_read_is_priced_as_its_own_shape(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    shapes = (discussion_hits.DISCUSSION_SHAPE, discussion_hits.TURNS_SHAPE)
    assert set(OP_SHAPE_BUDGETS_P99_MS["knowledge.get"]) == set(shapes)
    plan = SimpleNamespace(marked=False)
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=plan))
    plain = _row(metadata="{}")
    for row, over, shape, turns in (
        (plain, {}, "", None),
        (plain, {"include_turns": True}, "", None),  # no map to read: the op's budget
        (_row(), {}, discussion_hits.DISCUSSION_SHAPE, 0),
        (_row(), {"include_turns": True}, discussion_hits.TURNS_SHAPE, 200),
    ):
        monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))
        note_budget_shape("")
        body = KnowledgeGetInput(org="acme", namespace="team", source_uri="zoom://m/1", **over)
        out = await document_reads.handle_knowledge_get(body)
        served = out.discussion and len(out.discussion.turns)
        assert (current_budget_shape(), served) == (shape, turns)


def _plain_get(monkeypatch: pytest.MonkeyPatch, row: DocumentRow) -> None:
    """A get of `row`, the namespace's own document, with no copy to look for."""
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))


def test_a_stale_cursor_is_refused_before_the_reads_beside_the_map(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _discussion(_row()).next_turns_cursor
    stored["reads"].clear()
    _plain_get(monkeypatch, _row(revision=3))
    started: list[str] = []

    async def page_marks(*args: Any) -> None:
        started.append("marks")

    async def review_rules(*args: Any) -> Any:
        started.append("rules")

    monkeypatch.setattr(document_reads, "_page_marks", page_marks)
    monkeypatch.setattr(document_reads, "_review_rules", review_rules)
    with pytest.raises(CursorFiltersChangedError):
        _get(include_turns=True, turns_cursor=cursor)
    assert started == [] and stored["reads"] == []


def test_a_failed_map_read_leaves_discussion_out_of_a_get_without_turns(
    stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _plain_get(monkeypatch, _row())
    stored["fail"] = RuntimeError("ClickHouse is unavailable")
    degradations.begin()
    out = _get()
    assert out.found and out.content == "x" * 5000 and out.discussion is None
    assert any(n.startswith("knowledge.get: discussion_unread") for n in degradations.current())
    # A get that asked for the turns is not answered as a meeting without any.
    with pytest.raises(RuntimeError):
        _get(include_turns=True)
