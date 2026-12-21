"""Every `knowledge.search` hit carries its evidence fields: its ref, when its item was
created, its source's grade, how it matched, where its text sits, what ranked it and the
read that opens its document. Each is computed from what the page already read."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.evidence import Evidence, hit_ref
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import hit_documents, hit_marks, lifecycle, synced_from
from server.knowledge.app import knowledge_search as app
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import hidden_text
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store.documents import PageDocument
from server.observability import degradations

ORG = "acme"
SOURCE_ID = "00000000-0000-0000-0000-00000000000c"
WRITTEN = datetime(2031, 2, 1, 9, 0, 0)
TEXT = "Lamps are trimmed at dusk.\nThe wicks are cut square.\n"


def _row(
    uri: str, metadata: dict[str, Any], actor: str = "user:alice", **over: Any
) -> PageDocument:
    row: PageDocument = {
        "namespace": "team",
        "source_uri": uri,
        "title": f"Doc {uri}",
        "source_link": "",
        "source_modified_at": "",
        "actor": actor,
        "metadata": json.dumps(metadata),
        "version": 3,
        "content_sha256": "c" * 64,
        "tags": [],
        "format": "text",
        "source_class": "imported" if actor == SYNC_WORKER_ACTOR else "asserted",
        "protected_by": "",
        "revision": 2,
        "hidden_json": "",
        "hidden_visible": (),
    }
    return row | over  # type: ignore[return-value]


def _chunk(uri: str, *, at: int = 0, line: int | None = 1, **over: Any) -> ChunkHit:
    fields: dict[str, Any] = {
        "score": 0.8,
        "ingested_at": WRITTEN,
        "doc_version": 3,
        "revision": 2,
        "char_start": at,
        "line_start": line,
        "matched": ("meaning", "words"),
        "source_class": "asserted",
    }
    return ChunkHit("team", uri, 0, TEXT[at:], [], 0.2, **(fields | over))


async def _search(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[PageDocument],
    chunks: list[ChunkHit],
    *,
    lifecycles: LifecycleMap | None = None,
    reranker: str = "",
    sources: dict[tuple[str, str], str] | None = None,
    **fields: Any,
) -> KnowledgeSearchOutput:
    """`knowledge.search` over `chunks` as the legs ranked them, with `rows` as the live
    documents, `lifecycles` as the lifecycle read and `reranker` as the deployment's."""
    embedder = SimpleNamespace(model_name="fake", embed=AsyncMock(return_value=[1.0]))
    monkeypatch.setattr(app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: reranker)
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=[("team", chunks)]))
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)

    async def page_documents(org: str, addresses: list[tuple[str, str]]) -> list[PageDocument]:
        return [r for r in rows if (r["namespace"], r["source_uri"]) in addresses]

    async def read_states(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def live_sources(*_a: Any) -> dict[tuple[str, str], str]:
        return sources or {}

    monkeypatch.setattr(hit_documents.documents, "page_documents", page_documents)
    monkeypatch.setattr(synced_from.store, "read_states", read_states)
    monkeypatch.setattr(synced_from.coverage_sources, "live_sources", live_sources)
    monkeypatch.setattr(lifecycle, "read", AsyncMock(return_value=lifecycles))
    monkeypatch.setattr(hit_marks, "read", AsyncMock(return_value=hit_marks.ServedPage({}, {})))
    degradations.begin()
    request = app.SearchRequest(
        KnowledgeSearchInput(org=ORG, namespace="team", top_k=20, **({"query": "lamp"} | fields)),
        ("team",),
        (),
    )
    return (await app.run_checked_search(request, ReadPlan(ORG))).output


async def test_every_evidence_field_is_served_on_every_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a field is missing from a served hit, when the ref is not the chunk's
    stable ref, when an unknown time is anything but null, or when a hit claims to be the
    whole item or to need another read than its document's."""
    rows = [
        _row("docs/a.md", {"source_created_at": "2031-01-02T03:04:05Z"}),
        _row("docs/b.md", {"source_created_at": "1970-01-01T00:00:00Z"}),
    ]
    out = await _search(monkeypatch, rows, [_chunk("docs/a.md"), _chunk("docs/b.md")])
    assert len(out.results) == 2
    for hit in out.results:
        served = hit.model_dump()
        assert set(Evidence.model_fields) <= set(served)
        assert hit.ref == hit_ref("team", hit.source_uri, 0, 3)
        assert hit.evidence == "discovery"
        assert hit.matched_by == ["words", "meaning"]
        assert hit.next is not None and hit.next.op == "knowledge.get"
        assert hit.next.arguments == {"source_uri": hit.source_uri, "namespace": "team"}
    created = {h.source_uri: h.created_at for h in out.results}
    assert created == {"docs/a.md": "2031-01-02T03:04:05+00:00", "docs/b.md": None}


@pytest.mark.parametrize("stored", ["9999-12-31T23:59:59-12:00", "0001-01-01T00:00:00+14:00"])
async def test_a_stored_time_past_the_range_of_a_date_reads_null(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when a creation time a writer stored, whose offset moves it past the range of
    a date, fails the search instead of serving the hit with `created_at` null."""
    rows = [_row("docs/a.md", {"source_created_at": stored})]
    out = await _search(monkeypatch, rows, [_chunk("docs/a.md")])
    assert [(h.source_uri, h.created_at) for h in out.results] == [("docs/a.md", None)]


async def test_a_hit_s_text_range_is_where_its_chunk_sits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a hit's range is not its chunk's place in the served text, when a chunk
    that records no place gets one, when a hidden passage the read leaves out before the
    chunk does not null it, or when a chunk cut from another revision of the text than
    the live row's (an older version's chunk not yet retired, a chunk that records no
    revision) is placed in the live text."""
    at = TEXT.index("The wicks")
    passage = "Lamps"
    span = hidden_text.HiddenSpan(hidden_text.passage_sha256(passage), "tiny_font", "p1", 0, 5)
    rows = [
        _row("docs/a.md", {}),
        _row("docs/b.md", {}),
        _row("docs/c.md", {}, hidden_json=hidden_text.spans_json([span], checked=True)),
        _row("docs/d.md", {}, version=5, revision=3),
        _row("docs/e.md", {}),
    ]
    chunks = [
        _chunk("docs/a.md", at=at, line=2),
        _chunk("docs/b.md", at=-1, line=None),
        _chunk("docs/c.md", at=at, line=2),
        _chunk("docs/d.md", at=at, line=2),
        _chunk("docs/e.md", at=at, line=2, revision=0),
    ]
    out = await _search(monkeypatch, rows, chunks)
    by_uri = {h.source_uri: h.text_range for h in out.results}
    found = by_uri["docs/a.md"]
    assert found is not None
    assert (found.char_start, found.char_end) == (at, len(TEXT))
    assert (found.line_start, found.line_end) == (2, 2)
    assert [by_uri[f"docs/{n}.md"] for n in "bcde"] == [None] * 4


async def test_a_row_written_again_over_the_same_text_keeps_its_chunks_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a chunk of the live revision loses its range because a write that left
    the text alone (a metadata or access-list edit) put the row at a later version than
    the chunk's."""
    at = TEXT.index("The wicks")
    rows = [_row("docs/a.md", {}, version=7)]
    out = await _search(monkeypatch, rows, [_chunk("docs/a.md", at=at, line=2)])
    found = out.results[0].text_range
    assert found is not None and (found.char_start, found.line_start) == (at, 2)


async def test_authority_is_the_source_s_grade(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a hit's authority is not its source's grade in the lifecycle read, when
    a hit no source wrote is graded, or when a failed lifecycle read grades anything."""
    meta = {"source_kind": "notion", "source_name": "wiki", "source_document_id": "p1"}
    rows = [_row("https://wiki.example.com/p1", meta, SYNC_WORKER_ACTOR), _row("docs/a.md", {})]
    chunks = [
        _chunk("https://wiki.example.com/p1", source_class="imported"),
        _chunk("docs/a.md"),
    ]
    graded = LifecycleMap(authorities={("team", "wiki"): "primary", ("team", "docs"): "primary"})
    sources = {("team", "wiki"): SOURCE_ID}
    out = await _search(monkeypatch, rows, chunks, lifecycles=graded, sources=sources)
    grades = {h.source_uri: h.authority for h in out.results}
    assert grades == {"https://wiki.example.com/p1": "primary", "docs/a.md": "unrated"}

    out = await _search(monkeypatch, rows, chunks, lifecycles=None, sources=sources)
    assert {h.authority for h in out.results} == {"unrated"}


async def test_ranked_by_says_what_ordered_the_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a reranked hit does not name its reranker or carry its score, a hit
    past the reranker's head does not name the fusion or carries a score, or a search
    ordered by date claims either."""
    from server.memory.app import rerank

    rows = [_row(f"docs/{n}.md", {}) for n in range(3)]
    chunks = [_chunk(f"docs/{n}.md", score=0.9 - n / 10) for n in range(3)]
    out = await _search(monkeypatch, rows, chunks)
    assert [h.ranked_by for h in out.results] == ["fusion"] * 3

    def scored_reversed(**kw: Any) -> list[Any]:
        for i, c in enumerate(kw["candidates"]):
            c.rank_score = i / 10
        return kw["candidates"][::-1]

    monkeypatch.setattr(rerank, "rerank", AsyncMock(side_effect=scored_reversed))
    monkeypatch.setattr(app, "_rerank_pool", lambda _endpoint: 2)
    out = await _search(monkeypatch, rows, chunks, reranker="fake")
    assert out.reranked_by == "fake"
    assert [(h.source_uri, h.ranked_by, h.rerank_score) for h in out.results] == [
        ("docs/1.md", "rerank:fake", 0.1),
        ("docs/0.md", "rerank:fake", 0.0),
        ("docs/2.md", "fusion", None),
    ]

    dated = [_chunk(f"docs/{n}.md", matched=()) for n in range(3)]
    out = await _search(monkeypatch, rows, dated, order="recent", query="")
    assert [h.ranked_by for h in out.results] == [None] * 3


async def test_a_literal_request_leads_every_hit_s_match_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hit a `contains` request kept does not list `literal` first."""
    out = await _search(
        monkeypatch, [_row("docs/a.md", {})], [_chunk("docs/a.md")], contains="wick"
    )
    assert out.results[0].matched_by == ["literal", "words", "meaning"]


async def test_a_chunk_only_the_literal_leg_found_lists_literal_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hit the query's identifier alone found lists another kind, or none."""
    chunk = _chunk("docs/a.md", matched=("literal",))
    out = await _search(
        monkeypatch, [_row("docs/a.md", {})], [chunk], query="why x-ab-12", literal="auto"
    )
    assert out.results[0].matched_by == ["literal"]


async def test_an_item_s_own_author_is_named_when_no_passage_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the author the item's source names is not served beside the hit, or
    when a stored author that is no name is."""
    rows = [
        _row("docs/a.md", {"source_author": "Ana Example"}),
        _row("docs/b.md", {"source_author": "ana@example.com"}),
    ]
    out = await _search(monkeypatch, rows, [_chunk("docs/a.md"), _chunk("docs/b.md")])
    by_uri = {h.source_uri: h.locator for h in out.results}
    assert by_uri["docs/a.md"] is not None
    assert by_uri["docs/a.md"]["authors"] == [
        {"name": "Ana Example", "at": None, "permalink": None}
    ]
    assert by_uri["docs/a.md"]["authors_total"] == 1
    assert not (by_uri["docs/b.md"] or {}).get("authors")
