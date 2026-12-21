"""bench/judge_calibration.py — probes of known truth, and no calibration file
when nothing was judged."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from bench import judge_calibration as jc

_DATA = [
    {
        "sample_id": "c1",
        "qa": [
            {"question": "Where did she go?", "answer": "Paris", "category": 1},
            {"question": "What did he buy?", "answer": "a red bike", "category": 1},
            {"question": "adversarial", "category": 5},
        ],
    }
]


def test_probes_pair_each_gold_with_a_wrong_answer_from_its_category() -> None:
    probes = jc.build_probes(_DATA, 2, seed=7)
    assert probes == jc.build_probes(_DATA, 2, seed=7)
    assert {p["truth"] for p in probes} == {"CORRECT", "WRONG"}
    for p in probes:
        own = p["gold"] in p["generated"]
        assert own is (p["truth"] == "CORRECT")


def test_a_run_that_judged_nothing_writes_no_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "locomo.json"
    data.write_text(json.dumps(_DATA))
    monkeypatch.setenv("OPENAI_API_KEY", "k")

    async def down(*a: object, **k: object) -> tuple[str, str]:
        raise httpx.ConnectError("judge unreachable")

    monkeypatch.setattr(jc, "judge_label", down)
    out = tmp_path / "cal.json"
    args = argparse.Namespace(
        dataset=str(data),
        n=2,
        seed=7,
        judge_model="j",
        concurrency=2,
        out=str(out),
        probes_out="",
    )
    assert asyncio.run(jc.run(args)) == 1
    assert not out.exists()


def _lme(qid: str, qtype: str, answer: str) -> dict[str, object]:
    return {"question_id": qid, "question_type": qtype, "question": f"q {qid}?", "answer": answer}


_LME = [
    _lme("a1", "multi-session", "Paris"),
    _lme("a2", "multi-session", "a red bike"),
    _lme("a3", "multi-session", "three cats"),
    _lme("a4_abs", "multi-session", "You did not mention a dog."),
    _lme("b1", "knowledge-update", "Lisbon"),
    _lme("b2", "knowledge-update", "Berlin"),
    _lme("p1", "single-session-preference", "The user would prefer quiet places."),
]


def test_longmemeval_probes_wrong_from_same_type() -> None:
    probes = jc.build_lme_probes(_LME, 10, seed=7)
    assert probes == jc.build_lme_probes(_LME, 10, seed=7)
    by_id = {str(d["question_id"]): d for d in _LME}
    for p in probes:
        if p["truth"] == "WRONG":
            other = by_id[p["swapped_from"]]
            assert (
                other["question_type"] == p["category"] and other["question_id"] != p["question_id"]
            )
            assert p["generated"] == jc.POSITIVE_SHAPE.format(gold=other["answer"])


def test_longmemeval_abstention_probe_uses_template() -> None:
    probes = [p for p in jc.build_lme_probes(_LME, 10, seed=7) if p["question_id"] == "a4_abs"]
    right = next(p for p in probes if p["truth"] == "CORRECT")
    assert right["generated"] == jc.ABSTENTION_ANSWER and right["abstention"] is True


def test_longmemeval_abs_wrong_probe_is_not_an_abstention() -> None:
    wrong = [p for p in jc.build_lme_probes(_LME, 10, seed=7) if p["truth"] == "WRONG"]
    assert wrong and all(not p["swapped_from"].endswith("_abs") for p in wrong)


def test_longmemeval_probes_skip_preference() -> None:
    probes = jc.build_lme_probes(_LME, 10, seed=7)
    assert "single-session-preference" not in {p["category"] for p in probes}


def test_longmemeval_probes_stratified_by_type() -> None:
    data = [_lme(f"m{i}", "multi-session", f"answer m{i}") for i in range(30)]
    data += [_lme(f"k{i}", "knowledge-update", f"answer k{i}") for i in range(10)]
    probes = [p for p in jc.build_lme_probes(data, 8, seed=7) if p["truth"] == "CORRECT"]
    assert sorted(p["category"] for p in probes) == ["knowledge-update"] * 2 + ["multi-session"] * 6


def test_longmemeval_output_parses_as_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bench import _gate

    data = tmp_path / "lme.json"
    data.write_text(json.dumps(_LME))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    async def judge(client, question, gold, answer, model, key, qtype, abstention, sink):  # type: ignore[no-untyped-def]
        sink["tin"] = sink.get("tin", 0) + 10
        sink["calls"] = sink.get("calls", 0) + 1
        right = answer == jc.ABSTENTION_ANSWER or gold in answer
        return ("CORRECT" if right else "WRONG"), "yes" if right else "no"

    from bench import longmemeval

    monkeypatch.setattr(longmemeval, "_llm_judge", judge)
    out = tmp_path / "cal.json"
    args = argparse.Namespace(
        harness="longmemeval",
        dataset=str(data),
        n=10,
        seed=7,
        judge_model="claude-sonnet-5-5",
        concurrency=2,
        out=str(out),
        probes_out="",
    )
    assert asyncio.run(jc.run(args)) == 0
    summary = json.loads(out.read_text())
    assert summary["harness"] == "longmemeval" and summary["tpr"] == 1.0 and summary["fpr"] == 0.0
    cal = _gate.parse_calibration(str(out))
    assert cal.youden == 1.0 and cal.n_pos == summary["n_pos"]
