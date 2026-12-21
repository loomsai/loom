"""An external reranker's order is the order memory.search returns
(`server/memory/app/search/ranking.py::_run_external_rerank`)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.search import ranking
from server.memory.domain.context_block import assemble_context_block


def _hit(key: str, score: float, session: str = "s1") -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"{key} in {session}",
        distance=1.0 - score,
        similarity=score,
        rank_score=score,
        source="fact",
        session_id=session,
        namespace="n",
    )


def _ctx(hits: list[_MemorySearchHit]) -> Any:
    return SimpleNamespace(
        input=SimpleNamespace(
            org="o", query="where does the user live now?", namespace="n", search_mode="semantic"
        ),
        endpoint="builtin:openai",
        prompt_template="",
        all_hits=hits,
        chronological_intent=None,
        actual_work={},
    )


def _reranker(order: list[str]) -> Any:
    """A reranker that returns the candidates whose excerpts are listed, in that order."""

    async def _rerank(*, candidates: list[Any], **_k: Any) -> list[Any]:
        by_text = {c.content_excerpt: c for c in candidates}
        return [by_text[t] for t in order]

    return _rerank


def _block(ctx: Any) -> list[str]:
    return [h.content_excerpt for h in assemble_context_block(ctx.all_hits, top_k=10)]


@pytest.mark.asyncio
async def test_the_block_keeps_the_rerankers_order(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx([_hit("user_name", 0.40), _hit("user_editor", 0.37), _hit("user_rust", 0.20)])
    order = ["user_editor in s1", "user_rust in s1", "user_name in s1"]
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reranker(order))
    await ranking._run_external_rerank(ctx)
    assert _block(ctx) == order
    # The scores are the pool's own, handed out in the reranker's order.
    assert [h.rank_score for h in ctx.all_hits] == [0.40, 0.37, 0.20]
    assert ctx.all_hits[0].score_components["rank_score_pre_rerank"] == 0.37


@pytest.mark.asyncio
async def test_rows_of_one_key_from_two_sessions_both_survive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extraction writes a key once per session: the reranker ranks each row."""
    ctx = _ctx([_hit("user_location", 0.37, "s1"), _hit("user_location", 0.33, "s3")])
    order = ["user_location in s3", "user_location in s1"]
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reranker(order))
    await ranking._run_external_rerank(ctx)
    assert _block(ctx) == order


@pytest.mark.asyncio
async def test_a_reranker_that_keeps_the_input_order_changes_no_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout or an unreadable reply keeps the input order: the scores stay as fused."""
    ctx = _ctx([_hit("user_name", 0.40), _hit("user_editor", 0.37)])

    async def _kept(*, candidates: list[Any], **_k: Any) -> list[Any]:
        return candidates

    monkeypatch.setattr("server.memory.app.rerank.rerank", _kept)
    await ranking._run_external_rerank(ctx)
    assert [(h.memory_key, h.rank_score) for h in ctx.all_hits] == [
        ("user_name", 0.40),
        ("user_editor", 0.37),
    ]
    # No pre-rerank score when nothing moved, and a trail of zero moves.
    assert all("rank_score_pre_rerank" not in h.score_components for h in ctx.all_hits)
    assert all(h.score_components["rerank_delta"] == 0.0 for h in ctx.all_hits)


@pytest.mark.asyncio
async def test_the_confidence_gates_read_the_fused_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reranker's pick can answer in words the query does not share: its low cosine at
    rank 1 must not make the response abstain on the answer it serves."""
    from server.memory.app.search.verdict import _gate_top_sim, gate_order

    ctx = _ctx([_hit("user_name", 0.40), _hit("user_location", 0.25)])
    order = ["user_location in s1", "user_name in s1"]
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reranker(order))
    await ranking._run_external_rerank(ctx)
    block = assemble_context_block(ctx.all_hits, top_k=10)
    assert [h.memory_key for h in block] == ["user_location", "user_name"]
    assert [h.memory_key for h in gate_order(block)] == ["user_name", "user_location"]
    assert _gate_top_sim(gate_order(block)) == pytest.approx(0.40)


def test_an_unreranked_block_is_gated_as_served() -> None:
    from server.memory.app.search.verdict import gate_order

    block = [_hit("b", 0.30), _hit("a", 0.50)]
    assert gate_order(block) is block


