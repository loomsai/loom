"""Every document write holds its source's claim: from its read of the source's head to
its last insert, with its embedding before it, and every write answers what it did
(`outcome`, `revision`, `written`, `conflict`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import ChecksRequiredError, PreconditionFailedError, ValidationError
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeDedupResolveInput,
    KnowledgeDeleteInput,
    KnowledgeUpdateMetadataInput,
)
from server.knowledge.app import datasets, dedup, document_gate, source_sync, source_sync_mirror
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import writes as kh
from server.knowledge.domain import access_list
from server.knowledge.domain.document_gate import DocumentAdmission, HeldDocument
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from tests.unit.test_knowledge_delete_looks_again import (
    OTHER,
    URI,
    _add,
    _bulk_add,
    _bulk_delete,
    _delete,
    _Deletes,
    _upsert,
)

Op = Callable[[], Awaitable[Any]]


def _name(uri: str) -> str:
    return f"knowledge-source:o:n:{uri}"


class _Claimed(_Deletes):
    """`_Deletes`, recording the claims held at each document insert, each chunk
    retirement a duplicate resolution makes and each embedding."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.at_insert: list[set[str]] = []
        self.at_embed: list[set[str]] = []
        embed_many = self.embedder.embed_many

        async def embed(texts: list[str]) -> list[list[float]]:
            self.at_embed.append(set(self.claims.held))
            return await embed_many(texts)

        monkeypatch.setattr(self.embedder, "embed_many", embed)

    async def insert_many(self, rows: list[Any], **kw: Any) -> int:
        self.at_insert.append(set(self.claims.held))
        return await super().insert_many(rows, **kw)

    async def mark_doc_superseded(self, org: str, namespace: str, uri: str, **kw: Any) -> None:
        self.at_insert.append(set(self.claims.held))
        if "before_version" in kw:
            await super().mark_doc_superseded(org, namespace, uri, **kw)


async def _metadata(**edit: Any) -> Any:
    body = KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri=URI, **edit)
    return await kh.handle_knowledge_update_metadata(body)


def _edit_ingested(store: _Claimed, monkeypatch: pytest.MonkeyPatch) -> Op:
    """A metadata edit of a document an ingest published: its datasets are carried as
    the edit writes its row."""

    async def carry(*a: Any) -> None:
        store.log.append("datasets carried")

    held = store.documents[URI]
    store.documents[URI] = held.model_copy(update={"ingestion_id": "job-1"})
    monkeypatch.setattr(datasets, "carry", carry)
    return lambda: _metadata(title="New")


async def _dedup_resolve() -> Any:
    body = KnowledgeDedupResolveInput(
        org="o",
        namespace="n",
        canonical_uri=OTHER,
        duplicate_uri=URI,
        confirm_duplicate_uri=URI,
        decision="keep_canonical",
    )
    return await dedup.handle_knowledge_dedup_resolve(body)


def _keeps_chunks(store: _Claimed, monkeypatch: pytest.MonkeyPatch) -> Op:
    """A source worker's put of the text its copy already holds: the row alone."""

    @contextlib.asynccontextmanager
    async def guard(turn: Any) -> AsyncIterator[None]:
        yield

    held = store.documents[URI]
    store.documents[URI] = held.model_copy(update={"actor": SYNC_WORKER_ACTOR})
    monkeypatch.setattr(turns, "_commit_guard", guard)
    turn = SimpleNamespace(src=SimpleNamespace(org="o", namespace="n"))
    upload = (held.title, held.content, list(held.tags))
    return lambda: turns._keeps_chunks(turn, URI, upload, {})  # type: ignore[arg-type]


def _write_lists(store: _Claimed, monkeypatch: pytest.MonkeyPatch) -> Op:
    """A mirror's rewrite of its documents' permission lists."""

    @contextlib.asynccontextmanager
    async def guard(src: Any) -> AsyncIterator[None]:
        yield

    async def current(src: Any) -> None:
        return None

    monkeypatch.setattr(source_sync, "ours", lambda src, doc: True)
    monkeypatch.setattr(source_sync, "require_current", current)
    monkeypatch.setattr(source_sync, "publication_guard", guard)
    src = SimpleNamespace(org="o", mirror="n")
    lists = {u: access_list.AccessList(emails=("a@example.com",)) for u in (URI, OTHER)}
    return lambda: source_sync_mirror._write_lists(src, lists)  # type: ignore[arg-type]


ROUTES: dict[str, tuple[Callable[[_Claimed, pytest.MonkeyPatch], Op], list[str]]] = {
    "add": (lambda s, m: lambda: _add("new text"), [URI]),
    "upsert": (lambda s, m: lambda: _upsert("new text"), [URI]),
    "bulk_add": (lambda s, m: lambda: _bulk_add("new text"), [URI, OTHER]),
    "update_metadata": (lambda s, m: lambda: _metadata(title="New"), [URI]),
    "update_metadata_ingested": (_edit_ingested, [URI]),
    "delete": (lambda s, m: _delete, [URI]),
    "bulk_delete": (lambda s, m: _bulk_delete, [URI, OTHER]),
    "dedup_resolve": (lambda s, m: _dedup_resolve, [URI]),
    "keeps_chunks": (_keeps_chunks, [URI]),
    "write_lists": (_write_lists, [URI, OTHER]),
}


