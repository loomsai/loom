# ruff: noqa: F811 — the `written` and `private_written` fixtures are imported from test_read_receipts and named in signatures
"""Read receipts of list reads: `knowledge.list` and `memory.list` leave one row per entry
listed, a listed source's copy where its mirror stores it with its source's id, and a
count or an empty page none."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from server.core import request_work
from server.knowledge.api.models_knowledge import KnowledgeListInput, KnowledgeListOutput
from server.knowledge.app import document_reads, source_listing
from server.knowledge.store.documents import DocumentListRow
from server.memory.api.models_crud import MemoryListInput, MemoryListOutput
from server.memory.app import after_write
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import LIST_ENTRY, Item
from tests.unit.test_read_receipts import (  # noqa: F401 — fixture reuse
    MIRROR,
    _receipts_wrapper,
    _run,
    private_written,
    written,
)

AT = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
SOURCE = str(uuid.uuid4())


def _row(uri: str, **fields: Any) -> DocumentListRow:
    return cast(
        DocumentListRow,
        {
            "namespace": "team",
            "source_uri": uri,
            "title": uri,
            "tags": [],
            "ingested_at": AT,
            "superseded_at": None,
            "chunk_count": 1,
            "version": 1,
            "content_sha256": "h",
            **fields,
        },
    )


def _copy(monkeypatch: pytest.MonkeyPatch) -> DocumentListRow:
    """A source's copy as the mirror leg lists it: served at the family address, its tags
    without the source's, stored in the mirror at the address the source's id ends."""

    class _Item:
        namespace = "team"
        candidate = {"namespace": MIRROR, "source_uri": f"drive:plan#{SOURCE}"}
        document = {"dated_at": AT, "version": 4, "revision": 6, "content_sha256": "h"}

    monkeypatch.setattr(source_listing, "_family", lambda item: ("team", "drive:plan"))
    stored = {
        "title": "Plan",
        "tags": [f"source-id:{SOURCE}", "roadmap"],
        "ingested_at": AT,
        "chunk_count": 1,
    }
    return source_listing._public(stored, _Item())  # type: ignore[arg-type]


def _rows(batches: list[list[dict[str, Any]]]) -> list[tuple[Any, ...]]:
    return [
        (r["kind"], r["namespace"], r["item_key"], r["version"], r["source_id"])
        for rows in batches
        for r in rows
    ]


def _served(monkeypatch: pytest.MonkeyPatch, op: str, input: Any, answer: Any) -> None:
    """Run the registered op `op` with its read stood in by `answer`."""
    from server.operations.registry import OPERATIONS_BY_NAME

    async def _read(_input: Any) -> Any:
        return answer

    handler = OPERATIONS_BY_NAME[op].handler
    monkeypatch.setattr(_receipts_wrapper(handler), "__wrapped__", _read)
    assert _run(handler, input) is answer


def test_a_listed_copy_names_where_it_is_stored_and_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = _copy(monkeypatch)
    assert copy["tags"] == ["roadmap"]  # served without its source's tag
    page = [_row("doc://a", revision=3), copy, _row("doc://b")]
    input = KnowledgeListInput(org="acme", namespace="team")
    out = KnowledgeListOutput(
        rows=document_reads.list_entries(page, input, document_reads.ListFacts())
    )
    assert rr.knowledge_list_items(input, out) == [
        Item(LIST_ENTRY, "team", "doc://a", 3),
        Item(LIST_ENTRY, MIRROR, f"drive:plan#{SOURCE}", 6, source_id=SOURCE),
        Item(LIST_ENTRY, "team", "doc://b", 0),
    ]
    # never on the wire
    assert "_receipt" not in out.rows[1].model_dump()


def test_a_knowledge_list_writes_a_row_for_each_entry_and_a_copy_goes_private(
    monkeypatch: pytest.MonkeyPatch,
    written: list[list[dict[str, Any]]],
    private_written: list[list[dict[str, Any]]],
) -> None:
    """Three rows listed, one a source's copy: three rows, each with its revision and its
    source's id ('' for the namespace's own). The copy is held under a mirror's name, so
    the answer goes whole to the private store."""
    page = [_row("doc://a", revision=3), _copy(monkeypatch), _row("doc://b", revision=1)]
    input = KnowledgeListInput(org="acme", namespace="team")
    out = KnowledgeListOutput(
        rows=document_reads.list_entries(page, input, document_reads.ListFacts())
    )
    _served(monkeypatch, "knowledge.list", input, out)
    assert written == []
    assert _rows(private_written) == [
        (LIST_ENTRY, "team", "doc://a", 3, ""),
        (LIST_ENTRY, MIRROR, f"drive:plan#{SOURCE}", 6, SOURCE),
        (LIST_ENTRY, "team", "doc://b", 1, ""),
    ]


def _entries(*keys: str) -> MemoryListOutput:
    return MemoryListOutput.model_validate(
        {
            "entries": [
                {
                    "memory_key": key,
                    "memory_type": "semantic",
                    "confidence": 1.0,
                    "version": 10 + at,
                    "created_at": AT,
                }
                for at, key in enumerate(keys)
            ],
            "truncated": False,
            "total": len(keys),
        }
    )


def test_a_memory_list_writes_a_row_for_each_entry(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    input = MemoryListInput(org="acme", namespace="team", agent="codex")
    _served(monkeypatch, "memory.list", input, _entries("deploy/window", "deploy/owner"))
    assert _rows(written) == [
        (LIST_ENTRY, "team", "deploy/window", 10, ""),
        (LIST_ENTRY, "team", "deploy/owner", 11, ""),
    ]


@pytest.mark.parametrize("answer", ["count_only", "unchanged"])
def test_a_count_or_an_unchanged_poll_writes_none(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]], answer: str
) -> None:
    input = MemoryListInput(org="acme", namespace="team", agent="codex", count_only=True)
    out = MemoryListOutput(entries=[], truncated=False, total=4, unchanged=answer == "unchanged")
    _served(monkeypatch, "memory.list", input, out)
    assert written == []


def test_a_list_in_a_marked_request_writes_only_private_rows(
    monkeypatch: pytest.MonkeyPatch,
    written: list[list[dict[str, Any]]],
    private_written: list[list[dict[str, Any]]],
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    async def _read(_input: Any) -> Any:
        assert request_work.mark_mirrored()
        return _entries("deploy/window")

    handler = OPERATIONS_BY_NAME["memory.list"].handler
    monkeypatch.setattr(_receipts_wrapper(handler), "__wrapped__", _read)

    async def _go() -> None:
        with request_work.bind(request_work.RequestWork()):
            await handler(MemoryListInput(org="acme", namespace="team", agent="codex"))
        await after_write.drain()

    asyncio.run(_go())
    assert written == []
    assert _rows(private_written) == [(LIST_ENTRY, "team", "deploy/window", 10, "")]
