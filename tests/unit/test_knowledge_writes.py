"""A document's source link and source date on the write paths: `knowledge.add`,
`knowledge.upsert`, each `knowledge.bulk_add` entry and `knowledge.ingest` store the two
fields in the document's metadata, a write that omits one stores a document with none,
`knowledge.update_metadata` keeps both, and a source's own sync writes its item's link
and change time through the same fields and tags its documents with its repository."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeIngestInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import catalog_tags, ingest, source_sync
from server.knowledge.app import writes as kh
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import ingestions
from server.memory.domain.provenance import pipeline_actor
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_row_builder import _capture_inserts, _doc, _FakeEmbedder

LINK = "https://pages.example.com/page-1?tab=2"
SENT = "2024-05-01T12:00:00+02:00"
STORED = "2024-05-01T10:00:00+00:00"
FIELDS = {"source_link": LINK, "source_modified_at": SENT}
KEYS = {"source_link": LINK, "source_modified_at": STORED}

WRITES = pytest.mark.parametrize(
    ("model", "handler"),
    [
        (KnowledgeAddInput, kh.handle_knowledge_add),
        (KnowledgeUpsertInput, kh.handle_knowledge_upsert),
    ],
    ids=["add", "upsert"],
)


class _Store:
    """The document and chunk rows a write inserts, over one stored document: a read
    answers the last row written, else `prior`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, prior: Any = None) -> None:
        self.documents = _capture_inserts(monkeypatch)
        self.chunks: list[dict[str, Any]] = []

        async def get_one(*a: Any, **kw: Any) -> Any:
            return documents_repo.DocumentRow(**self.documents[-1]) if self.documents else prior

        async def get_many(*a: Any, **kw: Any) -> Any:
            head = await get_one()
            return [head] if head is not None else []

        async def insert_chunks(batch: Any, *, ch: Any = None) -> int:
            self.chunks.extend(batch)
            return len(batch)

        async def one(*a: Any, **kw: Any) -> int:
            return 1

        async def none(*a: Any, **kw: Any) -> None:
            return None

        monkeypatch.setattr(documents_repo, "get_one", get_one)
        monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many)
        monkeypatch.setattr(knowledge_repo, "insert_chunks", insert_chunks)
        monkeypatch.setattr(knowledge_repo, "count_active_for_doc", one)
        monkeypatch.setattr(knowledge_repo, "count_matching_chunk_hashes", one)
        monkeypatch.setattr(knowledge_repo, "find_doc_by_content_sha256", none)
        monkeypatch.setattr(kh, "get_embedder", lambda: _FakeEmbedder())

    def metadata(self) -> dict[str, Any]:
        """The metadata of the last document row, which every chunk of it repeats."""
        row = self.documents[-1]
        stored: dict[str, Any] = json.loads(row["metadata"])
        own = [c for c in self.chunks if c["doc_version"] == row["version"]]
        assert own and all(json.loads(c["doc_metadata"]) == stored for c in own)
        return stored


def _body(**over: Any) -> dict[str, Any]:
    return {"org": "o", "namespace": "n", "source_uri": "doc-a", "content": "body text", **over}


@WRITES
def test_a_write_stores_the_link_and_the_date_in_metadata(
    monkeypatch: pytest.MonkeyPatch, model: Any, handler: Any
) -> None:
    """Fails when a write drops a field, stores the date as sent instead of in UTC, or
    stores either on the document row and not on its chunks."""
    store = _Store(monkeypatch)
    asyncio.run(handler(model(**_body(metadata={"team": "db"}, **FIELDS))))
    assert store.metadata() == {"team": "db", **KEYS}


def test_a_bulk_add_stores_each_entrys_link_and_date(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch)
    entries = [
        {"source_uri": "doc-a", "content": "alpha", **FIELDS},
        {"source_uri": "doc-b", "content": "beta", "metadata": {"team": "db"}},
    ]
    asyncio.run(
        kh.handle_knowledge_bulk_add(KnowledgeBulkAddInput(org="o", namespace="n", entries=entries))
    )
    stored = {r["source_uri"]: json.loads(r["metadata"]) for r in store.documents}
    assert stored == {"doc-a": KEYS, "doc-b": {"team": "db"}}
    on_chunks = {c["source_uri"]: json.loads(c["doc_metadata"]) for c in store.chunks}
    assert on_chunks == stored


def _ingest(monkeypatch: pytest.MonkeyPatch, **over: Any) -> list[dict[str, Any]]:
    """The jobs `knowledge.ingest` queued for one upload of the caller's."""
    jobs: list[dict[str, Any]] = []

    async def get_upload(org: str, ns: str, upload_id: str, **_: Any) -> dict[str, Any]:
        return {
            "upload_id": upload_id,
            "actor": "",
            "expires_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
            "sha256": "0" * 64,
            "filename": "plan.md",
            "content_type": "text/markdown",
        }

    async def submit(row: dict[str, Any]) -> None:
        jobs.append(row)

    async def no_prior(*_a: Any, **_k: Any) -> None:
        return None  # a new source: the review reads its owner from the address

    monkeypatch.setattr(ingestions, "get_upload", get_upload)
    monkeypatch.setattr(ingest.ingest_jobs, "submit", submit)
    monkeypatch.setattr(documents_repo, "get_one", no_prior)
    body = KnowledgeIngestInput(
        org="o",
        namespace="n",
        source_uri="doc-a",
        upload_id="11111111-1111-4111-8111-111111111111",
        **over,
    )
    try:
        asyncio.run(ingest.handle_knowledge_ingest(body))
    except ValidationError:
        assert jobs == []
        raise
    return jobs


