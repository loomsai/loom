"""The computed-answer legs of memory.search name a failed read in `degraded`: the hits
answer without the date difference, and calibration without the support count."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app.search import computed
from server.observability import degradations


class _Embedder:
    model_name = "fake"

    async def embed(self, text: str) -> list[float]:
        raise RuntimeError("embedder down")


@pytest.mark.asyncio
async def test_a_date_difference_whose_operands_did_not_embed_is_named() -> None:
    ctx: Any = SimpleNamespace(
        temporal_diff_cache={},
        temporal_diff_spec={"operands": ["the move", "the wedding"], "to_observation": False},
        input=SimpleNamespace(org="o", namespace="n", agent="a", user_id="-", run_id=""),
        embedder=_Embedder(),
        actual_work={"embedding_calls": 0},
        obs_date=None,
    )
    degradations.begin()
    assert await computed._maybe_temporal_diff(ctx) is None
    assert degradations.current() == ["memory.search: temporal_diff_dropped (RuntimeError)"]


@pytest.mark.asyncio
async def test_a_support_count_that_failed_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(ctx: Any) -> None:
        return None

    async def _down(input: Any, hits: Any) -> int:
        raise TimeoutError("support read timed out")

    monkeypatch.setattr(computed, "_apply_min_similarity_floor", lambda hits, *a, **k: hits)
    monkeypatch.setattr(computed, "_noise_floor", lambda *a: 0.0)
    monkeypatch.setattr(computed, "_floor_mode", lambda *a: "")
    monkeypatch.setattr(computed, "_maybe_temporal_diff", _none)
    monkeypatch.setattr(computed, "_maybe_derived_aggregate", _none)
    monkeypatch.setattr(computed, "_evidence_support_count", _down)
    ctx: Any = SimpleNamespace(
        input=SimpleNamespace(top_k=5, namespace="n"), clock=SimpleNamespace(mark=lambda *_: None)
    )
    degradations.begin()
    hits, aggregate, support = await computed._floor_and_computed_evidence(
        ctx, SimpleNamespace(ns_calibration={}), []
    )
    assert (hits, aggregate, support) == ([], None, 0)
    assert degradations.current() == ["memory.search: evidence_support_unread (TimeoutError)"]
