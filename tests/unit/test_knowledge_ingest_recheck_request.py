"""`knowledge.ingest recheck_hidden`: the job it queues to check a live document for hidden
text from its stored original, and what it refuses before queueing one.

A defect these fail on: a request with both or neither of an upload and the recheck
accepted, a recheck that drops an upload's fields it was sent, a recheck queued while an older build still serves, a job for a document with
no original or one no extraction checks, or a job that carries the caller's identity or
lets a newer revision be overwritten."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_knowledge import KnowledgeIngestInput
from server.knowledge.app import hidden_visible, ingest, ingest_jobs
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow

LIVE = DocumentRow(
    org="o",
    namespace="n",
    source_uri="doc://a",
    doc_id="d",
    content="text",
    format="docx",
    blob_path="b" * 64,
    original_filename="a.docx",
    blob_content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    title="A",
    tags=["t"],
    metadata='{"k": "v"}',
    revision=4,
    version=9,
    agent="syncer",
    user_id="u",
    session_id="s",
    actor="worker:source-sync",
    source_class="imported",
    ingested_at=datetime(2026, 5, 1),
)


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def fleet() -> None:
        return None

    async def submit(row: dict[str, Any]) -> None:
        rows.append(row)

    monkeypatch.setattr(hidden_visible, "require_fleet", fleet)
    monkeypatch.setattr(ingest_jobs, "submit", submit)
    return rows


def _live(monkeypatch: pytest.MonkeyPatch, row: DocumentRow | None) -> None:
    async def get_one(*_: Any, **__: Any) -> DocumentRow | None:
        return row

    monkeypatch.setattr(documents_repo, "get_one", get_one)


def _input(**kw: Any) -> KnowledgeIngestInput:
    return KnowledgeIngestInput(
        **({"org": "o", "namespace": "n", "source_uri": "doc://a", "recheck_hidden": True} | kw)
    )


@pytest.mark.parametrize("asked", [{"upload_id": "u" * 8}, {"recheck_hidden": False}])
async def test_both_or_neither_of_an_upload_and_the_recheck_is_refused(
    queued: list[dict[str, Any]], asked: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError) as refused:
        await ingest.handle_knowledge_ingest(_input(**asked))
    assert refused.value.extra["reason"] == "upload_or_recheck"
    assert queued == []


async def test_a_recheck_sent_with_an_uploads_fields_is_refused(
    monkeypatch: pytest.MonkeyPatch, queued: list[dict[str, Any]]
) -> None:
    _live(monkeypatch, LIVE)

    with pytest.raises(ValidationError) as refused:
        await ingest.handle_knowledge_ingest(
            _input(expected_revision=3, title="B", tags=[], options={"format": "pdf"})
        )

    assert refused.value.extra["reason"] == "recheck_fields"
    assert refused.value.extra["fields"] == ["expected_revision", "options", "tags", "title"]
    assert queued == []
    # the caller's identity and an empty upload_id are no upload's
    await ingest.handle_knowledge_ingest(_input(agent="cli", session_id="s2", upload_id=""))
    assert len(queued) == 1


async def test_the_job_carries_the_documents_identity_and_its_revision(
    monkeypatch: pytest.MonkeyPatch, queued: list[dict[str, Any]]
) -> None:
    _live(monkeypatch, LIVE)

    out = await ingest.handle_knowledge_ingest(_input())

    [row] = queued
    assert (out.state, out.ingestion_id, out.source_uri) == (
        "pending",
        row["ingestion_id"],
        LIVE.source_uri,
    )
    assert json.loads(row["options"]) == {
        "format": "docx",
        "recheck_hidden": True,
        "rendering": "blocks",
    }
    expected = {
        "upload_id": "",
        "sha256": LIVE.blob_path,
        "filename": LIVE.original_filename,
        "expected_revision": 4,
        "agent": "syncer",
        "user_id": "u",
        "session_id": "s",
        "actor": "worker:source-sync",
        "source_class": "imported",
        "metadata": LIVE.metadata,
    }
    assert {k: row[k] for k in expected} == expected

    # a synced document is re-rendered as markdown, its format read from its metadata
    _live(
        monkeypatch,
        LIVE.model_copy(update={"format": "", "metadata": '{"ingested_format": "html"}'}),
    )
    await ingest.handle_knowledge_ingest(_input())
    assert json.loads(queued[-1]["options"])["rendering"] == "markdown"
    assert json.loads(queued[-1]["options"])["format"] == "html"


@pytest.mark.parametrize(
    ("row", "error", "reason"),
    [
        (None, NotFoundError, None),
        (LIVE.model_copy(update={"format": "markdown"}), ValidationError, "not_extracted"),
        (LIVE.model_copy(update={"blob_path": ""}), PreconditionFailedError, "no_original"),
        (
            LIVE.model_copy(update={"blob_erased_at": datetime(2026, 5, 2)}),
            PreconditionFailedError,
            "no_original",
        ),
    ],
)
async def test_a_document_that_cannot_be_rechecked_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    queued: list[dict[str, Any]],
    row: DocumentRow | None,
    error: type[Exception],
    reason: str | None,
) -> None:
    _live(monkeypatch, row)
    with pytest.raises(error) as refused:
        await ingest.handle_knowledge_ingest(_input())
    if reason:
        assert refused.value.extra["reason"] == reason  # type: ignore[attr-defined]
    assert queued == []


async def test_a_recheck_waits_for_the_whole_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """An older worker would publish the recheck's job as a new revision."""

    async def behind(*_: Any) -> bool:
        return False

    monkeypatch.setattr(hidden_visible.machines, "fleet_at", behind)
    monkeypatch.setattr(hidden_visible, "get_client", lambda: object())
    _live(monkeypatch, LIVE)
    with pytest.raises(OverloadedError) as refused:
        await ingest.handle_knowledge_ingest(_input())
    assert refused.value.extra["reason"] == "rollout_incomplete"
