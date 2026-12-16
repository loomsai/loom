"""A document the sync worker wrote keeps the `source:*` tags and the `source_*`
metadata the worker gave it: another writer that keeps the worker as the author (a tag
edit, a re-save of the same text) cannot add, drop or change one. A caller's own
documents take any tags and metadata."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import writes as kh
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR, SYNC_WORKER_ACTOR
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.memory.domain.provenance import pipeline_actor
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_row_builder import _capture_inserts, _doc, _FakeEmbedder

# The single-document writes, each with its input model.
RESAVES = pytest.mark.parametrize(
    ("model", "handler"),
    [
        (KnowledgeAddInput, kh.handle_knowledge_add),
        (KnowledgeUpsertInput, kh.handle_knowledge_upsert),
    ],
    ids=["add", "upsert"],
)

WORKER_DOC = {"actor": SYNC_WORKER_ACTOR, "tags": ["source:decks", "team:db"], "blob_path": ""}


def _prior(monkeypatch: pytest.MonkeyPatch, **over: Any) -> None:
    async def _get_one(*a: Any, **kw: Any) -> Any:
        return _doc(**over)

    async def _get_many(*a: Any, **kw: Any) -> Any:
        return [_doc(**over)]

    async def _chunks(batch: Any, *, ch: Any = None) -> int:
        return len(batch)

    monkeypatch.setattr(documents_repo, "get_one", _get_one)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", _get_many)
    monkeypatch.setattr(knowledge_repo, "insert_chunks", _chunks)
    monkeypatch.setattr(kh, "get_embedder", lambda: _FakeEmbedder())


def _retag(tags: list[str]) -> Any:
    body = KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri="doc-a", tags=tags)
    return kh.handle_knowledge_update_metadata(body)


def _resave(tags: list[str], content: str = "body text") -> Any:
    entry = {"source_uri": "doc-a", "title": "Old title", "content": content, "tags": tags}
    return kh.handle_knowledge_bulk_add(
        KnowledgeBulkAddInput(org="o", namespace="n", entries=[entry])
    )


@pytest.mark.parametrize("tags", [["team:db"], ["source:decks", "source:other", "team:db"]])
def test_a_tag_edit_of_a_worker_document_cannot_change_its_source_tags(
    monkeypatch: pytest.MonkeyPatch, tags: list[str]
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_DOC)
    with pytest.raises(ValidationError) as e:
        asyncio.run(_retag(tags))
    assert e.value.to_detail()["code"] == "SOURCE_TAGS_LOCKED"
    assert rows == []


def test_a_tag_edit_of_a_worker_document_may_change_its_other_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_DOC)
    asyncio.run(_retag(["source:decks", "team:storage"]))
    assert rows[0]["tags"] == ["source:decks", "team:storage"]


def test_a_callers_own_document_takes_any_source_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, actor="human:alice", tags=["t"])
    asyncio.run(_retag(["source:decks"]))
    assert rows[0]["tags"] == ["source:decks"]


def test_a_resave_keeping_the_worker_as_author_cannot_change_source_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_DOC)
    for tags in (["team:db"], ["source:decks", "source:other"]):
        with pytest.raises(ValidationError, match="source:\\* tags belong to the sync"):
            asyncio.run(_resave(tags))
    assert rows == []
    # The same source tags pass, and new text makes the writer the author.
    asyncio.run(_resave(["source:decks"]))
    asyncio.run(_resave(["team:db"], content="new text"))
    assert [r["actor"] for r in rows] == [SYNC_WORKER_ACTOR, ""]


def test_the_sync_worker_itself_may_change_its_source_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_DOC)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        asyncio.run(_retag(["source:renamed"]))
    assert rows[0]["tags"] == ["source:renamed"]


def _stub_upsert_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _one_live_chunk(*a: Any, **kw: Any) -> int:
        return 1  # the document is live, so upsert reads it as the prior

    async def _no_duplicate(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", _one_live_chunk)
    monkeypatch.setattr(knowledge_repo, "find_doc_by_content_sha256", _no_duplicate)


@RESAVES
def test_an_add_or_upsert_resave_cannot_change_source_tags(
    monkeypatch: pytest.MonkeyPatch, model: Any, handler: Any
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_DOC)
    _stub_upsert_reads(monkeypatch)
    for tags in (["team:db"], ["source:decks", "source:other"]):
        body = model(
            org="o",
            namespace="n",
            source_uri="doc-a",
            title="Old title",
            content="body text",
            tags=tags,
        )
        with pytest.raises(ValidationError) as e:
            asyncio.run(handler(body))
        assert e.value.to_detail()["code"] == "SOURCE_TAGS_LOCKED"
    assert rows == []


def test_a_bulk_add_with_one_locked_entry_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_DOC)
    embedded: list[str] = []

    class _Recording(_FakeEmbedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            embedded.extend(texts)
            return await super().embed_many(texts)

    monkeypatch.setattr(kh, "get_embedder", lambda: _Recording())
    entries = [
        {"source_uri": "doc-b", "title": "B", "content": "beta", "tags": []},
        {"source_uri": "doc-a", "title": "Old title", "content": "body text", "tags": []},
    ]
    with pytest.raises(ValidationError):
        asyncio.run(
            kh.handle_knowledge_bulk_add(
                KnowledgeBulkAddInput(org="o", namespace="n", entries=entries)
            )
        )
    assert rows == [] and embedded == []


@RESAVES
def test_an_add_or_upsert_resave_with_the_same_source_tags_passes(
    monkeypatch: pytest.MonkeyPatch, model: Any, handler: Any
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_DOC)
    _stub_upsert_reads(monkeypatch)

    async def _one(*a: Any, **kw: Any) -> int:
        return 1

    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", _one)
    monkeypatch.setattr(knowledge_repo, "count_matching_chunk_hashes", _one)
    body = model(
        org="o",
        namespace="n",
        source_uri="doc-a",
        title="Old title",
        content="body text",
        tags=["source:decks", "team:storage"],
    )
    asyncio.run(handler(body))
    [row] = [r for r in rows if r["source_uri"] == "doc-a"]
    assert row["tags"] == ["source:decks", "team:storage"]
    assert row["actor"] == SYNC_WORKER_ACTOR  # the same text keeps the worker as author


# What the worker of an assigned source records on its copy: a search hit of the copy
# says where it came from (`synced_from`) out of these keys.
RECORDED = {
    "source_name": "decks",
    "source_revision": "r1",
    "source_document_id": "page-1",
    "source_link": "https://pages.example.com/page-1",
    "source_worker_subject": "sa:fleet:scout",
}
WORKER_COPY = {**WORKER_DOC, "metadata": json.dumps({**RECORDED, "ingested_format": "markdown"})}
# Each changes what the sync recorded: another link, another uploader, one key dropped,
# every key dropped, a key the sync did not write.
FORGED = [
    {**RECORDED, "source_link": "https://elsewhere.example.com/x"},
    {**RECORDED, "source_worker_subject": "sa:other"},
    {k: v for k, v in RECORDED.items() if k != "source_revision"},
    {},
    {**RECORDED, "source_modified_at": "2031-02-03T04:05:06+00:00"},
]
FORGERIES = pytest.mark.parametrize(
    "metadata", FORGED, ids=["link", "uploader", "one-dropped", "all-dropped", "one-added"]
)


def _copy_resave(content: str, metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_uri": "doc-a",
        "title": "Old title",
        "content": content,
        "tags": ["source:decks"],
        "metadata": metadata,
    }


@RESAVES
@FORGERIES
def test_an_add_or_upsert_resave_cannot_change_source_metadata(
    monkeypatch: pytest.MonkeyPatch, model: Any, handler: Any, metadata: dict[str, Any]
) -> None:
    """Fails when a writer's re-save of a copy's own text, which keeps the sync as the
    author, stores the writer's `source_*` metadata on the sync's row."""
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_COPY)
    _stub_upsert_reads(monkeypatch)
    body = model(org="o", namespace="n", **_copy_resave("body text", metadata))
    with pytest.raises(ValidationError) as e:
        asyncio.run(handler(body))
    assert e.value.to_detail()["code"] == "SOURCE_METADATA_LOCKED"
    assert rows == []


@FORGERIES
def test_a_bulk_resave_cannot_change_source_metadata(
    monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]
) -> None:
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_COPY)
    entries = [_copy_resave("body text", metadata)]
    with pytest.raises(ValidationError) as e:
        asyncio.run(
            kh.handle_knowledge_bulk_add(
                KnowledgeBulkAddInput(org="o", namespace="n", entries=entries)
            )
        )
    assert e.value.to_detail()["code"] == "SOURCE_METADATA_LOCKED"
    assert rows == []


# What the code pass's documents leg records on the document of a repository's file.
FILE_RECORDED = {
    "source_kind": "repo_file",
    "source_revision": "0f3a",
    "source_link": "https://code.example.com/acme/handbook/blob/9c1d/README.md",
    "source_modified_at": "2031-02-03T04:05:06+00:00",
}
FILE_DOC = {
    "actor": REPO_DOCUMENTS_ACTOR,
    "source_class": "imported",
    "tags": ["source-kind:repo_file", "repo:code.example.com/acme/handbook"],
    "blob_path": "",
    "metadata": json.dumps({**FILE_RECORDED, "repo_path": "README.md", "repo_commit": "9c1d"}),
}


@RESAVES
@pytest.mark.parametrize(
    "metadata",
    [{**FILE_RECORDED, "source_link": "https://elsewhere.example.com/x"}, {}],
    ids=["link", "all-dropped"],
)
def test_a_resave_cannot_change_the_source_metadata_of_a_repository_file_document(
    monkeypatch: pytest.MonkeyPatch, model: Any, handler: Any, metadata: dict[str, Any]
) -> None:
    """Fails when a writer's re-save of the text of a repository file's document, which
    keeps the code pass as its author, stores the writer's link or revision on that
    row: the pass reads nothing until the next commit, so the link would stand."""
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **FILE_DOC)
    _stub_upsert_reads(monkeypatch)
    body = model(org="o", namespace="n", **{**_copy_resave("body text", metadata), "tags": []})
    with pytest.raises(ValidationError) as e:
        asyncio.run(handler(body))
    assert e.value.to_detail()["code"] == "SOURCE_METADATA_LOCKED"
    assert "the code index" in str(e.value)
    assert rows == []


def test_the_code_pass_rewrites_the_source_metadata_of_its_own_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the lock refuses the documents leg itself: a changed link template
    writes the same text again with another link."""
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **FILE_DOC)
    _stub_upsert_reads(monkeypatch)

    async def _one(*a: Any, **kw: Any) -> int:
        return 1

    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", _one)
    monkeypatch.setattr(knowledge_repo, "count_matching_chunk_hashes", _one)
    moved = {**FILE_RECORDED, "source_link": "https://code.example.com/acme/handbook/README.md"}
    body = KnowledgeUpsertInput(
        org="o", namespace="n", **{**_copy_resave("body text", moved), "tags": FILE_DOC["tags"]}
    )
    with pipeline_actor(REPO_DOCUMENTS_ACTOR):
        asyncio.run(kh.handle_knowledge_upsert(body, duplicate_hints=False))
    [row] = [r for r in rows if r["source_uri"] == "doc-a"]
    assert row["actor"] == REPO_DOCUMENTS_ACTOR
    assert json.loads(row["metadata"])["source_link"] == moved["source_link"]