@pytest.mark.asyncio
async def test_a_score_tie_still_gates_on_the_fused_rank_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under rrf two rows often share a fused score; the fused order then breaks the tie
    on distance, and the gates read that row, not the reranker's pick."""
    from server.memory.app.search.verdict import _gate_top_sim, gate_order

    near, far = _hit("near", 0.5), _hit("far", 0.5)
    near.distance, far.distance = 0.3, 0.6
    ctx = _ctx([near, far])
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reranker(["far in s1", "near in s1"]))
    await ranking._run_external_rerank(ctx)
    block = assemble_context_block(ctx.all_hits, top_k=10)
    assert [h.memory_key for h in block] == ["far", "near"]
    assert _gate_top_sim(gate_order(block)) == pytest.approx(0.7)
    gated = gate_order(block)
    assert 1.0 - gated[1].distance == pytest.approx(0.4)


@pytest.mark.asyncio
async def test_the_retry_gate_reads_the_fused_rank_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The quality recipe's judge runs for a mid-range fused top cosine (0.35-0.65); the
    reranker's low-cosine pick at rank 1 must not skip it."""
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    fused_top, pick = _hit("user_location", 0.5), _hit("user_name", 0.3)
    # As the rerank trail stamps them: the pick moved up from 1 to 0, the fused top down.
    fused_top.score_components.update({"rerank_from": 0.0, "rerank_delta": -1.0})
    pick.score_components.update({"rerank_from": 1.0, "rerank_delta": 1.0})
    judged: list[str] = []

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        judged.append(query)
        return True, ""

    budget = SimpleNamespace(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
    )
    ctx = SimpleNamespace(
        input=SimpleNamespace(org="o", namespace="n", query="q", recipe="quality", _pass_depth=0),
        final_hits=[pick, fused_top],
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)
    await fallbacks._maybe_iterative_retry(ctx)
    assert judged == ["q"]


def test_a_reranked_chunks_lift_is_over_its_own_score() -> None:
    """The bounded lift records how far the parent boost lifted the row; a reranked row
    holds another rank's score, so the lift is read against its own fused score."""
    from server.memory.domain.query_planner import bound_component_lift

    chunk, fact = _hit("chunk", 0.9), _hit("fact", 0.5)
    chunk.score_components.update({"chunk_parent_boost": 0.3, "rank_score_pre_rerank": 0.7})
    assert bound_component_lift([chunk, fact]) == 1
    assert chunk.rank_score == pytest.approx(0.5 + 1e-6)
    # Own un-boosted score 0.7 - 0.3 = 0.4: lifted to just above the 0.5 ceiling.
    assert chunk.score_components["chunk_parent_lift"] == pytest.approx(0.1 + 1e-6)


