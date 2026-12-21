# ruff: noqa: F811 — the `written` and `private_written` fixtures are imported from test_read_receipts and named in signatures
"""Read receipts of a source's copy: a `knowledge.get` that serves one leaves one row of
it where its mirror stores it, with its revision and its source's id, in the private
store; a namespace's own document is receipted from the note its read made."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core.diagnostics import private_work
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import DOCUMENT, SOURCE_COPY, Item, ReceiptedDocument
from tests.unit.test_read_receipts import (  # noqa: F401 — fixture reuse
    MIRROR,
    _receipts_wrapper,
    _run,
    private_written,
    written,
)

SOURCE = str(uuid.uuid4())
STORED = f"drive:plan#{SOURCE}"
INPUT = KnowledgeGetInput(org="acme", namespace="team", source_uri="drive:plan")


def _rows(batches: list[list[dict[str, Any]]]) -> list[tuple[Any, ...]]:
    return [
        (r["kind"], r["namespace"], r["item_key"], r["version"], r["source_id"])
        for rows in batches
        for r in rows
    ]


def _get(monkeypatch: pytest.MonkeyPatch, answer: KnowledgeGetOutput, note: Any) -> None:
    """Run the registered `knowledge.get` with its read stood in: `note` makes the read's
    notes and `answer` is what it serves."""
    from server.operations.registry import OPERATIONS_BY_NAME

    async def _read(_input: Any) -> Any:
        note()
        return answer

    handler = OPERATIONS_BY_NAME["knowledge.get"].handler
    monkeypatch.setattr(_receipts_wrapper(handler), "__wrapped__", _read)
    assert _run(handler, INPUT) is answer


def test_the_item_of_a_copy_names_its_mirror_revision_and_source() -> None:
    out = KnowledgeGetOutput(source_uri="drive:plan", found=True)
    assert rr.knowledge_get_items(INPUT, out) is None  # the namespace's own: its notes
    out._source_copy = ReceiptedDocument(MIRROR, STORED, 4, SOURCE)
    assert rr.knowledge_get_items(INPUT, out) == [
        Item(SOURCE_COPY, MIRROR, STORED, 4, source_id=SOURCE)
    ]


def test_a_fetched_copy_writes_one_private_row_with_its_source(
    monkeypatch: pytest.MonkeyPatch,
    written: list[list[dict[str, Any]]],
    private_written: list[list[dict[str, Any]]],
) -> None:
    """A note the copy's read made under private work is not a second row: the answer
    names the copy, and the copy alone is receipted."""
    out = KnowledgeGetOutput(source_uri="drive:plan", found=True)
    out._source_copy = ReceiptedDocument(MIRROR, STORED, 4, SOURCE)

    def note() -> None:
        with private_work():
            rr.note_document(MIRROR, STORED, revision=4)

    _get(monkeypatch, out, note)
    assert written == []
    assert _rows(private_written) == [(SOURCE_COPY, MIRROR, STORED, 4, SOURCE)]


def test_a_namespace_s_own_document_is_receipted_from_its_note(
    monkeypatch: pytest.MonkeyPatch,
    written: list[list[dict[str, Any]]],
    private_written: list[list[dict[str, Any]]],
) -> None:
    out = KnowledgeGetOutput(source_uri="doc://a", found=True)
    _get(monkeypatch, out, lambda: rr.note_document("team", "doc://a", revision=3))
    assert private_written == []
    assert _rows(written) == [(DOCUMENT, "team", "doc://a", 3, "")]
