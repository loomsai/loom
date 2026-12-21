"""Every knowledge write path embeds through `vector_reuse.embed_reusing`, naming itself
and the addresses whose stored vectors it reads: those of its documents that hold a live
row, which a new address does not, in one call for a bulk write's batch. Each also names
every address it stores at, live or not, whose copies a mirror's other sources keep."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.cli.ops import rechunk_documents
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import source_sync, vector_reuse
from server.knowledge.app import writes as kh
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.memory.domain.provenance import pipeline_actor
from tests.unit import test_source_worker_ops as ops
from tests.unit.embedder_tokens import TokenEmbedder, unit_vector
from tests.unit.rechunk_stubs import offline
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_row_builder import _doc
from tests.unit.test_knowledge_upsert_turn_map import _map
from tests.unit.test_knowledge_writes import _source, _Store
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

ORG, NS = "o", "n"


class _Calls:
    """Each `embed_reusing` call's scope, path, addresses, copied addresses and reuse
    flag, and the lookups of stored vectors it sent (`vectors_by_input`), which find
    none."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[dict[str, Any]] = []
        self.lookups: list[list[str] | None] = []
        reusing = vector_reuse.embed_reusing

        async def recorded(org: str, namespace: str, embedder: Any, texts: Any, **kw: Any) -> Any:
            self.calls.append({"scope": (org, namespace), "texts": list(texts), **kw})
            return await reusing(org, namespace, embedder, texts, **kw)

        async def found_none(*_: Any, source_uris: list[str] | None = None, **__: Any) -> Any:
            self.lookups.append(source_uris)
            return {}

        monkeypatch.setattr(vector_reuse, "embed_reusing", recorded)
        monkeypatch.setattr(chunks_repo, "vectors_by_input", found_none)

    def paths(self) -> list[tuple[str, list[str], list[str], bool]]:
        return [
            (c["path"], c["source_uris"], c["copies_of"], c.get("reuse", True)) for c in self.calls
        ]


def _body(uri: str = "doc-a", **over: Any) -> dict[str, Any]:
    return {"org": ORG, "namespace": NS, "source_uri": uri, "content": "body text", **over}


def test_an_add_and_an_upsert_embed_as_one_in_their_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    _Store(monkeypatch)
    calls = _Calls(monkeypatch)
    asyncio.run(kh.handle_knowledge_add(KnowledgeAddInput(**_body())))
    asyncio.run(kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body())))
    assert [path for path, *_ in calls.paths()] == ["upsert", "upsert"]
    assert {c["scope"] for c in calls.calls} == {(ORG, NS)}


@pytest.mark.parametrize(
    ("prior", "listed"),
    [
        (None, []),
        (_doc(org=ORG, namespace=NS), ["doc-a"]),
        (_doc(org=ORG, namespace=NS, superseded_at=datetime(2026, 1, 2)), []),
    ],
    ids=["new", "live", "deleted"],
)
def test_a_write_reads_its_address_only_when_it_holds_a_live_document(
    monkeypatch: pytest.MonkeyPatch, prior: Any, listed: list[str]
) -> None:
    # An address with no live document holds no live chunk: its few inputs are probed alone.
    # Its copies elsewhere in a mirror may hold one, so the address is named for them.
    _Store(monkeypatch, prior)
    calls = _Calls(monkeypatch)
    asyncio.run(kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body())))
    assert calls.paths() == [("upsert", listed, ["doc-a"], True)]
    assert calls.lookups == ([listed, None] if listed else [None])


def test_an_in_process_writer_names_its_path_and_may_embed_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Store(monkeypatch)
    calls = _Calls(monkeypatch)
    asyncio.run(
        kh.handle_knowledge_upsert(
            KnowledgeUpsertInput(**_body()), embed_path="sync", reuse_vectors=False
        )
    )
    assert calls.paths() == [("sync", [], ["doc-a"], False)]
    assert calls.lookups == []


