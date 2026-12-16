"""`knowledge.hidden_text_new`: a hidden passage that arrives in a document after a person
chose which of its passages agents read is audited once, by hash and reason.

A defect these fail on: no audit row for a new passage, a row for a passage present at
the review, a second row when a later write keeps the same unreviewed passage, a row on a
document no person reviewed, or a row that holds passage text."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.knowledge.app import document_effects
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.domain import hidden_text
from server.knowledge.store.documents import DocumentRow

OLD, NEW = "An old white line.", "A new white line."
TEXT = f"Intro. {OLD} Middle. {NEW}"


def _span(text: str, reason: str) -> hidden_text.HiddenSpan:
    start = TEXT.index(text)
    return hidden_text.HiddenSpan(
        hidden_text.passage_sha256(text), reason, "paragraph 1", start, start + len(text)
    )


SPAN_OLD, SPAN_NEW = _span(OLD, "low_contrast"), _span(NEW, "vanish")


def _row(*spans: hidden_text.HiddenSpan, by: str = "human:dana", revision: int = 3) -> DocumentRow:
    return DocumentRow(
        org="o",
        namespace="n",
        source_uri="doc://a",
        doc_id="d",
        content=TEXT,
        hidden_checked=1,
        hidden_json=hidden_text.spans_json(spans, checked=True),
        hidden_visible_by=by,
        hidden_reviewed=[SPAN_OLD.passage_sha256],
        revision=revision,
        version=revision,
        ingested_at=datetime(2026, 5, 1),
    )


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def emit(event: str, **kw: Any) -> None:
        rows.append({"event": event, **kw})

    monkeypatch.setattr(document_effects.audit, "emit", emit)
    return rows


async def _published(prior: DocumentRow | None, row: DocumentRow) -> None:
    ctx = WriteContext("o", "n", "doc://a", "knowledge.ingest", "user:writer", prior, row)
    await document_effects._audit_new_hidden(ctx)


async def test_a_passage_that_arrived_after_the_review_is_audited_once(
    audited: list[dict[str, Any]],
) -> None:
    await _published(_row(SPAN_OLD), _row(SPAN_OLD, SPAN_NEW, revision=4))

    assert audited == [
        {
            "event": "knowledge.hidden_text_new",
            "org": "o",
            "namespace": "n",
            "actor": "user:writer",
            "subject": {
                "source_uri": "doc://a",
                "revision": 4,
                "passages": [SPAN_NEW.passage_sha256],
                "reasons": ["vanish"],
            },
        }
    ]
    assert NEW not in repr(audited)

    # a later write that keeps the same unreviewed passage audits nothing more
    await _published(_row(SPAN_OLD, SPAN_NEW, revision=4), _row(SPAN_OLD, SPAN_NEW, revision=5))
    assert len(audited) == 1


async def test_no_row_for_a_reviewed_passage_or_an_unreviewed_document(
    audited: list[dict[str, Any]],
) -> None:
    await _published(None, _row(SPAN_OLD))  # present at the review
    await _published(None, _row(SPAN_OLD, SPAN_NEW, by=""))  # nobody reviewed the document
    await _published(_row(SPAN_OLD, SPAN_NEW), _row(SPAN_OLD))  # a passage went away
    assert audited == []