@RESAVES
def test_a_resave_that_keeps_the_source_metadata_passes(
    monkeypatch: pytest.MonkeyPatch, model: Any, handler: Any
) -> None:
    """Fails when the lock refuses a re-save that leaves the sync's keys as they are, a
    write of new text (its writer is then the author), or the sync's own write."""
    rows = _capture_inserts(monkeypatch)
    _prior(monkeypatch, **WORKER_COPY)
    _stub_upsert_reads(monkeypatch)

    async def _one(*a: Any, **kw: Any) -> int:
        return 1

    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", _one)
    monkeypatch.setattr(knowledge_repo, "count_matching_chunk_hashes", _one)

    def _write(content: str, metadata: dict[str, Any]) -> dict[str, Any]:
        asyncio.run(handler(model(org="o", namespace="n", **_copy_resave(content, metadata))))
        written: dict[str, Any] = [r for r in rows if r["source_uri"] == "doc-a"][-1]
        return written

    kept = _write("body text", {**RECORDED, "reviewed": True})
    assert kept["actor"] == SYNC_WORKER_ACTOR
    assert json.loads(kept["metadata"]) == {**RECORDED, "reviewed": True}

    own = _write("new text", {"source_link": "https://elsewhere.example.com/x"})
    assert own["actor"] != SYNC_WORKER_ACTOR

    with pipeline_actor(SYNC_WORKER_ACTOR):
        synced = _write("body text", {**RECORDED, "source_revision": "r2"})
    assert synced["actor"] == SYNC_WORKER_ACTOR
    assert json.loads(synced["metadata"])["source_revision"] == "r2"
