"""agent_events.model / llm_calls / cost_by_model: the accumulator names the
LLM model that carried an op and each model's share of its spend, and both emit
sites put them on the event row."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from server.observability.cost_accumulator import (
    MAX_MODEL_ENTRIES,
    OTHER_MODEL,
    ModelCost,
    _Accumulator,
)
from server.observability.events import AgentEvent


def test_no_llm_call_means_empty_model() -> None:
    acc = _Accumulator()
    acc.add_embed("text-embedding-3-small", 500)
    assert acc.dominant_model() == ""
    assert acc.llm_calls == 0


def test_dominant_model_is_the_costliest_not_the_most_called() -> None:
    acc = _Accumulator()
    acc.add_llm("gpt-4o-mini", 1000, 100)  # cheap
    acc.add_llm("gpt-4o-mini", 1000, 100)
    acc.add_llm("claude-opus-4-8", 1000, 100)  # one call, far costlier
    assert acc.llm_calls == 3
    assert acc.dominant_model() == "claude-opus-4-8"
    assert acc.by_model["gpt-4o-mini"][0] == 2
    assert acc.by_model["claude-opus-4-8"][:3] == [1, 1000, 100]


def test_unpriced_models_fall_back_to_calls_then_first_seen() -> None:
    acc = _Accumulator()
    acc.add_llm("fake-a", 10, 1)
    acc.add_llm("fake-b", 10, 1)
    assert acc.dominant_model() == "fake-a"
    acc.add_llm("fake-b", 10, 1)
    assert acc.dominant_model() == "fake-b"


def test_zero_token_calls_are_not_counted() -> None:
    acc = _Accumulator()
    acc.add_llm("gpt-4o-mini", 0, 0)
    assert acc.llm_calls == 0 and acc.dominant_model() == ""


def test_drain_snapshots_and_zeroes() -> None:
    acc = _Accumulator()
    acc.add_llm("gpt-4o-mini", 1000, 100)
    acc.add_embed("text-embedding-3-small", 400)
    snap = acc.drain()
    assert snap.llm_calls == 1 and snap.dominant_model() == "gpt-4o-mini"
    assert snap.embed_tokens == 400 and snap.cost_usd > 0
    assert acc.llm_calls == 0 and acc.by_model == {} and acc.cost_usd == 0.0
    assert acc.embed_tokens == 0 and acc.dominant_model() == ""
    # The snapshot is independent of later activity.
    acc.add_llm("gpt-4o", 10, 10)
    assert snap.dominant_model() == "gpt-4o-mini"


def test_event_row_carries_model_and_calls() -> None:
    e = AgentEvent(
        ts=datetime.now(UTC),
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        operation="memory.ask",
        request_id="r",
        latency_ms=1,
        success=True,
        model="gpt-4o-mini",
        llm_calls=2,
    )
    row = e.to_row()
    assert row["model"] == "gpt-4o-mini" and row["llm_calls"] == 2
    # Defaults match the migration's '' / 0 = unknown.
    d = AgentEvent(
        ts=datetime.now(UTC),
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        operation="memory.get",
        request_id="r",
        latency_ms=1,
        success=True,
    ).to_row()
    assert d["model"] == "" and d["llm_calls"] == 0


def _ask_with_escalation() -> _Accumulator:
    # A memory.ask that embeds the query, answers on a cheap model and escalates.
    acc = _Accumulator()
    acc.add_embed("text-embedding-3-large", 20000)
    acc.add_llm("gpt-4.1-mini", 4000, 300)
    acc.add_llm("gpt-4.1", 9000, 800)
    return acc


def test_each_model_keeps_its_own_cost() -> None:
    acc = _ask_with_escalation()
    entries = acc.breakdown()
    assert [(e.model, e.kind, e.calls) for e in entries] == [
        ("gpt-4.1", "llm", 1),
        ("text-embedding-3-large", "embedding", 1),
        ("gpt-4.1-mini", "llm", 1),
    ]
    assert [round(e.cost_usd, 6) for e in entries] == [0.0244, 0.0026, 0.00208]
    assert round(sum(e.cost_usd for e in entries), 9) == round(acc.cost_usd, 9)
    assert entries[1].input == 20000 and entries[1].output == 0
    # The row's `model` still names the costliest LLM model.
    assert acc.dominant_model() == "gpt-4.1"


def test_an_embedder_costlier_than_every_llm_comes_first_but_is_not_dominant() -> None:
    acc = _Accumulator()
    acc.add_llm("gpt-4o-mini", 100, 10)
    acc.add_embed("text-embedding-3-large", 1_000_000)
    assert acc.breakdown()[0].kind == "embedding"
    assert acc.dominant_model() == "gpt-4o-mini"


def test_a_cached_prompt_token_is_counted_once() -> None:
    acc = _Accumulator()
    acc.add_llm("claude-opus-4-8", 1000, 100, cache_read=4000, cache_write_5m=500)
    (entry,) = acc.breakdown()
    assert (entry.input, entry.cache_read, entry.cache_write, entry.output) == (
        1000,
        4000,
        500,
        100,
    )
    assert entry.input + entry.cache_read + entry.cache_write == acc.llm_input_tokens


def test_models_past_the_limit_fold_into_one_entry() -> None:
    acc = _Accumulator()
    for i in range(10):
        # Each model costs more than the one before it.
        acc.add_charge(f"model-{i}", 0.001 * (i + 1))
        acc.add_llm(f"model-{i}", 1000 * (i + 1), 0)  # no price: tokens at $0
    entries = acc.breakdown()
    assert len(entries) == MAX_MODEL_ENTRIES
    assert [e.model for e in entries[:-1]] == [f"model-{i}" for i in range(9, 2, -1)]
    other = entries[-1]
    assert (other.model, other.kind, other.calls) == (OTHER_MODEL, "llm", 6)
    assert other.input == 1000 + 2000 + 3000
    assert round(other.cost_usd, 9) == 0.006
    assert round(sum(e.cost_usd for e in entries), 9) == round(acc.cost_usd, 9)


def test_drain_carries_the_embedders_and_the_unpriced_count() -> None:
    acc = _ask_with_escalation()
    acc.unpriced_calls = 2
    snap = acc.drain()
    assert snap.unpriced_calls == 2
    assert [e.model for e in snap.breakdown()] == [
        "gpt-4.1",
        "text-embedding-3-large",
        "gpt-4.1-mini",
    ]
    assert acc.unpriced_calls == 0 and acc.embed_by_model == {} and acc.breakdown() == []


def _add_unpriced_mix(acc: _Accumulator) -> _Accumulator:
    """Three calls the price table cannot price and one it can."""
    acc.add_llm("unpriced-model-x", 10, 10)
    acc.add_embed("unpriced-embed-x", 10)
    # A charge's dollars are its caller's reserve, not a price: the call is still unpriced.
    acc.add_charge("unpriced-model-x", 0.01)
    acc.add_llm("gpt-4.1-mini", 1000, 100)
    return acc


_UNPRICED_BY_MODEL = {"unpriced-model-x": 2, "unpriced-embed-x": 1, "gpt-4.1-mini": 0}


def test_each_call_of_a_model_without_a_price_is_counted() -> None:
    acc = _add_unpriced_mix(_Accumulator())
    assert acc.unpriced_calls == 3
    assert {e.model: e.unpriced for e in acc.breakdown()} == _UNPRICED_BY_MODEL
    snap = acc.drain()
    assert snap.unpriced_calls == 3 and acc.unpriced_calls == 0


def test_a_model_priced_for_the_other_protocol_is_unpriced() -> None:
    """An embedding model named on an LLM call, or the reverse, has no price for that call."""
    acc = _Accumulator()
    acc.add_llm("text-embedding-3-large", 100, 10)
    acc.add_charge("text-embedding-3-large", 0.01)
    acc.add_embed("gpt-4.1-mini", 100)
    assert acc.unpriced_calls == 3


def test_a_zero_priced_model_is_priced() -> None:
    acc = _Accumulator()
    acc.add_llm("fake-echo-1", 100, 10)
    acc.add_embed("fake-ngram-1024", 100)
    acc.add_llm("local", 100, 10)
    assert acc.unpriced_calls == 0
    assert all(e.unpriced == 0 for e in acc.breakdown())


def test_the_ledger_row_carries_the_unpriced_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from server.observability.cost_accumulator import isolated_op
    from server.workers.cost_event import emit_worker_cost_event_for

    rows: list[AgentEvent] = []
    monkeypatch.setattr(
        "server.observability.events.get_emitter", lambda: SimpleNamespace(emit=rows.append)
    )
    with isolated_op() as acc:
        _add_unpriced_mix(acc)
        emit_worker_cost_event_for(org="o", namespace="n", operation="worker.w", started=0.0)
    with isolated_op() as acc:
        acc.add_llm("fake-echo-1", 100, 10)
        emit_worker_cost_event_for(org="o", namespace="n", operation="worker.w", started=0.0)
    unpriced, fake = (event.to_row() for event in rows)
    assert unpriced["unpriced_calls"] == 3
    assert {entry[0]: entry[8] for entry in unpriced["cost_by_model"]} == _UNPRICED_BY_MODEL
    assert fake["unpriced_calls"] == 0


def _event(**fields: Any) -> AgentEvent:
    return AgentEvent(
        ts=datetime.now(UTC),
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        operation="memory.ask",
        request_id="r",
        latency_ms=1,
        success=True,
        **fields,
    )


def _driver_micros(value: Any) -> int:
    # How the driver stores a value in a Decimal(18, 6) column.
    return int(Decimal(str(value)) * 10**6)


def test_row_entries_sum_to_the_stored_total() -> None:
    acc = _ask_with_escalation()
    row = _event(upstream_cost_usd=acc.cost_usd, cost_by_model=acc.breakdown()).to_row()
    entries = row["cost_by_model"]
    assert all(len(entry) == 9 for entry in entries)
    assert entries[0][:7] == ("gpt-4.1", "llm", 1, 9000, 0, 0, 800)
    assert sum(_driver_micros(entry[7]) for entry in entries) == _driver_micros(
        row["upstream_cost_usd"]
    )


def _entry(model: str, cost_usd: float) -> ModelCost:
    return ModelCost(model, "llm", 1, 10, 0, 0, 1, cost_usd, 0)


@pytest.mark.parametrize(
    ("costs", "total"),
    [
        # Each entry is under a micro-dollar, the total is not.
        ([0.0000004, 0.0000004, 0.0000004], 0.0000012),
        # Rounding every entry up would pass the total.
        ([0.0000006, 0.0000006, 0.0000006], 0.0000018),
        # The float sum the accumulator keeps falls just under the entries' sum.
        ([0.1, 0.2], 0.30000000000000004),
        ([0.2, 0.1], 0.3),
        ([0.0244, 0.0026, 0.00208], 0.02908),
    ],
)
def test_row_entries_sum_to_the_stored_total_at_any_rounding(
    costs: list[float], total: float
) -> None:
    entries = [_entry(f"m{i}", cost) for i, cost in enumerate(costs)]
    row = _event(upstream_cost_usd=total, cost_by_model=entries).to_row()
    stored = [_driver_micros(entry[7]) for entry in row["cost_by_model"]]
    assert sum(stored) == _driver_micros(row["upstream_cost_usd"])
    assert all(micro >= 0 for micro in stored)


def test_counts_past_a_column_width_are_capped() -> None:
    wide = ModelCost("m", "llm", 70_000, 5_000_000_000, 0, 0, 0, 0.0, 70_000)
    row = _event(cost_by_model=[wide], unpriced_calls=70_000).to_row()
    (entry,) = row["cost_by_model"]
    assert entry[2] == 0xFFFF and entry[3] == 0xFFFFFFFF and entry[8] == 0xFFFF
    assert row["unpriced_calls"] == 0xFFFF


def test_a_row_without_model_calls_reads_the_column_defaults() -> None:
    row = _event().to_row()
    assert row["cost_by_model"] == [] and row["unpriced_calls"] == 0
    assert row["prompt_id"] == row["tool_call_id"] == row["bot"] == row["audience"] == ""
