"""`build_document_row` keeps a row's hidden spans only with the text they were cut
over (HD7): a row built from `existing` with other text and no spans of its own stores
none; the same text carries them; a write that names its own spans stores those. A
person's review of the passages (`hidden_visible`, by whom, when, and what it saw) is
sticky: every write keeps it, and a Postgres head keeps it as ClickHouse does.

A defect these fail on: spans kept over other text, or a write, a sync, a delete or a
restore that drops a person's choice, so the passages they showed are hidden again."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.hidden_text import Part, join_parts, spans_json
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import pg_documents
from server.knowledge.store.documents import (
    DocumentInsertRow,
    DocumentRow,
    build_document_row,
    row_of,
)

RENDERED = join_parts([Part("Visible."), Part("Hidden.", "vanish", "paragraph 2")])
SPANS = spans_json(RENDERED.spans, checked=True)


def _existing(**over: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "source_uri": "docs/guide.docx",
        "doc_id": "00000000-0000-0000-0000-000000000001",
        "title": "Guide",
        "content": RENDERED.content,
        "version": 7,
        "revision": 2,
        "ingested_at": datetime(2026, 9, 19, tzinfo=UTC),
        "hidden_checked": 1,
        "hidden_json": SPANS,
    }
    return DocumentRow(**{**base, **over})


def test_the_same_text_carries_its_spans() -> None:
    row = build_document_row(_existing(), version=8, tags=["moved"])
    assert (row["hidden_json"], row["hidden_checked"]) == (SPANS, 1)


def test_other_text_drops_the_spans_of_the_text_it_replaces() -> None:
    row = build_document_row(_existing(), version=8, content="Rewritten text.")
    assert (row["hidden_json"], row["hidden_checked"]) == ("", 0)


def test_other_text_with_its_own_spans_stores_those() -> None:
    other = join_parts([Part("New."), Part("Other hidden.", "low_contrast")])
    own = spans_json(other.spans, checked=True)
    row = build_document_row(
        _existing(), version=8, content=other.content, hidden_json=own, hidden_checked=1
    )
    assert (row["hidden_json"], row["hidden_checked"]) == (own, 1)


def test_a_text_write_over_a_prior_row_stores_only_the_spans_it_names() -> None:
    fresh = build_document_row(
        prior=_existing(),
        org="acme",
        namespace="team",
        source_uri="docs/guide.docx",
        content=RENDERED.content,
        version=8,
    )
    assert (fresh["hidden_json"], fresh["hidden_checked"]) == ("", 0)
    named = build_document_row(
        prior=_existing(),
        org="acme",
        namespace="team",
        source_uri="docs/guide.docx",
        content=RENDERED.content,
        version=8,
        hidden_json=SPANS,
        hidden_checked=1,
    )
    assert (named["hidden_json"], named["hidden_checked"]) == (SPANS, 1)


def test_a_tombstone_of_the_row_carries_its_spans_with_its_text() -> None:
    row = build_document_row(_existing(), version=8, superseded_at=datetime(2026, 9, 20))
    assert row["hidden_json"] == SPANS


REVIEW: dict[str, Any] = {
    "hidden_visible": [RENDERED.spans[0].passage_sha256],
    "hidden_visible_by": "human:dana",
    "hidden_visible_at": datetime(2026, 9, 19, 12, 30, 5, 250_000),
    "hidden_reviewed": [RENDERED.spans[0].passage_sha256],
}


def _text_write(prior: DocumentRow, **over: Any) -> DocumentInsertRow:
    return build_document_row(
        prior=prior,
        org="acme",
        namespace="team",
        source_uri="docs/guide.docx",
        content="Rewritten text.",
        version=8,
        **over,
    )


def _restore(prior: DocumentRow) -> DocumentInsertRow:
    deleted = build_document_row(prior, version=8, superseded_at=datetime(2026, 9, 20))
    return build_document_row(row_of(deleted), version=9, superseded_at=None)


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(_text_write, id="upsert"),
        pytest.param(lambda d: _text_write(d, actor=SYNC_WORKER_ACTOR), id="sync"),
        pytest.param(lambda d: build_document_row(d, version=8, tags=["moved"]), id="edit"),
        pytest.param(
            lambda d: build_document_row(d, version=8, superseded_at=datetime(2026, 9, 20)),
            id="delete",
        ),
        pytest.param(_restore, id="restore"),
    ],
)
def test_every_write_keeps_a_persons_review(
    write: Callable[[DocumentRow], DocumentInsertRow],
) -> None:
    row = write(_existing(**REVIEW))
    assert {c: row[c] for c in REVIEW} == REVIEW  # type: ignore[literal-required]


def test_a_postgres_head_keeps_the_review_to_the_second() -> None:
    row = build_document_row(_existing(**REVIEW), version=8)

    stored = pg_documents.decode_row(pg_documents.encode_row(row))

    # Whole seconds, the precision a head keeps of every time it stores.
    assert stored["hidden_visible_at"] == REVIEW["hidden_visible_at"].replace(microsecond=0)
    assert {c: stored[c] for c in ("hidden_visible", "hidden_visible_by", "hidden_reviewed")} == {
        c: REVIEW[c] for c in ("hidden_visible", "hidden_visible_by", "hidden_reviewed")
    }
    assert row_of(stored).hidden_visible_at == stored["hidden_visible_at"]  # type: ignore[arg-type]