@pytest.mark.parametrize("route", list(ROUTES))
def test_every_write_route_holds_its_claim_at_insert(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Fails when a route writes a document row (or retires a source's chunks) without
    its sources' claims, or takes them without settling its writes: another write could
    land between its read and its insert."""
    store = _Claimed(monkeypatch)
    asyncio.run(_bulk_add("first text"))
    make, uris = ROUTES[route]
    write = make(store, monkeypatch)
    store.at_insert.clear()
    takes = len(store.claims.takes)
    asyncio.run(write())
    claimed = {_name(u) for u in uris}
    assert store.at_insert and all(held == claimed for held in store.at_insert)
    [take] = store.claims.takes[takes:]
    assert set(take.names) == claimed and take.settle_writes
    assert store.claims.held == set()


@pytest.mark.parametrize("write", [_add, _upsert, _bulk_add])
def test_embedding_runs_before_the_claim(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    store = _Claimed(monkeypatch)
    asyncio.run(write("text"))
    assert store.at_embed and all(held == set() for held in store.at_embed)


@pytest.mark.parametrize("write", [_add, _upsert, _bulk_add])
def test_write_after_a_moved_head_lands_above_it(
    monkeypatch: pytest.MonkeyPatch, write: Any
) -> None:
    """Fails when a write whose source another write took while it embedded stamps its
    version or its revision from what it read before: it would land under that write,
    or number the same revision."""
    store = _Claimed(monkeypatch)
    asyncio.run(_bulk_add("first text"))
    embed_many = store.embedder.embed_many
    landed: list[int] = []

    async def another_write_lands(texts: list[str]) -> list[list[float]]:
        if not landed:  # once the write has read the source, before its claim
            held = store.documents[URI]
            moved = {"version": held.version + 100, "revision": 2, "title": "Theirs"}
            store.documents[URI] = held.model_copy(update=moved)
            landed.append(store.documents[URI].version)
        return await embed_many(texts)

    monkeypatch.setattr(store.embedder, "embed_many", another_write_lands)
    out = asyncio.run(write("second text"))
    mine = store.documents[URI]
    assert mine.version > landed[0] and mine.revision == 3 and mine.content == "second text"
    own = [c for c in store.chunks if c["source_uri"] == URI and c["doc_version"] == mine.version]
    assert own and {json.loads(c["chunk_metadata"])["revision"] for c in own} == {3}
    revision = out.outcomes[0].revision if write is _bulk_add else out.revision
    assert revision == 3


def _answer(out: Any) -> tuple[str, int, bool, bool]:
    return out.outcome, out.revision, out.written, out.conflict


async def _upsert_again() -> Any:
    await _upsert("first text")
    return await _upsert("second text")


async def _delete_nothing() -> Any:
    return await kh.handle_knowledge_delete(
        KnowledgeDeleteInput(org="o", namespace="n", source_uri="nothing-here")
    )


async def _delete_live() -> Any:
    await _upsert("first text")
    return await kh.handle_knowledge_delete(
        KnowledgeDeleteInput(org="o", namespace="n", source_uri=URI)
    )


async def _delete_twice() -> Any:
    await _delete_live()
    return await kh.handle_knowledge_delete(
        KnowledgeDeleteInput(org="o", namespace="n", source_uri=URI)
    )


async def _metadata_unchanged() -> Any:
    await _upsert("first text")
    await _upsert("second text")
    return await _metadata(title="T")


async def _metadata_changed() -> Any:
    await _upsert("first text")
    await _upsert("second text")
    return await _metadata(title="New")


async def _metadata_reindexed() -> Any:
    await _upsert("first text")
    await _upsert("second text")
    return await _metadata(reindex=True)


@pytest.mark.parametrize(
    ("call", "answer"),
    [
        (lambda: _add("text"), ("published", 1, True, False)),
        (_upsert_again, ("published", 2, True, False)),
        (_delete_nothing, ("unchanged", 0, False, False)),
        (_delete_live, ("deleted", 0, True, False)),
        (_delete_twice, ("unchanged", 0, False, False)),
        (_metadata_unchanged, ("unchanged", 2, False, False)),
        (_metadata_changed, ("updated", 2, True, False)),
        (_metadata_reindexed, ("updated", 3, True, False)),
    ],
    ids=[
        "add",
        "upsert",
        "delete-nothing",
        "delete",
        "delete-deleted",
        "metadata-unchanged",
        "metadata-changed",
        "reindex",
    ],
)
def test_unguarded_routes_answer_outcome(
    monkeypatch: pytest.MonkeyPatch, call: Op, answer: tuple[str, int, bool, bool]
) -> None:
    store = _Claimed(monkeypatch)
    out = asyncio.run(call())
    assert _answer(out) == answer
    if answer[0] in ("published", "updated"):
        assert store.documents[URI].revision == answer[1]


def test_bulk_add_outcomes_in_input_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an entry answers no outcome, out of input order, or when `written`,
    `unchanged` and `skipped_checks_required` stop meaning what they did."""
    store = _Claimed(monkeypatch)
    entries = [{"source_uri": u, "content": "same", "title": "T"} for u in ("b", "c")]
    asyncio.run(
        kh.handle_knowledge_bulk_add(KnowledgeBulkAddInput(org="o", namespace="n", entries=entries))
    )
    admit = document_gate.admit

    async def held_c(org: str, ns: str, pairs: Any) -> DocumentAdmission:
        pairs = list(pairs)
        admission = await admit(org, ns, [p for p in pairs if p[0] != "c"])
        held = HeldDocument("c", "billing", 1, "failed", 0, 1, 0, dict(pairs)["c"])
        return DocumentAdmission(org, ns, admission.passed, (held,))

    monkeypatch.setattr(document_gate, "admit", held_c)
    load = [
        {"source_uri": "a", "content": "new", "title": "T"},
        {"source_uri": "b", "content": "same", "title": "T"},
        {"source_uri": "c", "content": "changed", "title": "T"},
    ]
    out = asyncio.run(
        kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput(org="o", namespace="n", entries=load, replace=True)
        )
    )
    assert [(o.source_uri, o.outcome, o.revision, o.written) for o in out.outcomes] == [
        ("a", "published", 1, True),
        ("b", "unchanged", 1, False),
        ("c", "refused", 1, False),
    ]
    assert out.outcomes[2].refused is not None
    assert (out.outcomes[2].refused.code, out.outcomes[2].refused.reason) == (
        ChecksRequiredError.code,
        "",
    )
    assert [w.source_uri for w in out.written] == ["a"]
    assert out.unchanged == ["b"]
    assert [h.source_uri for h in out.skipped_checks_required] == ["c"]
    assert store.documents["c"].content == "same"


def test_reindex_refused_when_head_moved_under_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write that lands between the edit's claim and its reindex's: the reindex would
    write the edit's copy of the text over it. Refused under the ClickHouse authority
    too, saying the metadata was committed."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert("first text"))
    upsert = kh.handle_knowledge_upsert

    async def a_write_lands_first(body: Any, **kw: Any) -> Any:
        held = store.documents[URI]
        store.documents[URI] = held.model_copy(update={"version": held.version + 100})
        return await upsert(body, **kw)

    monkeypatch.setattr(kh, "handle_knowledge_upsert", a_write_lands_first)
    with pytest.raises(PreconditionFailedError, match="the metadata was committed"):
        asyncio.run(_metadata(title="New", reindex=True))
    assert store.documents[URI].title == "New"


def test_reindex_refused_when_an_ingest_publishes_before_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reindex decides from its read before the claim: an ingest that
    published since would have its document re-cut from the rendered text into a text
    document, over the version the edit wrote."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert("first text"))
    admission = kh._title_admission

    async def an_ingest_publishes(edited: Any, row: Any) -> Any:
        held = store.documents[URI]
        if not held.ingestion_id:  # once, after the edit's first read
            ingested = {"version": held.version + 100, "ingestion_id": "job-1", "format": "sql"}
            store.documents[URI] = held.model_copy(update=ingested)
        return await admission(edited, row)

    async def carry(*a: Any) -> None:
        store.log.append("datasets carried")

    monkeypatch.setattr(kh, "_title_admission", an_ingest_publishes)
    monkeypatch.setattr(datasets, "carry", carry)
    takes = len(store.claims.takes)
    with pytest.raises(ValidationError, match="ingested from a file"):
        asyncio.run(_metadata(title="New", reindex=True))
    assert len(store.claims.takes) == takes + 1
    assert (store.documents[URI].ingestion_id, store.documents[URI].title) == ("job-1", "T")
    assert "datasets carried" not in store.log


def test_retire_leftovers_takes_no_claim_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """A delete of a deleted source with leftover chunks retires them under the claim the
    delete took: one take, not a second one that would wait for the first."""
    store = _Claimed(monkeypatch)
    asyncio.run(_delete_live())
    # A chunk an earlier write left live under the tombstone: no retirement covered it.
    store.chunks.append({"source_uri": URI, "doc_version": 0, "content": "left"})
    takes = len(store.claims.takes)
    out = asyncio.run(
        kh.handle_knowledge_delete(KnowledgeDeleteInput(org="o", namespace="n", source_uri=URI))
    )
    assert (out.deleted, out.chunks_tombstoned, out.outcome) == (True, 1, "deleted")
    assert len(store.claims.takes) == takes + 1
    assert store.live(URI) == set()


def test_a_write_nested_in_a_claim_of_its_source_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A route called inside a claim of its own source would wait for itself."""
    from server.knowledge.app import source_claims

    _Claimed(monkeypatch)

    async def nested() -> None:
        async with source_claims.holding_source("o", "n", URI):
            await _add("text")

    with pytest.raises(source_claims.ClaimNested):
        asyncio.run(nested())
