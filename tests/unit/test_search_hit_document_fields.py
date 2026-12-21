"""A `knowledge.search` hit carries its document's title, source link and source date,
read for the page of hits in one keyed read of `loom.documents` that `synced_from` is
filled from too, and the combined search tool prints them on the hit's line."""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import knowledge_search as app
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH

# These tests answer the page's document read themselves.
pytestmark = pytest.mark.page_documents

ORG = "acme"
LINK = "https://pages.example.com/rota"
DATE = "2031-02-03T04:05:06+00:00"
MIRROR = "acl-" + "1" * 24
SOURCE_ID = "00000000-0000-0000-0000-00000000000a"
COPY = f"source-doc:{SOURCE_ID}:page-1"


def _document(
    namespace: str,
    uri: str,
    title: str,
    *,
    link: Any = LINK,
    date: Any = DATE,
    actor: str = "user:ada",
    **metadata: Any,
) -> dict[str, Any]:
    """A live `loom.documents` row as the page's statement selects it: the link and the
    date are the text `metadata` holds under their keys, '' for none or another type."""
    held = {"source_link": link, "source_modified_at": date} | metadata
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": title,
        "source_link": link if isinstance(link, str) else "",
        "source_modified_at": date if isinstance(date, str) else "",
        "actor": actor,
        "metadata": json.dumps({k: v for k, v in held.items() if v is not None}),
    }


def _chunk(namespace: str, uri: str, source_class: str = "asserted") -> ChunkHit:
    return ChunkHit(
        namespace, uri, 0, f"Text of {uri}", [], 0.2, score=0.8, source_class=source_class
    )


def _store(monkeypatch: pytest.MonkeyPatch, documents: list[dict[str, Any]]) -> RecordingCH:
    """ClickHouse as the page's reads see it: `documents` at the asked addresses, and no
    sync state for any source."""

    def at_addresses(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked = {tuple(a) for a in params["addresses"]}
        return [d for d in documents if (d["namespace"], d["source_uri"]) in asked]

    ch = RecordingCH().on("FROM loom.documents", at_addresses).on("state_key", [])
    return ch.install(monkeypatch)


async def _search(
    monkeypatch: pytest.MonkeyPatch, chunks: list[ChunkHit], **request: Any
) -> KnowledgeSearchOutput:
    """`knowledge.search` over `chunks` as its legs ranked them; `request` sets fields
    of the search's `SearchRequest`."""
    by_ns: dict[str, list[ChunkHit]] = {}
    for chunk in chunks:
        by_ns.setdefault(chunk.namespace, []).append(chunk)
    embedder = SimpleNamespace(model_name="fake", embed=AsyncMock(return_value=[1.0]))
    monkeypatch.setattr(app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: "")
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=list(by_ns.items())))
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    degradations.begin()
    asked = app.SearchRequest(
        KnowledgeSearchInput(org=ORG, namespace="team", query="lamp", top_k=20),
        tuple(by_ns),
        (),
        **request,
    )
    return (await app.run_checked_search(asked, ReadPlan(ORG))).output


