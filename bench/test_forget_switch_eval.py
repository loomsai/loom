"""Storage-free tests for bench/forget_switch_eval.py: its scorer on the generated
corpus, and the token counts a case records."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from bench import forget_switch_eval, pi_llm
from bench.forget_switch_eval import CASES, EXISTING, corpus_cases, score


def test_a_corpus_case_scores_the_new_value_and_an_over_retirement() -> None:
    cases = corpus_cases(3)
    assert [c.kind for c in cases] == ["corpus_switch"] * 3
    case = cases[2]
    (stored,) = case.existing
    old, new = pi_llm._val(2, 0), pi_llm._val(2, 1)
    assert old in stored["value"] and new in case.turns[0][1] and old not in case.turns[0][1]
    assert case.may_retire == {stored["memory_key"]} and not case.must_retire

    written = [{"memory_key": "blenthar2_module", "value": f"Blenthar2's module is now {new}."}]
    assert score(case, set(), written) == (True, [])
    # Retiring the stored row is allowed; keeping the old value only is a missing write.
    assert score(case, {stored["memory_key"]}, written) == (True, [])
    ok, why = score(case, set(), [{"memory_key": "k", "value": f"Blenthar2's module is {old}."}])
    assert not ok and why == [f"missing write {new.split('-')}"]

    # The case's own rows decide what an over-retirement is: a key of the
    # hand-written cases' store is not one of them, a second stored row is.
    assert EXISTING[0]["memory_key"] == "user_editor"
    assert score(case, {"user_editor"}, written) == (True, [])
    two_rows = replace(
        case, existing=[stored, {"memory_key": "blenthar2_owner", "value": "Team Ysolde owns it."}]
    )
    assert score(two_rows, {"blenthar2_owner"}, written) == (
        False,
        ["over-retired ['blenthar2_owner']"],
    )


def test_the_hand_written_cases_keep_the_shared_store() -> None:
    assert all(c.existing is EXISTING for c in CASES)
    editor = next(c for c in CASES if c.name == "nl_editor")
    ok, why = score(editor, {"user_city"}, [{"memory_key": "k", "value": "User uses Zed."}])
    assert not ok and why == ["over-retired ['user_city']"]


async def test_output_tokens_are_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import pipeline

    # An extraction that reports its usage and extracts nothing, and no write.
    async def extract(state: Any, _config: dict[str, Any]) -> Any:
        state.tokens_in, state.tokens_out = 812, 57
        return state

    async def write(state: Any, _config: dict[str, Any]) -> Any:
        return state

    monkeypatch.setattr(pipeline, "_step_llm_extract", extract)
    monkeypatch.setattr(pipeline, "_step_bulk_write", write)
    # The storage fakes replace pipeline functions for the life of the process:
    # neither step of this test reaches storage, so they are not installed.
    monkeypatch.setattr(forget_switch_eval, "_PATCHED", True)
    result = await forget_switch_eval.run_case(corpus_cases(1)[0], "compact")
    # A provider prices completion tokens apart: a run's spend needs both counts.
    assert (result["tokens_in"], result["tokens_out"]) == (812, 57)
    other = {**result, "tokens_in": 600, "tokens_out": 20}
    assert forget_switch_eval._token_means([result, other]) == {
        "tokens_in_mean": 706,
        "tokens_out_mean": 38,
    }
