"""Search renewal owns one fallback, and span helpers preserve proof loss."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
from server.knowledge.app import knowledge_search as app
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_corpus import LostCorpus


@pytest.mark.parametrize(
    "failure", [RuntimeError("provider unavailable"), asyncio.CancelledError()]
)
async def test_failed_ordinary_fallback_is_never_retried_or_replaced_by_the_old_reply(failure):
    initial = KnowledgeSearchOutput(results=[], embedding_model="fake-model")
    renderer = SimpleNamespace(marked=True, render=AsyncMock(side_effect=failure))
    proofs = SimpleNamespace(check=AsyncMock(side_effect=LostCorpus()))
    result = app.CheckedSearch(initial, proofs, renderer, [], 0)
    with pytest.raises(type(failure)):
        await result.current()
    with pytest.raises(LostCorpus, match="^document access changed$"):
        await result.current()
    renderer.render.assert_awaited_once()
    assert result.marked


async def test_concurrent_renewals_render_and_cache_one_complete_ordinary_fallback():
    initial = KnowledgeSearchOutput(results=[], embedding_model="fake-model")
    fallback = KnowledgeSearchOutput(results=[], embedding_model="fake-model", stale_dropped=7)
    entered, release = asyncio.Event(), asyncio.Event()

    async def render(*_args):
        entered.set()
        await release.wait()
        return fallback

    renderer = SimpleNamespace(marked=True, render=AsyncMock(side_effect=render))
    proofs = SimpleNamespace(check=AsyncMock(side_effect=LostCorpus()))
    result = app.CheckedSearch(initial, proofs, renderer, [], 7)
    first = asyncio.create_task(result.current())
    await entered.wait()
    second = asyncio.create_task(result.current())
    await asyncio.sleep(0)
    renderer.render.assert_awaited_once_with([], 7)
    release.set()
    assert await first is await second is await result.current() is fallback
    renderer.render.assert_awaited_once()


async def test_forced_ordinary_fallback_is_cached_without_readmitting_valid_mirrors():
    initial = KnowledgeSearchOutput(results=[], embedding_model="fake-model")
    fallback = KnowledgeSearchOutput(results=[], embedding_model="fake-model", stale_dropped=7)
    renderer = SimpleNamespace(marked=True, render=AsyncMock(return_value=fallback))
    proofs = SimpleNamespace(check=AsyncMock())
    result = app.CheckedSearch(initial, proofs, renderer, [], 7)
    first, second = await asyncio.gather(result.ordinary(), result.current())
    assert first is second is await result.ordinary() is fallback
    assert result.lost and result.proofs is None
    proofs.check.assert_not_awaited()
    renderer.render.assert_awaited_once_with([], 7)


async def test_initially_ordinary_reply_needs_no_additional_provider_or_query_work():
    initial = KnowledgeSearchOutput(results=[], embedding_model="fake-model")
    renderer = SimpleNamespace(
        marked=True, render=AsyncMock(side_effect=AssertionError("no retry"))
    )
    result = app.CheckedSearch(initial, None, renderer, [], 0)
    assert await result.ordinary() is await result.current() is initial
    assert not result.lost
    renderer.render.assert_not_awaited()


@pytest.mark.parametrize("many", [False, True])
@pytest.mark.parametrize("lost", ["before", "during", "never"])
async def test_each_span_embedding_is_guarded_and_proof_loss_is_not_swallowed(
    monkeypatch, many, lost
):
    from server.memory.app import spans

    state = {"lost": lost == "before", "calls": 0}

    async def check():
        if state["lost"]:
            raise LostCorpus()

    async def embed(_text):
        state["calls"] += 1
        if lost == "during":
            state["lost"] = True
        return [1.0]

    async def embed_many(_texts):
        state["calls"] += 1
        if lost == "during":
            state["lost"] = True
        return [[1.0], [1.0]]

    async def best_spans(_query, _chunks, batch):
        await batch(["window one", "window two"])
        return [SimpleNamespace(text="Nearest span", start=0, end=12, similarity=1.0)]

    monkeypatch.setattr(spans, "best_spans", best_spans)
    embedder = SimpleNamespace(embed=embed)
    if many:
        embedder.embed_many = embed_many
    proofs = SimpleNamespace(check=AsyncMock(side_effect=check))
    [hit] = app._as_search_hits(
        [
            ("team", [ChunkHit("team", "gdrive:private", 0, "Private chunk", [], 0.2)]),
        ]
    )
    if lost == "never":
        await app._narrow_spans(embedder, [1.0], [hit], proofs=proofs)
        assert hit.span == "Nearest span" and state["calls"] == (1 if many else 2)
        assert proofs.check.await_count == (2 if many else 4)
    else:
        with pytest.raises(LostCorpus):
            await app._narrow_spans(embedder, [1.0], [hit], proofs=proofs)
        assert not hit.span and state["calls"] == (0 if lost == "before" else 1)


def _rerank_fails_then(monkeypatch, *checks):
    """A marked search over two mirrored hits whose rerank times out, its proof checks
    answering `checks` in turn; the ordinary pass holds one hit, so it is not reranked."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import source_access, source_search_passes
    from server.observability import degradations

    async def rerank(_endpoint, _query, hits, _top):
        degradations.partial("rerank", "input_order_kept", TimeoutError())
        return hits, False

    proofs = SimpleNamespace(mirrored=True, check=AsyncMock(side_effect=list(checks)))
    mirrored = [("team", [ChunkHit("team", f"gdrive:{n}", 0, n, [], 0.1, score=0.9) for n in "ab"])]
    ordinary = [("team", [ChunkHit("team", "ordinary:one", 0, "Ordinary", [], 0.1, score=0.9)])]
    embedder = SimpleNamespace(model_name="fake", embed=AsyncMock(return_value=[1.0]))
    monkeypatch.setattr(
        source_search_passes, "SearchPasses", lambda _plan: SimpleNamespace(proofs=proofs)
    )
    monkeypatch.setattr(app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: "rerank")
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_marked", AsyncMock(return_value=(mirrored, ordinary, 0)))
    monkeypatch.setattr(app, "_rerank", rerank)
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    monkeypatch.setattr(
        app.hit_marks, "read", AsyncMock(return_value=app.hit_marks.ServedPage({}, {}))
    )
    degradations.begin()
    request = app.SearchRequest(
        KnowledgeSearchInput(org="acme", namespace="team", query="q"), ("team",), ()
    )
    return app.run_checked_search(request, source_access.ReadPlan("acme", marked=True))