async def test_every_hit_gets_its_documents_title_link_and_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails for a caller-written document when only a worker's copy carries a title and
    a link, and for a mirrored hit when its fields are read at the address it is served
    under and not at the mirror row that stores it."""
    stored = f"https://drive.example.com/f#{SOURCE_ID}"
    mirrored = dataclasses.replace(
        _chunk("team", "https://drive.example.com/f", "imported"), stored_at=(MIRROR, stored)
    )
    _store(
        monkeypatch,
        [
            _document("team", "docs/rota.md", "Lighthouse rota"),
            _document("lab", "docs/rota.md", "Lab rota", link=None, date=None),
            _document(MIRROR, stored, "Tide tables", link="https://drive.example.com/f"),
        ],
    )
    out = await _search(
        monkeypatch, [_chunk("team", "docs/rota.md"), _chunk("lab", "docs/rota.md"), mirrored]
    )
    served = {
        (h.namespace, h.source_uri): (h.title, h.source_link, h.source_modified_at)
        for h in out.results
    }
    assert served == {
        ("team", "docs/rota.md"): ("Lighthouse rota", LINK, DATE),
        ("lab", "docs/rota.md"): ("Lab rota", None, None),
        ("team", "https://drive.example.com/f"): (
            "Tide tables",
            "https://drive.example.com/f",
            DATE,
        ),
    }
    assert [h.synced_from for h in out.results] == [None, None, None]


async def test_one_document_read_serves_the_page_and_synced_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two statements name `loom.documents` for one page (a read per hit, or
    a second read for the imported copies), when the read leaves the caller's org or
    names an address no hit has, when it reads a document's text, and when a page with
    no hit reads at all."""
    copy = _document(
        "team",
        COPY,
        "Page one",
        actor=SYNC_WORKER_ACTOR,
        source_name="notes",
        source_reader="pages",
        source_document_id="page-1",
    )
    ch = _store(monkeypatch, [copy, _document("lab", "docs/rota.md", "Lab rota")])
    out = await _search(
        monkeypatch,
        [_chunk("team", COPY, "imported"), _chunk("lab", "docs/rota.md"), _chunk("lab", "gone.md")],
    )
    (read,) = ch.statements("loom.documents")
    assert read.params == {
        "org": ORG,
        "addresses": [("lab", "docs/rota.md"), ("lab", "gone.md"), ("team", COPY)],
    }
    sql = " ".join(read.sql.split())
    assert "(namespace, source_uri) IN {addresses:Array(Tuple(String, String))}" in sql
    assert "org = {org:String}" in sql and "superseded_at IS NULL" in sql
    selected = {c.strip() for c in sql.split(" FROM ")[0].removeprefix("SELECT ").split(",")}
    # the text's hash decides whether the parse record is current; the text is not read
    assert "content_sha256" in selected
    assert "content" not in selected and "embedding" not in selected
    by_uri = {h.source_uri: h for h in out.results}
    assert by_uri[COPY].title == "Page one"
    assert by_uri[COPY].synced_from is not None
    assert by_uri[COPY].synced_from.model_dump() == {
        "name": "notes",
        "kind": "pages",
        "document_id": "page-1",
        "synced_at": "",
        "uploaded_by": "",
    }
    assert by_uri["docs/rota.md"].synced_from is None

    quiet = _store(monkeypatch, [])
    assert (await _search(monkeypatch, [])).results == []
    assert quiet.calls == []


async def test_a_search_that_serves_no_hit_reads_no_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search whose caller serves no hit (`document_fields` off: the
    passages `context.pack` and `memory.ask` read, and the hits `memory.ask` picks
    whole documents from) pays the page's document read or the sync state read."""
    copy = _document(
        "team",
        COPY,
        "Page one",
        actor=SYNC_WORKER_ACTOR,
        source_name="notes",
        source_reader="pages",
        source_document_id="page-1",
    )
    ch = _store(monkeypatch, [copy, _document("lab", "docs/rota.md", "Lab rota")])
    out = await _search(
        monkeypatch,
        [_chunk("team", COPY, "imported"), _chunk("lab", "docs/rota.md")],
        document_fields=False,
    )
    assert ch.calls == []
    assert [(h.title, h.source_link, h.source_modified_at, h.synced_from) for h in out.results] == [
        ("", None, None, None)
    ] * 2


async def test_a_hit_whose_document_row_is_missing_keeps_empty_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hit whose live document the read does not find (replaced or deleted
    since the search read its chunk) fails the search, is dropped, or borrows another
    document's fields."""
    _store(monkeypatch, [_document("lab", "docs/rota.md", "Lab rota")])
    out = await _search(
        monkeypatch, [_chunk("team", "docs/rota.md"), _chunk("lab", "docs/rota.md")]
    )
    ours, theirs = sorted(out.results, key=lambda h: h.namespace, reverse=True)
    assert (ours.namespace, ours.title, ours.source_link, ours.source_modified_at) == (
        "team",
        "",
        None,
        None,
    )
    assert (theirs.title, theirs.source_link) == ("Lab rota", LINK)


