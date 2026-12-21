"""`knowledge.list` names a transcript's meeting topic: read from the turn map of the
row's revision in one read for the page, none for a page without a transcript, and a
failed read lists the page with no topic and says so in `degraded`."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

import pytest

from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import document_reads, source_listing
from server.knowledge.store import discussion_turns
from server.knowledge.store.documents import DocumentListRow
from server.observability import degradations

AT = datetime(2026, 11, 3, 14, 0)


def _row(uri: str, *, fmt: str = "transcript", revision: int | None = 2) -> DocumentListRow:
    row: dict[str, Any] = {
        "namespace": "team",
        "source_uri": uri,
        "title": "Meeting 2026-11-03 14:00",
        "tags": [],
        "ingested_at": AT,
        "superseded_at": None,
        "chunk_count": 1,
        "ingested_format": fmt,
        "version": 1,
        "content_sha256": "h",
    }
    if revision is not None:
        row["revision"] = revision
    return cast(DocumentListRow, row)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[str, str, int]]]:
    asked: list[list[tuple[str, str, int]]] = []

    async def topics(org: str, keys: Sequence[tuple[str, str, int]], **_: Any) -> dict[Any, str]:
        asked.append(sorted(keys))
        return {k: "Weekly sync" for k in keys if k[1] == "zoom://m/1" and k[2] == 2}

    monkeypatch.setattr(discussion_turns, "topics", topics)
    return asked


async def test_a_transcript_row_names_the_topic_of_its_revision_s_map(
    reads: list[list[tuple[str, str, int]]],
) -> None:
    page = [_row("zoom://m/1"), _row("zoom://m/2"), _row("notes.pdf", fmt="pdf")]
    topics = await document_reads._list_topics("acme", page)
    assert topics == {("team", "zoom://m/1"): "Weekly sync"}
    assert reads == [[("team", "zoom://m/1", 2), ("team", "zoom://m/2", 2)]]
    input = KnowledgeListInput(org="acme", namespace="team", fields=["title"])
    facts = document_reads.ListFacts(topics=topics)
    rows = [r.model_dump() for r in document_reads.list_entries(page, input, facts)]
    # A topic comes with a projected row whatever `fields` names; a row without one has no key.
    assert rows[0]["topic"] == "Weekly sync"
    assert "topic" not in rows[1] and "topic" not in rows[2]


async def test_a_page_without_a_transcript_reads_no_topic(
    reads: list[list[tuple[str, str, int]]],
) -> None:
    # A row of a deleted-only list carries no revision.
    page = [_row("notes.pdf", fmt="pdf"), _row("gone", revision=None)]
    assert await document_reads._list_topics("acme", page) == {}
    assert reads == []


async def test_a_source_s_copy_names_the_topic_of_its_map_in_the_mirror(
    reads: list[list[tuple[str, str, int]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored copy of a transcript (a Drive Meet export in a mirrored
    source) lists no topic, or its map is read at the address it is served at rather than
    the one it is stored at."""

    class _Item:
        namespace = "team"
        candidate = {"namespace": "mirror", "source_uri": "zoom://m/1"}
        document = {"dated_at": AT, "version": 1, "revision": 2, "content_sha256": "h"}

    monkeypatch.setattr(source_listing, "_family", lambda item: ("team", "zoom://m/copy"))
    stored = {"title": "Planner sync", "tags": [], "ingested_at": AT, "chunk_count": 1}
    copy = source_listing._public({**stored, "ingested_format": "transcript"}, _Item())  # type: ignore[arg-type]
    # Served as text no extraction checks, read where it is stored.
    assert copy["ingested_format"] == ""
    assert copy["stored_at"] == ("mirror", "zoom://m/1")
    assert copy["stored_format"] == "transcript"
    pdf = source_listing._public({**stored, "ingested_format": "pdf"}, _Item())  # type: ignore[arg-type]
    assert pdf["stored_format"] == "pdf"
    topics = await document_reads._list_topics("acme", [copy, pdf])
    assert topics == {("team", "zoom://m/copy"): "Weekly sync"}
    assert reads == [[("mirror", "zoom://m/1", 2)]]


async def test_a_failed_read_lists_no_topic_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(org: str, keys: Any, **_: Any) -> dict[Any, str]:
        raise ConnectionError("ch down")

    monkeypatch.setattr(discussion_turns, "topics", down)
    with degradations.scoped() as notes:
        assert await document_reads._list_topics("acme", [_row("zoom://m/1")]) == {}
    assert any("topics_unread" in str(n) for n in notes)
