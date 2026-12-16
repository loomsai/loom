"""The duplicate hints of `knowledge.upsert` read the namespace's document hashes and
chunk hashes. A sync write (a worker's put, the native sync's `write_document`) has no
caller to tell, so it runs neither read; a caller's upsert runs both. The documents, the
chunks and the embedder are in memory, and the two hint reads record each call."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.app import source_sync
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import chunks as knowledge_repo
from server.memory.domain.provenance import pipeline_actor
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

ELSEWHERE = "ledgers/tide-tables.md"


@pytest.fixture
def hint_reads(library: ops._Library, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Each hint read over the namespace's hashes, as (read, org, namespace). Each
    answers a duplicate, so a write that ran one would say so."""
    reads: list[tuple[str, ...]] = []

    async def find_doc(org: str, namespace: str, sha: str, **_: Any) -> dict[str, Any]:
        reads.append(("documents", org, namespace))
        return {"source_uri": ELSEWHERE}

    async def count_chunks(org: str, namespace: str, hashes: list[str], **_: Any) -> int:
        reads.append(("chunks", org, namespace))
        return len(hashes)

    monkeypatch.setattr(knowledge_repo, "find_doc_by_content_sha256", find_doc)
    monkeypatch.setattr(knowledge_repo, "count_matching_chunk_hashes", count_chunks)
    return reads


def test_a_worker_put_runs_neither_duplicate_hint(
    world: ops._World, library: ops._Library, hint_reads: list[tuple[str, ...]]
) -> None:
    """Fails when a worker's upload reads the namespace's document hashes or chunk
    hashes, or is not stored as the sync's."""
    src = world.assign()
    put = ops._put(ops._claim().claim)
    uri = assigned_uri(src.source_id, "page-1")
    assert (put.status, put.source_uri) == ("stored", uri)
    assert library.docs[uri]["actor"] == domain.SYNC_WORKER_ACTOR
    assert library.docs[uri]["source_class"] == "imported"
    assert hint_reads == []


def test_a_native_sync_write_runs_neither_duplicate_hint(
    library: ops._Library, hint_reads: list[tuple[str, ...]]
) -> None:
    """Fails when the native sync's write reads the namespace's document hashes or chunk
    hashes, or is not stored as the sync's."""
    src = KnowledgeSource(
        org=ops.ORG, namespace=ops.DOCS, name="plans", kind="gdrive", source_id="s-1"
    )
    uri = "https://store.example/file-1"

    async def write() -> bool:
        with pipeline_actor(domain.SYNC_WORKER_ACTOR):
            return await source_sync.write_document(
                src, {"id": "file-1", "name": "Plan"}, uri, ops.TEXT, ingested_format="text"
            )

    assert asyncio.run(write())
    assert library.docs[uri]["actor"] == domain.SYNC_WORKER_ACTOR
    assert library.docs[uri]["source_class"] == "imported"
    assert hint_reads == []


def test_a_callers_upsert_still_runs_both_hints(
    library: ops._Library, hint_reads: list[tuple[str, ...]]
) -> None:
    """Fails when `knowledge.upsert` skips either hint read, reads outside the caller's
    namespace, or answers without what the reads found."""
    op = OPERATIONS_BY_NAME["knowledge.upsert"]

    async def write() -> Any:
        with acting_as(ops._worker()):
            return await op.handler(
                op.input_model(
                    org=ops.ORG, namespace=ops.HOME, source_uri="doc-1", content=ops.TEXT
                )
            )

    answer = asyncio.run(write())
    assert sorted(hint_reads) == [("chunks", ops.ORG, ops.HOME), ("documents", ops.ORG, ops.HOME)]
    assert answer.duplicate_of_uri == ELSEWHERE
    assert answer.duplicate_chunk_count == answer.chunks_created > 0