def test_an_ingest_queues_the_link_and_the_date_with_its_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job's metadata is the published document's: fails when the fields stay off it."""
    [job] = _ingest(monkeypatch, metadata={"team": "db"}, **FIELDS)
    assert json.loads(job["metadata"]) == {"team": "db", **KEYS}


REFUSED = pytest.mark.parametrize(
    "fields",
    [
        {"source_link": "http://pages.example.com/page-1"},
        {"source_modified_at": "2024-05-01T10:00:00"},
        {"source_modified_at": "2100-01-01T00:00:00+00:00"},
        {"source_link": LINK, "metadata": {"source_link": "https://elsewhere.example.com/x"}},
    ],
    ids=["not-https", "no-offset", "out-of-range", "metadata-disagrees"],
)


@REFUSED
def test_a_refused_field_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    """Fails when a write whose link or date is refused embeds, inserts a chunk or a
    document row, or queues a job, on any of the four ops."""
    store = _Store(monkeypatch)
    embedded: list[str] = []

    class _Recording(_FakeEmbedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            embedded.extend(texts)
            return await super().embed_many(texts)

    monkeypatch.setattr(kh, "get_embedder", lambda: _Recording())
    bulk = KnowledgeBulkAddInput(
        org="o",
        namespace="n",
        entries=[
            {"source_uri": "doc-b", "content": "beta"},
            {"source_uri": "doc-a", "content": "alpha", **fields},
        ],
    )
    for call in (
        lambda: kh.handle_knowledge_add(KnowledgeAddInput(**_body(**fields))),
        lambda: kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body(**fields))),
        lambda: kh.handle_knowledge_bulk_add(bulk),
    ):
        with pytest.raises(ValidationError) as e:
            asyncio.run(call())
        assert e.value.status_code == 422
    with pytest.raises(ValidationError):
        _ingest(monkeypatch, **fields)
    assert store.documents == [] and store.chunks == [] and embedded == []


def test_an_upsert_that_omits_the_link_clears_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on a carry-forward: an upsert replaces a document's metadata whole, so one
    that names neither field stores a document without them, whatever the prior held."""
    prior = _doc(metadata=json.dumps({"team": "db", **KEYS}), blob_path="")
    store = _Store(monkeypatch, prior)
    asyncio.run(kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body(metadata={"k": 1}))))
    assert store.metadata() == {"k": 1}
    # The date alone: the link is cleared and the date replaced.
    later = "2024-06-01T00:00:00+00:00"
    asyncio.run(kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body(source_modified_at=later))))
    assert store.metadata() == {"source_modified_at": later}


@pytest.mark.parametrize("reindex", [False, True], ids=["edit", "reindex"])
def test_update_metadata_keeps_the_link_and_the_date(
    monkeypatch: pytest.MonkeyPatch, reindex: bool
) -> None:
    """Fails when a title edit, or the rewrite of the chunks a reindex makes from the
    stored document, drops or changes either key: the op has no field for them."""
    prior = _doc(metadata=json.dumps({"team": "db", **KEYS}), blob_path="")
    store = _Store(monkeypatch, prior)
    asyncio.run(
        kh.handle_knowledge_update_metadata(
            KnowledgeUpdateMetadataInput(
                org="o", namespace="n", source_uri="doc-a", title="New title", reindex=reindex
            )
        )
    )
    assert [json.loads(r["metadata"]) for r in store.documents] == [
        {"team": "db", **KEYS} for _ in range(2 if reindex else 1)
    ]
    assert {r["title"] for r in store.documents} == {"New title"}
    if reindex:
        assert store.metadata() == {"team": "db", **KEYS}