@pytest.mark.asyncio
async def test_a_retrys_rows_carry_no_rerank_position_into_the_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry reranks its own pool: its positions are not on this pool's scale, so the
    rows it merges in are gated where they land, like any row that joins after the rerank."""
    import server.memory.app.search as search_pkg
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    parent = _hit("user_location", 0.5)
    parent.score_components["rerank_from"] = 0.0
    retry_row = _hit("user_employer", 0.45)
    retry_row.score_components.update(
        {"rerank_from": 0.0, "rerank_pos": 2.0, "rerank_delta": -2.0, "rerank_external": 1.0}
    )
    # The retry's own rerank handed it a rank's score, and its block served 0.9.
    retry_row.score_components["rank_score_pre_rerank"] = 1.2  # a parent-boosted chunk's raw
    retry_row.rank_score = 0.9

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        return False, "where does the user work?"

    async def _search(_input: Any) -> Any:
        return SimpleNamespace(results=[retry_row])

    budget = SimpleNamespace(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 5.0,
    )
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", query="q", recipe="quality", top_k=5),
        final_hits=[parent],
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)
    monkeypatch.setattr(search_pkg, "handle_memory_search", _search)
    await fallbacks._maybe_iterative_retry(ctx)
    merged = {h.memory_key: h for h in ctx.final_hits}
    assert set(merged) == {"user_location", "user_employer"}
    assert not {k for k in merged["user_employer"].score_components if k.startswith("rerank_")}
    # The score the retry's own block served, bounded on its scale; no pre-rerank marker.
    assert merged["user_employer"].rank_score == pytest.approx(0.9)
    assert "rank_score_pre_rerank" not in merged["user_employer"].score_components
    assert merged["user_location"].score_components["rerank_from"] == 0.0


def _sessions_of_one_key(scores: list[float]) -> list[_MemorySearchHit]:
    """A row of `user_city` from each of `len(scores)` sessions, one a day: the older the
    row, the better it ranks."""
    rows = [_hit("user_city", score, f"s{day}") for day, score in enumerate(scores, start=1)]
    for day, row in enumerate(rows, start=1):
        row.valid_at = f"2025-03-{day:02d} 09:00:00"
    return rows


@pytest.mark.asyncio
async def test_a_retry_row_does_not_unseat_a_keys_newest_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry sorts the merged rows by score and cuts to `top_k`. The key's newest row
    holds its seat's score, so a retry row that outscores the newest row's own match takes
    no seat from it: the pages were split with that row counted as served."""
    import server.memory.app.search as search_pkg
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    rows = _sessions_of_one_key([0.60, 0.58, 0.56, 0.50, 0.40])
    block = assemble_context_block(rows, top_k=3, per_key_cap=3)
    assert [h.session_id for h in block] == ["s1", "s2", "s5"]
    retry_row = _hit("user_employer", 0.50)  # above the newest row's own 0.40

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        return False, "where does the user work?"

    async def _search(_input: Any) -> Any:
        return SimpleNamespace(results=[retry_row])

    budget = SimpleNamespace(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 5.0,
    )
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", query="q", recipe="quality", top_k=3),
        final_hits=block,
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)
    monkeypatch.setattr(search_pkg, "handle_memory_search", _search)
    await fallbacks._maybe_iterative_retry(ctx)
    assert [(h.memory_key, h.session_id) for h in ctx.final_hits] == [
        ("user_city", "s1"),
        ("user_city", "s2"),
        ("user_city", "s5"),
    ]


def test_a_keys_newest_row_is_gated_where_its_match_ranked_it() -> None:
    """The margin is the top row's cosine less the runner-up's. A key's newest row holds
    its seat by date: read as the runner-up, its low cosine would widen the margin."""
    from server.memory.app.search.verdict import gate_order

    rows = _sessions_of_one_key([0.60, 0.55, 0.30])
    other = _hit("user_employer", 0.50)
    block = assemble_context_block([*rows, other], top_k=10, per_key_cap=2)
    assert [h.session_id for h in block] == ["s1", "s3", "s1"]
    assert block[2] is other
    gated = gate_order(block)
    assert [h.memory_key for h in gated] == ["user_city", "user_employer", "user_city"]
    assert 1.0 - gated[1].distance == pytest.approx(0.50)
    # A newest row that no served row outscores is read where it is served.
    alone = assemble_context_block(
        _sessions_of_one_key([0.60, 0.55, 0.30]), top_k=10, per_key_cap=2
    )
    assert [h.session_id for h in gate_order(alone)] == ["s1", "s3"]