@pytest.mark.parametrize(("turn_map", "path"), [(None, "sync"), (_map(), "discussion")])
def test_a_sync_write_embeds_as_a_sync_or_a_discussion(
    monkeypatch: pytest.MonkeyPatch, turn_map: Any, path: str
) -> None:
    _Store(monkeypatch)
    calls = _Calls(monkeypatch)

    async def free(*_: Any) -> bool:
        return True

    monkeypatch.setattr(source_sync, "_may_write", free)
    item = {"id": "f1", "name": "Weekly", "modifiedTime": "2026-01-02T03:04:05Z"}
    with pipeline_actor(source_sync.SYNC_WORKER_ACTOR):
        asyncio.run(
            source_sync.write_document(
                _source(), item, "doc-a", "body text", ingested_format="markdown", turn_map=turn_map
            )
        )
    assert calls.paths() == [(path, [], ["doc-a"], True)]


def test_a_worker_put_embeds_as_one(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _Calls(monkeypatch)
    world.assign()
    put = ops._put(ops._claim().claim, ops._upload())
    assert put.status == "stored"
    assert calls.paths() == [("worker_put", [], [put.source_uri], True)]


def test_a_rechunk_embeds_as_one(monkeypatch: pytest.MonkeyPatch) -> None:
    head = _doc(org=ORG, namespace=NS, source_uri="doc-a")
    _Store(monkeypatch, head)
    calls = _Calls(monkeypatch)

    async def listed(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"source_uri": "doc-a", "ingested_at": head.ingested_at}]

    monkeypatch.setattr(documents_repo, "live_addresses", listed)
    offline(monkeypatch, TokenEmbedder(dim=4))
    out = asyncio.run(rechunk_documents(ORG, NS, dry_run=False))
    assert (out.rewritten, out.failed) == (1, [])
    assert calls.paths() == [("rechunk", ["doc-a"], ["doc-a"], True)]


def _bulk(monkeypatch: pytest.MonkeyPatch, live: set[str]) -> tuple[_Calls, list[dict[str, Any]]]:
    """A bulk add of three entries whose addresses in `live` hold a live document; the
    reuse calls and the chunk rows it stored."""
    store = _Store(monkeypatch)
    embedder = TokenEmbedder(dim=4)
    monkeypatch.setattr(kh, "get_embedder", lambda: embedder)

    async def priors(org: str, ns: str, uris: list[str], **_: Any) -> list[Any]:
        return [_doc(org=org, namespace=ns, source_uri=u, content=f"old {u}") for u in live]

    monkeypatch.setattr(documents_repo, "get_many_by_uris", priors)
    calls = _Calls(monkeypatch)
    entries = [
        {"source_uri": "doc-a", "content": "# One\n\nalpha\n\n# Two\n\nbeta"},
        {"source_uri": "doc-b", "content": "gamma"},
        {"source_uri": "doc-c", "content": "# Three\n\ndelta\n\n# Four\n\nepsilon"},
    ]
    asyncio.run(
        kh.handle_knowledge_bulk_add(KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=entries))
    )
    return calls, store.chunks


def test_a_bulk_add_embeds_the_batch_in_one_call_and_slices_it_per_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, chunks = _bulk(monkeypatch, set())
    (call,) = calls.calls
    assert call["path"] == "bulk_add"
    # One input per stored chunk, in entry order, each chunk stored with its own vector.
    texts = [embedding_text(c["context"], c["content"]) for c in chunks]
    assert call["texts"] == texts
    assert [c["source_uri"] for c in chunks] == ["doc-a"] * 2 + ["doc-b"] + ["doc-c"] * 2
    assert [c["embedding"] for c in chunks] == [unit_vector(t, 4) for t in texts]


def test_a_bulk_add_reads_only_the_addresses_that_hold_a_live_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _ = _bulk(monkeypatch, {"doc-b"})
    # Every entry's address is named for its copies, the new ones too.
    assert calls.paths() == [("bulk_add", ["doc-b"], ["doc-a", "doc-b", "doc-c"], True)]
    assert calls.lookups[0] == ["doc-b"]


def test_a_bulk_add_of_new_documents_reads_no_address(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = _bulk(monkeypatch, set())
    assert calls.paths() == [("bulk_add", [], ["doc-a", "doc-b", "doc-c"], True)]
    # No by-address read: the few inputs are probed namespace-wide alone.
    assert calls.lookups == [None]
