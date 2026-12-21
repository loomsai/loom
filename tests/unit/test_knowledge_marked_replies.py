"""What a knowledge reply says once of its hits' code (`code_note`) and the sections its
ledger row names (`out_marked_sections`) are of the hits it serves: `knowledge.search`'s
as rendered, `loom_search`'s knowledge section's after its trims. Structured-only
clients read `code_note`, so it is tested on the answer, not on the text.

A defect these fail on: a note left empty while a served hit is marked, a note or a
ledger entry for a hit the reply dropped, or a ledger entry for a hit no mark lowered."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.domain.index.repo_documents import KIND_TAG
from server.core import request_work
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import hit_documents, hit_marks, source_access
from server.knowledge.app import knowledge_search as app
from server.knowledge.app.marks_read import ServedDocumentMarks
from server.knowledge.app.search import ChunkHit
from server.knowledge.domain.mark_notes import BRANCH_FIX_ONCE, TEMPLATES
from server.knowledge.store.documents import PageDocument
from server.memory.app.loom_search import fanout
from server.observability.event_args import request_work_columns
from tests.unit._search_plan import NO_DEADLINE, search_plan
from tests.unit._served_marks import check, mark
from tests.unit.checked_repo_search_fakes import install_repo_search
from tests.unit.test_loom_search_repo_decisions import BASE, _output, _stub_side_legs

ORG, NS = "acme", "docs"
STALE = "repo-doc:r1:docs/auth.md"  # a repository's document, its section `Auth` marked
FRESH = "doc://handbook"
TAGS = {STALE: [KIND_TAG, "repo:r1"], FRESH: []}
SAID = f"{TEMPLATES['once.indexed']} {BRANCH_FIX_ONCE}"


def _row(uri: str) -> PageDocument:
    return PageDocument(
        namespace=NS,
        source_uri=uri,
        title="",
        source_link="",
        source_modified_at="",
        actor="human:dana",
        metadata="{}",
        version=1,
        content_sha256="sha",
        format="",
        protected_by="",
        revision=1,
        hidden_json="",
        hidden_visible=(),
    )


def _page(*marked: str) -> hit_marks.ServedPage:
    docs = {
        (NS, uri): ServedDocumentMarks((NS, uri), None, (mark(),), (), {"r1": check()})
        for uri in marked
    }
    return hit_marks.ServedPage(docs, {"r1": "widgets"})


def _marked_sections() -> list[str]:
    columns = request_work_columns(request_work.current())
    return json.loads(columns.get("out_marked_sections", "[]"))


async def _search(monkeypatch: pytest.MonkeyPatch, *marked: str) -> KnowledgeSearchOutput:
    """`knowledge.search` over a page of STALE and FRESH, the documents `marked` holding
    an open mark on their section `Auth`."""
    chunks = [
        ChunkHit(
            NS,
            uri,
            0,
            f"Text of {uri}",
            TAGS[uri],
            0.2,
            section_path=("Auth",),
            score=score,
            ingested_at=datetime(2031, 2, 1),
        )
        for uri, score in ((STALE, 0.9), (FRESH, 0.8))
    ]
    request = app.SearchRequest(KnowledgeSearchInput(org=ORG, namespace=NS, query="q"), (NS,), ())
    embedder = SimpleNamespace(model_name="fake", embed=AsyncMock(return_value=[1.0]))
    monkeypatch.setattr(app, "resolve_search", AsyncMock(return_value=request))
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=source_access.ReadPlan(ORG))
    )
    monkeypatch.setattr(app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: "")
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=[(NS, chunks)]))
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    rows = [_row(uri) for uri in TAGS]
    monkeypatch.setattr(hit_documents.documents, "page_documents", AsyncMock(return_value=rows))
    monkeypatch.setattr(hit_marks, "read", AsyncMock(return_value=_page(*marked)))
    request_work.begin()
    return await app.handle_knowledge_search(request.input)


async def test_a_marked_hit_gives_the_search_its_note_and_its_ledger_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _search(monkeypatch, STALE)
    assert [h.source_uri for h in out.results] == [FRESH, STALE]
    assert out.code_note == out.model_dump()["code_note"] == SAID
    assert _marked_sections() == [f"{NS}|{STALE}#s1"]


async def test_a_page_with_no_marked_hit_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _search(monkeypatch)
    assert [h.source_uri for h in out.results] == [STALE, FRESH]
    assert out.code_note == "" and _marked_sections() == []


def _hit(uri: str, similarity: float, *, lowered: bool) -> _SearchHit:
    """A knowledge hit as the render leaves it: one an open mark lowered is changed."""
    hit = _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content=f"Text of {uri}",
        tags=TAGS.get(uri, []),
        distance=1 - similarity,
        similarity=similarity,
        namespace=NS,
        section_path=["Auth"],
    )
    if lowered:
        hit_marks.apply([hit], {(NS, uri): _row(uri)}, _page(uri), order="relevance")
    return hit


async def _loom_search(monkeypatch: pytest.MonkeyPatch, hits: list[_SearchHit]) -> dict[str, Any]:
    """loom_search's knowledge section around a knowledge leg whose render ranked `hits`
    and handed the request what it lowered."""

    async def memory_leg(_inp: Any, *, repo_namespace: str) -> Any:
        return _output([])

    async def knowledge_leg(_inp: Any, *, repo_namespace: str) -> KnowledgeSearchOutput:
        hit_marks.note_lowered(hits)
        return KnowledgeSearchOutput(results=hits, embedding_model="fake", code_note=SAID)

    _stub_side_legs(monkeypatch)
    monkeypatch.setattr(fanout, "memory_with_repo_decisions", memory_leg)
    install_repo_search(monkeypatch, knowledge_leg)
    request_work.begin()
    payload, _ = await fanout.search_sections(
        await search_plan(
            org=ORG,
            namespace=NS,
            agent="a",
            query=BASE.query,
            top_k=5,
            tags=[],
            kinds_first=[],
            namespace_scope="this",
            recipe="",
            bodies="excerpt",
            page="",
            explain=False,
            repo_namespace="",
            tracker_plan=None,
        ),
        NO_DEADLINE,
    )
    return payload["knowledge"]


async def test_loom_search_says_once_what_its_served_marked_hit_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    section = await _loom_search(
        monkeypatch, [_hit(FRESH, 0.9, lowered=False), _hit(STALE, 0.8, lowered=True)]
    )
    assert [h["source_uri"] for h in section["results"]] == [FRESH, STALE]
    assert section["code_note"] == SAID
    assert _marked_sections() == [f"{NS}|{STALE}#s1"]


async def test_a_marked_hit_below_the_floor_leaves_no_note_and_no_ledger_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the note or the ledger is taken from the leg's page, before the
    section dropped the stale hit under its similarity floor."""
    section = await _loom_search(
        monkeypatch, [_hit(FRESH, 0.9, lowered=False), _hit(STALE, 0.1, lowered=True)]
    )
    assert [h["source_uri"] for h in section["results"]] == [FRESH]
    assert section["code_note"] == "" and _marked_sections() == []
