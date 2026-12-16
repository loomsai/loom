"""`knowledge.list holds_hidden_text` and `hidden_not_checked`: the predicate run on
clickhouse-local against the real table, and the hidden-text fields of a list row.

A defect these fail on: a document whose only marks are labelled slides listed as holding
hidden text, a text document or a checked one listed as not checked, a synced document's
format not read from its metadata, the two filters not both applied, a filter that a
folder listing accepts, or a preview that shows a passage readers do not get."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import list_living
from server.knowledge.app.document_reads import _hidden_fields
from server.knowledge.domain import hidden_text
from server.knowledge.domain.list_filters import combination_fault
from server.knowledge.store import documents
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

TEXT = "Visible start. Hidden words. Visible end."
HIDDEN = "Hidden words."


def _span(reason: str, text: str = HIDDEN) -> hidden_text.HiddenSpan:
    start = TEXT.index(text)
    return hidden_text.HiddenSpan(
        hidden_text.passage_sha256(text), reason, "paragraph 1", start, start + len(text)
    )


WHITE = hidden_text.spans_json([_span("low_contrast")], checked=True)
SLIDE = hidden_text.spans_json([_span("hidden_slide")], checked=True)
NONE = hidden_text.spans_json([], checked=True)


def _doc(uri: str, fmt: str, checked: int, hidden_json: str, metadata: str = "{}") -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, format,"
        f" hidden_checked, hidden_json, metadata) VALUES ('o', 'n', '{uri}', 't', 1, '{fmt}',"
        f" {checked}, '{hidden_json}', '{metadata}')"
    )


SETUP = [
    ddl("documents"),
    _doc("white", "docx", 1, WHITE),
    _doc("slide", "pptx", 1, SLIDE),
    _doc("clean", "pdf", 1, NONE),
    _doc("old-docx", "docx", 0, ""),
    _doc("old-synced", "", 0, "", '{"ingested_format": "html"}'),
    _doc("text", "markdown", 0, ""),
    _doc("synced-text", "", 0, ""),
]


def _listed(*hidden: documents.HiddenFilter) -> list[str]:
    params: dict[str, Any] = {}
    where = documents.hidden_sql(params, hidden)
    rows = run(
        SETUP,
        f"SELECT source_uri FROM loom.documents FINAL WHERE 1{where} ORDER BY source_uri",
        params,
    )
    return [r["source_uri"] for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_filters_keep_the_documents_they_name_and_compose() -> None:
    assert _listed("holds") == ["white"]
    assert _listed("not_checked") == ["old-docx", "old-synced"]
    assert _listed("holds", "not_checked") == []
    assert len(_listed()) == len(SETUP) - 1


def test_the_filters_come_from_the_request_and_a_folder_listing_refuses_them() -> None:
    base = {"org": "o", "namespace": "n"}
    assert list_living.hidden_filters(KnowledgeListInput(**base)) == ()
    asked = KnowledgeListInput(**base, holds_hidden_text=True, hidden_not_checked=True)
    assert list_living.hidden_filters(asked) == ("holds", "not_checked")
    for field in ("holds_hidden_text", "hidden_not_checked"):
        assert combination_fault({"delimiter", field}) == ("delimiter", field)


def _row(**kw: Any) -> dict[str, Any]:
    return {
        "content_preview": TEXT,
        "format": "docx",
        "hidden_checked": 1,
        "hidden_json": WHITE,
    } | kw


def test_a_rows_preview_stops_before_a_passage_readers_do_not_get() -> None:
    fields = _hidden_fields(_row())  # type: ignore[arg-type]
    assert fields == {
        "content_preview": "Visible start.",
        "hidden_checked": True,
        "holds_hidden_text": True,
        "hidden_new_since_review": False,
        "hidden_reviewed_by": "",
    }
    shown = _hidden_fields(_row(hidden_visible=[_span("low_contrast").passage_sha256]))  # type: ignore[arg-type]
    assert shown["content_preview"] == TEXT
    # a labelled slide is served: the preview keeps it and nothing is held back
    slide = _hidden_fields(_row(format="pptx", hidden_json=SLIDE))  # type: ignore[arg-type]
    assert (slide["content_preview"], slide["holds_hidden_text"]) == (TEXT, False)
    assert slide["hidden_checked"] is None  # not a format the check covers


def test_a_passage_added_since_the_review_is_named_on_the_row() -> None:
    passage = _span("low_contrast").passage_sha256
    reviewed = _row(hidden_visible_by="human:dana", hidden_reviewed=[passage])
    assert _hidden_fields(reviewed)["hidden_new_since_review"] is False  # type: ignore[arg-type]
    arrived = _row(hidden_visible_by="human:dana", hidden_reviewed=[])
    fields = _hidden_fields(arrived)  # type: ignore[arg-type]
    assert (fields["hidden_new_since_review"], fields["hidden_reviewed_by"]) == (True, "human:dana")
    # a synced document is checked when its metadata names a checked format
    synced = _row(format="", ingested_format="html", hidden_checked=0, hidden_json="")
    assert _hidden_fields(synced)["hidden_checked"] is False  # type: ignore[arg-type]