async def test_a_render_that_lost_a_document_takes_its_rerank_note_with_it(monkeypatch):
    """The rerank timed out, then the proof check lost a mirrored document: the ordinary
    render is served, and names no rerank it never ran."""
    from server.observability import degradations

    result = await _rerank_fails_then(monkeypatch, None, LostCorpus())
    assert result.lost
    assert [h.source_uri for h in result.output.results] == ["ordinary:one"]
    assert degradations.current() == []


async def test_a_later_fallback_replaces_the_served_renders_notes(monkeypatch):
    """A render served with its rerank note, then renewed after the document was lost:
    the ordinary fallback's notes replace it."""
    from server.observability import degradations

    result = await _rerank_fails_then(monkeypatch, None, None, None, LostCorpus())
    assert degradations.current() == ["rerank: input_order_kept (TimeoutError)"]
    output = await result.current()
    assert [h.source_uri for h in output.results] == ["ordinary:one"]
    assert degradations.current() == []


async def test_a_served_render_carries_its_unkeepable_mark_to_the_callers_unit(monkeypatch):
    """A render's scoped list is held as it stands: a mark set in it keeps the caller's
    unit out of its caches, though it names nothing."""
    from server.observability import degradations

    async def marks(_endpoint, _query, hits, _top):
        degradations.unkeepable()
        return hits, True

    pending = _rerank_fails_then(monkeypatch, None, None, None, None)
    monkeypatch.setattr(app, "_rerank", marks)
    with degradations.unit():
        result = await pending
        assert not result.lost
        assert degradations.current() == [] and not degradations.keepable()


async def test_a_fallback_whose_render_fails_names_nothing_of_the_discarded_render(monkeypatch):
    """The ordinary render raised: nothing of the search is served, so the mixed render's
    rerank note goes; the caller names the failure."""
    from server.observability import degradations

    result = await _rerank_fails_then(monkeypatch, None, None, None, LostCorpus())

    async def fails(*_a):
        raise RuntimeError("ordinary render failed")

    result._renderer = SimpleNamespace(marked=True, render=fails)
    with pytest.raises(RuntimeError):
        await result.current()
    assert degradations.current() == []
    with pytest.raises(LostCorpus):  # failed for good
        await result.ordinary()