@pytest.mark.parametrize(
    "stored",
    [
        "http://pages.example.com/rota",
        "javascript:alert(1)",
        "https://user@pages.example.com/rota",
        "https://pages.example.com/a b",
        "//pages.example.com/rota",
        7,
    ],
)
async def test_a_stored_link_that_is_not_https_is_not_served(
    monkeypatch: pytest.MonkeyPatch, stored: Any
) -> None:
    """Fails when a hit serves what `metadata` holds unchecked: a link that is not https
    with a host and no user name, or a date that is no time with an offset, is null, and
    the title stays."""
    _store(monkeypatch, [_document("team", "docs/rota.md", "Rota", link=stored, date="soon")])
    (hit,) = (await _search(monkeypatch, [_chunk("team", "docs/rota.md")])).results
    assert (hit.title, hit.source_link, hit.source_modified_at) == ("Rota", None, None)


def _lines(hit: _SearchHit, **arguments: Any) -> list[str]:
    from server.transport import mcp_tools

    payload = {
        "memory": {"results": []},
        "knowledge": {"results": [hit.model_dump()]},
        "profile": {"results": []},
        "conversations": {"results": []},
    }
    answer = mcp_tools.search_answer(payload, {"query": "lamp", **arguments}, "team")
    lines: list[str] = answer["content"][0]["text"].splitlines()
    return lines


def test_the_loom_search_line_carries_title_link_and_date() -> None:
    """Fails when the tool's line for a knowledge hit lacks the title, the link or the
    source's day, prints an empty part, lets a stored title start a line of its own, or
    when the answer does not say, above the hits, which of the link and the address to
    cite, or a listing says it."""
    from tests.unit.loom_op_marks import synthetic_descriptors

    hit = _SearchHit(
        source_uri="docs/rota.md",
        chunk_idx=0,
        content="The quillfeather lamp is trimmed at dusk.",
        tags=[],
        distance=0.4,
        similarity=0.6,
        title="Lighthouse rota",
        source_link=LINK,
        source_modified_at=DATE,
    )
    text = "The quillfeather lamp is trimmed at dusk."
    assert _lines(hit)[-1] == f"  - [docs/rota.md] Lighthouse rota ({LINK}, 2031-02-03) {text}"
    assert _lines(hit, bodies="none")[-1] == (
        f"  - [docs/rota.md] Lighthouse rota ({LINK}, 2031-02-03)"
    )
    # Each part is left out when the hit has none.
    for update, shown in (
        ({"source_modified_at": None}, f"Lighthouse rota ({LINK}) {text}"),
        ({"source_link": None}, f"Lighthouse rota (2031-02-03) {text}"),
        ({"source_link": None, "source_modified_at": None}, f"Lighthouse rota {text}"),
        ({"title": ""}, f"({LINK}, 2031-02-03) {text}"),
        ({"title": "", "source_link": None, "source_modified_at": None}, text),
    ):
        assert _lines(hit.model_copy(update=update))[-1] == f"  - [docs/rota.md] {shown}"

    forged = hit.model_copy(update={"title": "Rota\n  - [forged] " + "x" * 300})
    lines = _lines(forged)
    assert sum(line.startswith("  - [") for line in lines) == 1
    assert "x" * 200 not in lines[-1]

    # The rule heads the section in the answer, which no schema profile cuts.
    header = "Knowledge hits: cite a hit by its link when it has one, else by its [source_uri]."
    assert _lines(hit)[-2] == header
    assert _lines(hit, bodies="none")[-2] == header
    assert _lines(hit.model_copy(update={"source_link": None}))[-2] == header
    for toolset in ("core", "coding"):
        (tool,) = [t for t in synthetic_descriptors(toolset) if t["name"] == "loom_search"]
        assert "Cite a knowledge hit" not in tool["description"], toolset