def test_a_resave_of_a_synced_copy_cannot_change_its_link_through_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the fields reach the row after the lock on a sync's `source_*` keys
    has read the metadata: a writer's re-save would store its own link on the sync's row."""
    synced = {"source_name": "decks", "source_revision": "r1", **KEYS}
    prior = _doc(actor=SYNC_WORKER_ACTOR, metadata=json.dumps(synced), blob_path="")
    store = _Store(monkeypatch, prior)
    forged = _body(metadata=synced | {"source_link": "https://elsewhere.example.com/x"})
    forged |= {"source_link": "https://elsewhere.example.com/x", "title": "Old title"}
    with pytest.raises(ValidationError) as e:
        asyncio.run(kh.handle_knowledge_upsert(KnowledgeUpsertInput(**forged)))
    assert e.value.to_detail()["code"] == "SOURCE_METADATA_LOCKED"
    assert store.documents == []
    # The same link and date as fields, the sync's other keys in metadata: nothing changes.
    kept = _body(metadata={"source_name": "decks", "source_revision": "r1"}, title="Old title")
    asyncio.run(kh.handle_knowledge_upsert(KnowledgeUpsertInput(**kept, **FIELDS)))
    assert store.metadata() == synced and store.documents[-1]["actor"] == SYNC_WORKER_ACTOR


def _source(kind: str = "gdrive") -> KnowledgeSource:
    return KnowledgeSource(
        org="o",
        namespace="n",
        name="decks",
        kind=kind,
        source_id="11111111-2222-4333-8444-555555555555",
    )


def _synced(monkeypatch: pytest.MonkeyPatch, item: dict[str, Any], **kw: Any) -> dict[str, Any]:
    """The metadata of the document the sync writes for `item`."""
    store = _Store(monkeypatch)

    async def free(_src: KnowledgeSource, _uri: str) -> bool:
        return True

    monkeypatch.setattr(source_sync, "_may_write", free)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        wrote = asyncio.run(
            source_sync.write_document(
                _source(), item, "doc-a", "body text", ingested_format="markdown", **kw
            )
        )
    assert wrote and store.documents[-1]["actor"] == SYNC_WORKER_ACTOR
    return store.metadata()


def test_a_native_source_document_carries_its_link_and_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the sync's write drops the item's link at the store or its change
    time, stores the time as the store sent it, or refuses an item that has neither."""
    item = {
        "id": "file-1",
        "name": "Plan",
        "modifiedTime": "2024-05-01T12:00:00.000+02:00",
        "webViewLink": LINK,
    }
    written = _synced(monkeypatch, item)
    assert written["source_link"] == LINK and written["source_modified_at"] == STORED
    assert written["source_revision"] == "2024-05-01T12:00:00.000+02:00"  # as the store sent it

    # A link no reader may be shown and a revision that is no time: written without.
    opaque = {"id": "file-1", "name": "Plan", "modifiedTime": "rev-7", "webViewLink": "notes://x"}
    written = _synced(monkeypatch, opaque)
    assert "source_link" not in written and "source_modified_at" not in written
    assert written["source_revision"] == "rev-7"

    # A copy whose turn names the link itself keeps the one it named.
    named = _synced(monkeypatch, opaque, extra_metadata={"source_link": ""})
    assert named["source_link"] == ""


@pytest.mark.parametrize(
    ("trunk", "repo", "tagged"),
    [
        ("repo:trunk00001", "abcdef0123", ["repo:trunk00001"]),  # its trunk's tag wins
        ("", "abcdef0123", ["repo:abcdef0123"]),
        ("", "", []),
    ],
)
def test_a_source_document_carries_its_trunks_repository_tag_else_its_repo_settings(
    monkeypatch: pytest.MonkeyPatch, trunk: str, repo: str, tagged: list[str]
) -> None:
    store = _Store(monkeypatch)

    async def free(_src: KnowledgeSource, _uri: str) -> bool:
        return True

    monkeypatch.setattr(source_sync, "_may_write", free)
    monkeypatch.setattr(catalog_tags, "trunk_repo_tag", lambda src: trunk)
    src = dataclasses.replace(_source(), repo=repo)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        asyncio.run(
            source_sync.write_document(
                src, {"id": "file-1", "name": "Plan"}, "doc-a", "body", ingested_format="markdown"
            )
        )
    assert store.documents[-1]["tags"] == ["source-kind:design_doc", "source:decks", *tagged]


def test_an_erased_documents_write_requests_an_index_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write whose document an erasure removed deletes its chunks, and its index
    rows went in first: the namespace's index is asked to be built again, after the
    delete, so the write's vectors do not outlive the erasure there. Fails when the
    request is missing or is made for a write that failed for another reason."""
    from server.knowledge.app import chunk_writes
    from server.knowledge.store.pg_documents import DocumentErased

    done: list[tuple[str, ...]] = []

    async def delete_versions(org: str, namespace: str, own: Any) -> None:
        done.append(("delete", org, namespace))

    async def retire_versions(org: str, namespace: str, own: Any, **kw: Any) -> None:
        done.append(("retire", org, namespace))

    async def reset_after_erasure(org: str, namespace: str) -> None:
        done.append(("reset", org, namespace))

    monkeypatch.setattr(knowledge_repo, "delete_versions", delete_versions)
    monkeypatch.setattr(knowledge_repo, "retire_versions", retire_versions)
    monkeypatch.setattr(chunk_writes, "reset_after_erasure", reset_after_erasure)
    own, now = [("doc://a", 7)], datetime(2026, 1, 1)

    asyncio.run(kh._drop_own_chunks("o", "docs", own, DocumentErased(), now, "m"))
    assert done == [("delete", "o", "docs"), ("reset", "o", "docs"), ("retire", "o", "docs")]

    # any other refusal retires the chunks and requests nothing
    del done[:]
    asyncio.run(kh._drop_own_chunks("o", "docs", own, RuntimeError("no"), now, "m"))
    assert done == [("retire", "o", "docs")]
