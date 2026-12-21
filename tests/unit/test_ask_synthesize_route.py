"""A summary-shaped memory.ask goes to the whole document."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.memory.domain import ask_routing
from tests.unit.ask_knowledge_fake import checked_reply, route_scope
from tests.unit.ask_knowledge_fake import ordinary_knowledge_scope as ordinary_knowledge_scope

pytestmark = pytest.mark.usefixtures("ordinary_knowledge_scope")


@pytest.mark.parametrize(
    "q",
    [
        "Summarize the incident report",
        "give me a TL;DR of this thread",
        "What is this document about?",
        "What are the main themes across the whole book",
        "key takeaways from the design review",
    ],
)
def test_corpus_tasks_detected(q):
    assert ask_routing.is_corpus_task(q)


@pytest.mark.parametrize(
    "q",
    [
        "When did Alice move to Paris?",
        "which port does the server listen on",
        "who reviewed PR 412",
        "",
    ],
)
def test_needle_questions_not_routed(q):
    assert not ask_routing.is_corpus_task(q)


def _hits(*uris, namespace="n"):
    return [SimpleNamespace(source_uri=u, namespace=namespace, tags=[]) for u in uris]


def test_pick_documents_takes_the_concentrated_ones_in_order():
    hits = _hits("b", "a", "a", "b", "a", "c")
    assert ask_routing.pick_documents(hits, min_share=0.5) == [("n", "a")]
    # c has one hit
    assert ask_routing.pick_documents(hits, min_share=0.9) == [("n", "a"), ("n", "b")]


def test_pick_documents_empty_when_spread_thin():
    assert ask_routing.pick_documents(_hits("a", "b", "c", "d")) == []
    assert ask_routing.pick_documents([]) == []
    assert ask_routing.pick_documents(_hits("", "")) == []


def test_pick_documents_caps_at_max_docs():
    hits = _hits("a", "a", "b", "b", "c", "c", "d", "d")
    assert ask_routing.pick_documents(hits, max_docs=2, min_share=1.0) == [("n", "a"), ("n", "b")]


def test_pick_documents_counts_one_uri_in_two_namespaces_apart():
    # A collection's search reads the collections inside it: one README in each is two documents.
    hits = _hits("README.md", namespace="col-a") + _hits("README.md", namespace="col-b")
    assert ask_routing.pick_documents(hits) == []
    hits = _hits("README.md", "README.md", namespace="col-a") + _hits(
        "README.md", namespace="col-b"
    )
    assert ask_routing.pick_documents(hits) == [("col-a", "README.md")]


@pytest.mark.asyncio
async def test_handler_routes_only_when_flag_on_and_documents_concentrate(monkeypatch):
    from server.knowledge.api.models_knowledge import KnowledgeSynthesizeOutput
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.app.ask import handler as h

    calls: list[str] = []
    document_fields: list[bool] = []

    async def fake_search(request, _plan):
        calls.append("search")
        document_fields.append(request.document_fields)
        return checked_reply(SimpleNamespace(results=_hits("doc://r", "doc://r", "doc://x")))

    async def fake_synth(inp):
        calls.append("synth:" + ",".join(inp.source_uris))
        return KnowledgeSynthesizeOutput(
            answer="The report says X.",
            windows=2,
            chunks_read=9,
            documents=1,
            reduce_rounds=1,
            model="m",
        )

    import server.knowledge.app.knowledge_search as ks
    import server.knowledge.app.synthesize as ksyn

    monkeypatch.setattr(ks, "run_checked_search", fake_search)
    monkeypatch.setattr(ksyn, "handle_knowledge_synthesize", fake_synth)
    inp = MemoryAskInput(org="o", namespace="n", query="summarize the report")

    out = await h._maybe_route_to_synthesize(inp, await route_scope(inp))
    assert out is not None
    assert out.answer == "The report says X."
    assert out.route_reason == "knowledge_synthesize:1_docs"
    assert out.synth_model == "m"
    assert calls == ["search", "synth:doc://r"]
    # The route counts hits per document and serves none: its search reads no document.
    assert document_fields == [False]

    # Memories only: the route never runs.
    calls.clear()
    no_synth = MemoryAskInput(
        org="o", namespace="n", query="summarize the report", allow_synthesis=False
    )
    assert await h._maybe_route_to_synthesize(no_synth, await route_scope(no_synth)) is None
    assert calls == []

    # A needle question never reaches the knowledge plane.
    calls.clear()
    needle = MemoryAskInput(org="o", namespace="n", query="who wrote the report")
    assert await h._maybe_route_to_synthesize(needle, await route_scope(needle)) is None
    assert calls == []


@pytest.mark.asyncio
async def test_handler_falls_through_when_synthesis_abstains(monkeypatch):
    import server.knowledge.app.knowledge_search as ks
    import server.knowledge.app.synthesize as ksyn
    from server.knowledge.api.models_knowledge import KnowledgeSynthesizeOutput
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.app.ask import handler as h

    async def fake_search(request, _plan):
        return checked_reply(SimpleNamespace(results=_hits("doc://r", "doc://r")))

    async def fake_synth(inp):
        return KnowledgeSynthesizeOutput(
            answer="",
            windows=0,
            chunks_read=0,
            documents=0,
            reduce_rounds=0,
            abstain=True,
            abstain_reason="no_content",
        )

    monkeypatch.setattr(ks, "run_checked_search", fake_search)
    monkeypatch.setattr(ksyn, "handle_knowledge_synthesize", fake_synth)
    inp = MemoryAskInput(org="o", namespace="n", query="overview of the report")
    assert await h._maybe_route_to_synthesize(inp, await route_scope(inp)) is None


@pytest.mark.asyncio
async def test_route_count_only_names_documents_the_synthesis_actually_read(monkeypatch):
    import server.knowledge.app.knowledge_search as search
    import server.knowledge.app.synthesize as synthesize
    from server.knowledge.api.models_knowledge import KnowledgeSynthesizeOutput
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.app.ask import handler

    async def find(_request, _plan):
        return checked_reply(SimpleNamespace(results=_hits("a", "a", "b", "b", "c", "d")))

    async def synthesize_one(input):
        assert (input.namespace, input.source_uris) == ("n", ["a", "b"])
        return KnowledgeSynthesizeOutput(
            answer="One retained document", documents=1, windows=1, chunks_read=1, reduce_rounds=1
        )

    monkeypatch.setattr(search, "run_checked_search", find)
    monkeypatch.setattr(synthesize, "handle_knowledge_synthesize", synthesize_one)
    input = MemoryAskInput(org="o", namespace="n", query="summarize these reports")
    result = await handler._maybe_route_to_synthesize(input, await route_scope(input))
    assert result is not None and result.route_reason == "knowledge_synthesize:1_docs"


@pytest.mark.asyncio
async def test_a_collections_route_reads_the_document_where_it_sits(monkeypatch):
    """Hits that concentrate on a document of a collection inside the one asked are read in
    that collection; documents spread over several collections do not route."""
    import server.knowledge.app.knowledge_search as search
    import server.knowledge.app.synthesize as synthesize
    from server.knowledge.api.models_knowledge import KnowledgeSynthesizeOutput
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.app.ask import handler

    found: list[SimpleNamespace] = []
    read: list[tuple[str, list[str]]] = []

    async def find(_request, _plan):
        return checked_reply(SimpleNamespace(results=found))

    async def synthesize_where(input):
        read.append((input.namespace, input.source_uris))
        return KnowledgeSynthesizeOutput(
            answer="The deploy notes say Y.", documents=1, windows=1, chunks_read=3, reduce_rounds=1
        )

    monkeypatch.setattr(search, "run_checked_search", find)
    monkeypatch.setattr(synthesize, "handle_knowledge_synthesize", synthesize_where)
    ask = MemoryAskInput(org="o", namespace="col-eng", query="summarize the deploy notes")

    found[:] = _hits("deploy.md", "deploy.md", "deploy.md", namespace="col-eng-db") + _hits(
        "README.md", namespace="col-eng"
    )
    result = await handler._maybe_route_to_synthesize(ask, await route_scope(ask))
    assert result is not None and result.answer == "The deploy notes say Y."
    assert read == [("col-eng-db", ["deploy.md"])]

    read.clear()
    # a.md holds 2 of 5 hits, short of half, so the pick takes b.md in another collection too.
    found[:] = (
        _hits("a.md", "a.md", namespace="col-eng-db")
        + _hits("b.md", "b.md", namespace="col-eng-web")
        + _hits("c.md", namespace="col-eng")
    )
    assert await handler._maybe_route_to_synthesize(ask, await route_scope(ask)) is None
    assert read == []