@pytest.mark.asyncio
async def test_a_reranker_that_moved_nothing_leaves_the_floors_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout keeps the fused order; the floor then puts a weak lexical rank 1 last. The
    gates must read what an unreranked search would: the floor's order."""
    from server.memory.app.search.evidence import _apply_min_similarity_floor
    from server.memory.app.search.verdict import _gate_top_sim, gate_order

    weak, strong = _hit("lexical", 0.9), _hit("cosine", 0.5)
    weak.distance, strong.distance = 0.85, 0.4  # cosines 0.15 and 0.6

    async def _kept(*, candidates: list[Any], **_k: Any) -> list[Any]:
        return candidates

    ctx = _ctx([weak, strong])
    monkeypatch.setattr("server.memory.app.rerank.rerank", _kept)
    await ranking._run_external_rerank(ctx)
    block = assemble_context_block(ctx.all_hits, top_k=2)
    floored = _apply_min_similarity_floor(block, 0.2, top_k=2, mode="readmit")
    assert [h.memory_key for h in floored] == ["cosine", "lexical"]
    assert gate_order(floored) is floored
    assert _gate_top_sim(gate_order(floored)) == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_a_row_under_the_floor_stays_last_after_a_real_rerank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.search.evidence import _apply_min_similarity_floor
    from server.memory.app.search.verdict import _gate_top_sim, gate_order

    weak, a, b = _hit("lexical", 0.9), _hit("a", 0.5), _hit("b", 0.4)
    weak.distance, a.distance, b.distance = 0.85, 0.4, 0.5
    ctx = _ctx([weak, a, b])
    order = ["b in s1", "lexical in s1", "a in s1"]
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reranker(order))
    await ranking._run_external_rerank(ctx)
    block = assemble_context_block(ctx.all_hits, top_k=3)
    floored = _apply_min_similarity_floor(block, 0.2, top_k=3, mode="readmit")
    assert [h.memory_key for h in floored] == ["b", "a", "lexical"]
    assert [h.memory_key for h in gate_order(floored)] == ["a", "b", "lexical"]
    assert _gate_top_sim(gate_order(floored)) == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_a_kept_order_reranker_leaves_a_lifted_chunk_and_its_digest_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The block bounds a parent-boosted chunk against the whole pool, digests included: a
    reranker that kept the order must leave every score for that bound, so the block comes
    out exactly as it would without a reranker."""

    def _pool() -> list[_MemorySearchHit]:
        chunk, fact = _hit("chunk", 1.0), _hit("fact", 0.6)
        chunk.score_components["chunk_parent_boost"] = 0.4
        digest = _hit("summary:s1", 0.8)
        digest.source = "summary"
        return [chunk, fact, digest]

    async def _kept(*, candidates: list[Any], **_k: Any) -> list[Any]:
        return candidates

    plain = assemble_context_block(_pool(), top_k=10, bound_component_lifts=True)
    ctx = _ctx(_pool())
    monkeypatch.setattr("server.memory.app.rerank.rerank", _kept)
    await ranking._run_external_rerank(ctx)
    reranked = assemble_context_block(ctx.all_hits, top_k=10, bound_component_lifts=True)
    assert [(h.memory_key, h.rank_score) for h in reranked] == [
        (h.memory_key, h.rank_score) for h in plain
    ]


@pytest.mark.asyncio
async def test_a_pinned_row_below_a_boosted_one_keeps_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mention boost can lift an unpinned row above a pin; the reranker orders the other
    slots and the pinned row neither moves nor reads as moved."""
    boosted, pinned, a, b = (
        _hit("boosted", 0.95),
        _hit("finding_pr116016", 0.9),
        _hit("a", 0.5),
        _hit("b", 0.4),
    )
    pinned.score_components["identifier_match"] = 1.0

    async def _reverse(*, candidates: list[Any], **_k: Any) -> list[Any]:
        return list(reversed(candidates))

    ctx = _ctx([boosted, pinned, a, b])
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reverse)
    await ranking._run_external_rerank(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["b", "finding_pr116016", "a", "boosted"]
    assert pinned.score_components["rerank_delta"] == 0.0


@pytest.mark.asyncio
async def test_the_calibrator_reads_the_fused_top_and_margin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verdict phase feeds the calibrator the fused rank 1 and rank 2 cosines, and does
    not abstain on a reranked answer whose own cosine is low."""
    from server.memory.app.search import verdict
    from server.memory.domain import retrieval_calibration

    top, second, pick = _hit("top", 0.6), _hit("second", 0.5), _hit("pick", 0.25)
    ctx = _ctx([top, second, pick])
    order = ["pick in s1", "top in s1", "second in s1"]
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reranker(order))
    await ranking._run_external_rerank(ctx)
    block = assemble_context_block(ctx.all_hits, top_k=10)
    assert [h.memory_key for h in block] == ["pick", "top", "second"]

    seen: dict[str, Any] = {}
    real = retrieval_calibration.calibrate_retrieval

    def _spy(**kw: Any) -> Any:
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(retrieval_calibration, "calibrate_retrieval", _spy)
    ctx.actual_work, ctx.query_triples = {}, []
    run = SimpleNamespace(ns_calibration=None, graph_seeds=0, graph_neighbors=0, triples_matched=0)
    _cal, (abstain, _code, _reason) = verdict._calibrate_final_hits(ctx, run, block, 0)
    assert seen["top_similarity"] == pytest.approx(0.6)
    assert seen["second_similarity"] == pytest.approx(0.5)
    assert abstain is False


@pytest.mark.asyncio
async def test_an_identifier_match_keeps_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pinned exact match is the answer, and the reranker never reads the key it may
    have matched on: it orders only the rows behind the pin."""
    pinned, a, b = _hit("finding_pr116016", 0.9), _hit("a", 0.5), _hit("b", 0.4)
    pinned.score_components["identifier_match"] = 1.0
    seen: list[str] = []

    async def _reverse(*, candidates: list[Any], **_k: Any) -> list[Any]:
        seen.extend(c.memory_key for c in candidates)
        return list(reversed(candidates))

    ctx = _ctx([pinned, a, b])
    monkeypatch.setattr("server.memory.app.rerank.rerank", _reverse)
    await ranking._run_external_rerank(ctx)
    assert seen == ["a", "b"]
    assert [h.memory_key for h in assemble_context_block(ctx.all_hits, top_k=10)] == [
        "finding_pr116016",
        "b",
        "a",
    ]
    assert pinned.rank_score == pytest.approx(0.9)  # the pin keeps its own score


@pytest.mark.asyncio
async def test_a_pin_stays_above_a_digest_after_a_rerank(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handed-out scores are the pool's own, so a digest the block maps into the facts'
    band lands where it would without a reranker: under the identifier match."""
    pinned, chunk = _hit("finding_pr116016", 1.2 + 1e-6), _hit("chunk", 1.2)
    fact, other = _hit("fact", 0.6), _hit("other", 0.5)
    pinned.distance = 0.45  # cosine 0.55: the pin is what lifts it
    pinned.score_components["identifier_match"] = 1.0
    chunk.score_components.update({"chunk_parent_boost": 0.4, "rank_score_raw": 1.2})
    digest = _hit("summary:s1", 0.5)
    digest.source = "summary"
    ctx = _ctx([pinned, chunk, fact, other])
    monkeypatch.setattr(
        "server.memory.app.rerank.rerank", _reranker(["other in s1", "fact in s1", "chunk in s1"])
    )
    await ranking._run_external_rerank(ctx)
    block = assemble_context_block([*ctx.all_hits, digest], top_k=10, bound_component_lifts=True)
    keys = [h.memory_key for h in block]
    assert keys[0] == "finding_pr116016"
    assert keys.index("other") < keys.index("fact") < keys.index("chunk")


@pytest.mark.asyncio
async def test_a_single_unpinned_row_makes_no_reranker_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behind an identifier pin one row is left: the reranker could not reorder it, so it is
    not called and nothing is stamped."""
    called: list[int] = []

    async def _count(*, candidates: list[Any], **_k: Any) -> list[Any]:
        called.append(len(candidates))
        return candidates

    pinned, other = _hit("finding_pr116016", 0.9), _hit("other", 0.5)
    pinned.score_components["identifier_match"] = 1.0
    ctx = _ctx([pinned, other])
    monkeypatch.setattr("server.memory.app.rerank.rerank", _count)
    await ranking._run_external_rerank(ctx)
    assert called == [] and "external_rerank_used" not in ctx.actual_work
    assert not any(k.startswith("rerank_") for h in (pinned, other) for k in h.score_components)


@pytest.fixture
def stalled(monkeypatch: pytest.MonkeyPatch):
    """Every reranker kind configured, each one's call never answering, and a 0.05 s
    reranker timeout."""
    from server.memory.app import rerank as rerank_mod
    from server.observability import degradations, provider_health
    from server.settings import settings

    async def _never(*_a: Any, **_k: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 0.05)
    monkeypatch.setattr(
        type(settings), "rerank_endpoint_map", lambda self: {"ops": "https://rerank.example"}
    )
    monkeypatch.setenv("COHERE_API_KEY", "key")
    monkeypatch.setattr(rerank_mod, "_post", _never)
    monkeypatch.setattr(
        "server.llm.client.get_llm_client", lambda: SimpleNamespace(complete=_never)
    )
    provider_health.reset()
    degradations.begin()
    yield
    provider_health.reset()


def _failing() -> dict[str, bool]:
    from server.observability import provider_health

    return {k: v["failing"] for k, v in provider_health.status()["providers"].items()}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "label"), [("ops", "rerank"), ("builtin:cohere", "rerank:cohere")]
)
async def test_a_stalled_reranker_keeps_the_input_order_within_its_timeout(
    stalled, monkeypatch: pytest.MonkeyPatch, endpoint: str, label: str
) -> None:
    """The timeout covers the provider call, connect included, and reads in `degraded` and
    provider health as that reranker's own failure does; its next answer clears it."""
    import httpx

    from server.memory.app import rerank as rerank_mod
    from server.observability import degradations

    ctx = _ctx([_hit("user_name", 0.40), _hit("user_editor", 0.37)])
    ctx.endpoint = endpoint
    async with asyncio.timeout(1):
        await ranking._run_external_rerank(ctx)
    assert [(h.memory_key, h.rank_score) for h in ctx.all_hits] == [
        ("user_name", 0.40),
        ("user_editor", 0.37),
    ]
    assert degradations.current() == [f"{label}: input_order_kept (TimeoutError)"]
    assert _failing() == {label: True}

    async def _answers(url: str, body: Any, headers: Any) -> httpx.Response:
        return httpx.Response(
            200, json={"ranked": [], "results": []}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(rerank_mod, "_post", _answers)
    await ranking._run_external_rerank(ctx)
    assert _failing() == {label: False}


@pytest.mark.asyncio
async def test_a_stalled_llm_reranker_keeps_the_input_order_within_its_timeout(stalled) -> None:
    """The cut call reads in `degraded` and sets no health entry, since nothing records a
    success under rerank:openai."""
    from server.observability import degradations

    ctx = _ctx([_hit("user_name", 0.40), _hit("user_editor", 0.37)])
    async with asyncio.timeout(1):
        await ranking._run_external_rerank(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["user_name", "user_editor"]
    assert degradations.current() == ["rerank:openai: input_order_kept (TimeoutError)"]
    assert _failing() == {}


@pytest.mark.asyncio
async def test_a_switched_off_org_still_fails_the_search(
    stalled, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.llm import customer

    async def _refused() -> Any:
        raise customer.ModelCallsDisabled("model calls are switched off for org 'o'")

    monkeypatch.setattr(customer, "require", _refused)
    ctx = _ctx([_hit("user_name", 0.40), _hit("user_editor", 0.37)])
    ctx.endpoint = "ops"
    with pytest.raises(customer.ModelCallsDisabled):
        await ranking._run_external_rerank(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["ops", "builtin:cohere", "builtin:openai"])
async def test_a_slow_identity_check_is_not_cut_as_the_rerankers_failure(
    stalled, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    """The timeout bounds the provider call only: a slow identity check is waited for and
    the reranker's answer is used, with no degradation and no failing health entry."""
    import httpx

    from server.llm import customer
    from server.memory.app import rerank as rerank_mod
    from server.observability import degradations

    reads: list[str] = []

    async def _slow_require() -> Any:
        # A cold read stalls; the copies it fills answer the next check at once.
        if not reads:
            reads.append("cold")
            await asyncio.sleep(0.15)
        return None

    async def _answers(url: str, body: Any, headers: Any) -> httpx.Response:
        ranked = [{"memory_key": "user_editor", "namespace": "n", "rank_score": 0.9}]
        payload = {"ranked": ranked, "results": [{"index": 1}, {"index": 0}]}
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    async def _complete(**_k: Any) -> Any:
        await customer.require()  # as the LLM client's own check does
        return SimpleNamespace(text='{"ranked": [1, 0]}')

    monkeypatch.setattr(customer, "require", _slow_require)
    monkeypatch.setattr(customer, "headers", lambda who: {})
    monkeypatch.setattr(rerank_mod, "_post", _answers)
    monkeypatch.setattr(
        "server.llm.client.get_llm_client", lambda: SimpleNamespace(complete=_complete)
    )
    ctx = _ctx([_hit("user_name", 0.40), _hit("user_editor", 0.37)])
    ctx.endpoint = endpoint
    await ranking._run_external_rerank(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["user_editor", "user_name"]
    assert degradations.current() == []
    assert not any(_failing().values())
