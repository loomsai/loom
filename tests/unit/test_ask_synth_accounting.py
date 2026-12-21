"""memory.ask's synthesis accounting: the answering model's calls, tokens,
provider prompt-cache shares and dollars, on the wire and the ledger."""

from __future__ import annotations

import pytest


def test_accumulator_and_wire_carry_the_cache_counters() -> None:
    from server.memory.app.ask.handler import _synth_accounting
    from server.observability import cost_accumulator as ca

    acc = ca.begin_op()
    ca.report_llm("claude-opus-4-8", 400, 300, cache_read=0, cache_write_5m=6000)
    ca.report_llm("claude-opus-4-8", 500, 200, cache_read=6000, cache_write_5m=0)
    ca.report_llm("gpt-4o-mini", 100, 10)
    assert acc.llm_cache_read_tokens == 6000 and acc.llm_cache_write_tokens == 6000
    assert acc.by_model["claude-opus-4-8"][:3] == [2, 12900, 500]
    assert acc.by_model["claude-opus-4-8"][4:6] == [6000, 6000]
    out = _synth_accounting("claude-opus-4-8")
    assert out["synth_input_tokens"] == 12900
    assert out["synth_cached_input_tokens"] == 6000
    assert out["synth_cache_write_tokens"] == 6000
    assert out["synth_cost_usd"] == pytest.approx(
        ca.turn_cost_usd(
            "claude-opus-4-8", input_tokens=400, output_tokens=300, cache_creation_5m_tokens=6000
        )
        + ca.turn_cost_usd(
            "claude-opus-4-8", input_tokens=500, output_tokens=200, cache_read_tokens=6000
        ),
        rel=1e-6,
    )
    assert _synth_accounting("nobody")["synth_input_tokens"] == 0
    snap = acc.drain()
    assert snap.llm_cache_read_tokens == 6000 and acc.llm_cache_read_tokens == 0


def test_output_fields_reach_the_ledger_row() -> None:
    from server.memory.api.models_ask import MemoryAskOutput
    from server.observability.event_args import project_result

    out = MemoryAskOutput(
        answer="a",
        source="synthesized",
        synth_calls=2,
        synth_input_tokens=12900,
        synth_cached_input_tokens=6000,
        synth_cache_write_tokens=6000,
        synth_cost_usd=0.0123,
    )
    row = project_result(out)
    assert row["out_synth_calls"] == "2"
    assert row["out_synth_cached_input_tokens"] == "6000"
    assert row["out_synth_cost_usd"] == "0.0123"