@pytest.mark.parametrize("fail", [False, True], ids=["unused", "failed"])
async def test_a_wide_pass_the_ordinary_passages_drop_takes_its_notes_with_it(fail):
    from server.knowledge.api.models_knowledge import _SearchHit
    from server.knowledge.app.source_passages import CheckedPassages
    from server.observability import degradations

    def hit(uri):
        return _SearchHit(
            source_uri=uri,
            content=uri,
            chunk_idx=0,
            tags=[],
            distance=0.2,
            similarity=0.8,
            score=0.8,
        )

    def checked(uris, effect, *, fail_render=False, held=()):
        out = KnowledgeSearchOutput(results=[hit(u) for u in uris], embedding_model="m")

        async def render(*_a):
            if fail_render:
                raise RuntimeError("render failed")
            degradations.partial("knowledge", effect)
            return out

        proof = SimpleNamespace(mirrored=True, check=AsyncMock(), fresh=lambda: False)
        renderer = SimpleNamespace(marked=True, render=render)
        return app.CheckedSearch(out, proof, renderer, [], 0, held=degradations.hold(list(held)))

    degradations.begin()
    first = checked(["a", "b"], "spans_unnarrowed")
    wide = checked(
        ["a", "b", "c"],
        "wide_spans_unnarrowed",
        fail_render=fail,
        held=["rerank: input_order_kept (TimeoutError)"],
    )
    passages = CheckedPassages(first, wide, "reader", 2, None, [])
    assert [h.source_uri for h in await passages.ordinary()] == ["a", "b"]
    # the first pass's ordinary render is served with its note; the wide pass is not
    assert degradations.current() == ["knowledge: spans_unnarrowed"]


def _passes(monkeypatch, ordinary_first):
    """A marked passages read over a first pass of two hits that serve the reader, its
    ordinary render `ordinary_first`, and an eager wide pass of three; each pass's render
    notes `knowledge: pass_<top_k>`, and the first's ordinary render its own."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput, _SearchHit
    from server.knowledge.app import source_access, source_passages
    from server.observability import degradations

    def hit(uri):
        other = uri == "other"
        tags = ["source-kind:assistant_turn", "agent:other-bot"] if other else []
        return _SearchHit(
            source_uri=uri, content=uri, chunk_idx=0, tags=tags, distance=0.2, similarity=0.8
        )

    async def run(request, plan):
        k = request.input.top_k
        out = KnowledgeSearchOutput(results=[hit(u) for u in "abc"[:k]], embedding_model="m")

        async def render(*_a):
            degradations.partial("knowledge", "first_ordinary")
            return KnowledgeSearchOutput(
                results=[hit(u) for u in ordinary_first], embedding_model="m"
            )

        # the first pass read mirrors; the wide pass did not, so its fallback renders nothing
        proof = SimpleNamespace(mirrored=True, check=AsyncMock(), fresh=lambda: True)
        return app.CheckedSearch(
            out,
            proof if k == 2 else None,
            SimpleNamespace(marked=True, render=render),
            [],
            0,
            held=degradations.hold([f"knowledge: pass_{k}"]),
        )

    monkeypatch.setattr(app, "run_checked_search", run)
    degradations.begin()
    request = app.SearchRequest(
        KnowledgeSearchInput(org="acme", namespace="team", query="q", top_k=2), ("team",), ()
    )
    return source_passages.collect(request, source_access.ReadPlan("acme", marked=True), "reader")


async def test_a_marked_wide_pass_the_passages_leave_out_takes_its_notes_with_it(monkeypatch):
    from server.observability import degradations

    passages = await _passes(monkeypatch, "ab")
    assert [h.source_uri for h in passages.hits] == ["a", "b"]
    assert degradations.current() == ["knowledge: pass_2"]


async def test_a_wide_pass_a_later_fallback_serves_names_its_notes_again(monkeypatch):
    """Left out at first, then served by the ordinary answer, whose first pass drops a
    hit that serves another bot: the wide pass's render is the answer's again."""
    from server.observability import degradations

    passages = await _passes(monkeypatch, ["other", "a"])
    assert degradations.current() == ["knowledge: pass_2"]
    assert [h.source_uri for h in await passages.ordinary()] == ["a", "b"]
    assert degradations.current() == ["knowledge: first_ordinary", "knowledge: pass_8"]


async def test_discarded_passages_take_both_passes_notes_with_them(monkeypatch):
    from server.observability import degradations

    passages = await _passes(monkeypatch, ["other", "a"])
    await passages.ordinary()
    assert degradations.current() == ["knowledge: first_ordinary", "knowledge: pass_8"]
    passages.discard()
    assert degradations.current() == []
