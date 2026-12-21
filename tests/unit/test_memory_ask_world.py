"""The memory.ask world answers from its two excerpts and its raw turn with the fixed
sentence, and its model records every call, the selector's apart from the syntheses."""

from __future__ import annotations

import pytest

from tests.unit.memory_ask_world import ask_memory, make_env


async def test_the_ask_answers_with_the_fixed_sentence_and_records_each_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = make_env(monkeypatch)
    out = await ask_memory(depth="raw")
    assert out.source == "synthesized"
    assert out.answer.startswith("She met Samantha on 21 May 2023")
    synth = env.llm.synth_calls()
    assert len(synth) == out.synth_calls == 2
    assert len(env.llm.calls) == 3  # the selector picks the row to open in full
    assert "met Samantha at the beach" in synth[0][1]
    assert "I met Samantha at the beach outing" in synth[1][1]
