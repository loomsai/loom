"""Run-health receipts survive harness conversion and suppress invalid comparisons."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from bench import locomo_qa, longmemeval, membench, relied_on_sweep, route_replay


def _membench_compare(tmp_path, rows_a, rows_b, *, gate=False) -> dict:
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps({"rows": rows_a}))
    b.write_text(json.dumps({"rows": rows_b}))
    out = tmp_path / "gate.json"
    membench.compare_command(argparse.Namespace(compare=[str(a), str(b)], out=str(out), gate=gate))
    return json.loads(out.read_text())


def test_membench_retains_unusable_items(tmp_path, capsys):
    rows = [{"qid": "q", "correct": False, "evidence_sessions": 1, "error": "ingest failed"}]
    result = _membench_compare(
        tmp_path, rows, [{"qid": "q", "correct": True, "evidence_sessions": 1}]
    )
    assert result["verdict"] == "withheld" and result["excluded"] == 1
    assert result["health_a"]["broken"] == 1
    assert result["health_a"]["reasons"] == {"execution_error": 1}
    assert "delta" not in capsys.readouterr().out


def test_membench_item_with_no_annotated_evidence_is_a_usable_item(tmp_path):
    # `evidence_sessions` counts the evidence steps the dataset annotates for
    # the item: 0 is the same in both arms and says nothing of the run.
    rows = [
        {"qid": f"q{i}", "correct": i != 2, "evidence_sessions": 0 if i < 2 else 1}
        for i in range(20)
    ]
    result = _membench_compare(tmp_path, rows, rows)
    assert (result["verdict"], result["n"], result["excluded"]) == ("unresolved", 20, 0)
    assert result["health_a"]["reasons"] == result["health_b"]["reasons"] == {}


def test_locomo_ingest_error_suppresses_outer_delta(monkeypatch, capsys):
    a = [{"sample_id": "s", "question_index": "0", "label": "WRONG", "ingest_errors": "1"}]
    b = [{**a[0], "label": "CORRECT", "ingest_errors": "0"}]
    monkeypatch.setattr(locomo_qa, "_load_rows", lambda path: a if path == "a" else b)
    locomo_qa.compare_command("a", "b", argparse.Namespace(gate=False))
    output = capsys.readouterr().out
    assert "WITHHELD" in output and '"excluded": 1' in output
    assert "delta" not in output and "accuracy_a" not in output


def _locomo_rows(labels: list[str], ingest_errors: tuple[int, ...] = ()) -> list[dict[str, str]]:
    return [
        {
            "sample_id": "s",
            "question_index": str(i),
            "question": f"q{i}",
            "label": label,
            "category_name": "multi_hop",
            "ingest_errors": "1" if i in ingest_errors else "0",
        }
        for i, label in enumerate(labels)
    ]


def _locomo_compare(monkeypatch, capsys, a, b, *, gate=False) -> tuple[dict, str]:
    monkeypatch.setattr(locomo_qa, "_load_rows", lambda path: a if path == "a" else b)
    locomo_qa.compare_command("a", "b", argparse.Namespace(gate=gate))
    output = capsys.readouterr().out
    return json.loads(output[output.index("\n{\n") :]), output


def test_locomo_compare_within_the_failure_limit_keeps_its_report(monkeypatch, capsys):
    a = _locomo_rows(["CORRECT"] * 20)
    # Question 0 was answered from a conversation whose ingest failed, and is wrong.
    b = _locomo_rows(["WRONG"] * 5 + ["CORRECT"] * 15, ingest_errors=(0,))
    report, output = _locomo_compare(monkeypatch, capsys, a, b)
    gate = report["gate"]
    # One failed ingest in twenty is at the limit: published, and counted.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("fail", 19, 1)
    assert "excluded=1" in output
    # The report reads the rows the gate paired.
    assert report["paired_questions"] == gate["n"]
    assert (report["accuracy_a"], report["accuracy_b"]) == (gate["accuracy_a"], gate["accuracy_b"])
    assert report["delta_pp"] == gate["delta_pp"] and report["down"] == gate["losses"] == 4
    assert report["a_right_b_wrong"] == [["s", str(i)] for i in range(1, 5)]
    assert report["by_category"]["multi_hop"]["n"] == 19

    # A failed judge call is an errored label: it leaves the report as it leaves the gate.
    b = _locomo_rows(["ERROR"] + ["CORRECT"] * 19)
    report, _ = _locomo_compare(monkeypatch, capsys, a, b)
    gate = report["gate"]
    assert (gate["n"], gate["excluded"]) == (19, 1)
    assert gate["health_b"]["reasons"] == {"all_repeats_errored": 1}
    assert (report["paired_questions"], report["delta_pp"], report["down"]) == (19, 0.0, 0)


def test_locomo_compare_of_files_that_hold_different_questions_is_withheld(monkeypatch, capsys):
    a = _locomo_rows(["CORRECT"] * 20)
    # The CSVs carry no plan: a question one file lacks is an item with no result.
    report, printed = _locomo_compare(monkeypatch, capsys, a, a[:10])
    assert set(report) == {"paired_by", "gate"} and report["paired_by"] == "sample_id"
    gate = report["gate"]
    assert gate["verdict"] == "withheld" and gate["reason"] == "an arm has unfinished items"
    assert (gate["health_a"]["unfinished"], gate["health_b"]["unfinished"]) == (0, 10)
    assert "VERDICT WITHHELD" in printed
    # Files paired by question text are read the same way.
    fresh = [{**r, "sample_id": "t"} for r in a[:10]]
    report, _ = _locomo_compare(monkeypatch, capsys, a, fresh)
    assert set(report) == {"paired_by", "gate"} and report["paired_by"] == "question_text"
    assert report["gate"]["health_b"]["unfinished"] == 10


def _locomo_result(question_index: int) -> locomo_qa.QuestionResult:
    return locomo_qa.QuestionResult(
        sample_id="",
        namespace="",
        question_index=question_index,
        category=1,
        category_name="multi_hop",
        question=f"q{question_index}",
        gold="g",
        generated="a",
        label="CORRECT",
        judge_reply="",
        abstained=False,
        hits=3,
        search_ms=10,
        embedding_model="e",
        search_mode="rrf",
        reader="external",
        reader_model="r",
        judge_model="j",
        top_keys="",
    )


def test_locomo_build_errors_reach_every_question_row_of_the_conversation(tmp_path, capsys):
    def run(errors: list[str]) -> list[locomo_qa.QuestionResult]:
        """The rows of a run over two conversations, the first built with `errors`."""
        builds = [
            locomo_qa.ConversationBuild(sample_id="c1", namespace="ns-1", errors=errors),
            locomo_qa.ConversationBuild(sample_id="c2", namespace="ns-2"),
        ]
        first = [_locomo_result(i) for i in range(3)]
        second = [_locomo_result(i) for i in range(2)]
        locomo_qa.stamp_conversation(first, "c1", "ns-1", builds)
        locomo_qa.stamp_conversation(second, "c2", "ns-2", builds)
        return first + second

    rows = run(["session_3: 503", "session_7: 503"])
    assert [(r.sample_id, r.ingest_errors) for r in rows] == [("c1", 2)] * 3 + [("c2", 0)] * 2
    # A reused namespace was built by an earlier run: this run holds no build of it.
    reused = [_locomo_result(0)]
    locomo_qa.stamp_conversation(reused, "c3", "ns-3", [])
    assert (reused[0].sample_id, reused[0].ingest_errors) == ("c3", 0)

    # The column the harness writes is the receipt --compare reads.
    paths = []
    for name, results in (("a", run([])), ("b", rows)):
        paths.append(tmp_path / f"{name}.csv")
        with paths[-1].open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(asdict(results[0])))
            writer.writeheader()
            writer.writerows(asdict(r) for r in results)
    locomo_qa.compare_command(str(paths[0]), str(paths[1]), argparse.Namespace())
    printed = capsys.readouterr().out
    gate = json.loads(printed[printed.index("\n{\n") :])["gate"]
    assert gate["verdict"] == "withheld"
    assert gate["health_a"]["reasons"] == {} and gate["health_b"]["reasons"] == {"failed_ingest": 3}


def test_longmemeval_item_that_raises_is_one_error_row_per_arm_and_per_k():
    item = {"question_id": "q19", "question_type": "multi", "question": "?", "answer": "x"}
    rows = longmemeval.error_rows(item, "503", judged=True, arms=["a", "b"], sweep_ks=[5, 10])
    assert [(r.arm, r.sweep_k) for r in rows] == [("a", 5), ("a", 10), ("b", 5), ("b", 10)]
    assert {(r.question_id, r.question_type, r.gold_answer) for r in rows} == {
        ("q19", "multi", "x")
    }
    assert {(r.recalled, r.judge_label, r.judge_rationale) for r in rows} == {
        (False, "WRONG", "item error: 503")
    }
    # A run with no ask arm and no sweep has one row per item; unjudged, no label.
    (row,) = longmemeval.error_rows(item, "503", judged=False, arms=[], sweep_ks=[])
    assert (row.arm, row.sweep_k, row.judge_label) == ("", 0, None)
    # The rows are the receipt of the item in every arm of the comparison.
    healthy = _lme_arm("a", ["CORRECT"] * 19) + _lme_arm("b", ["CORRECT"] * 19)
    failed = longmemeval.error_rows(item, "503", judged=True, arms=["a", "b"], sweep_ks=[])
    gate = longmemeval.arm_summary(healthy + failed)[1]["gate"]
    assert (gate["n"], gate["excluded"]) == (19, 1)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {"item_error": 1}


def test_longmemeval_wrong_failure_is_not_a_regression():
    def row(arm, label, rationale=""):
        return longmemeval.ItemResult(
            question_id="q",
            question_type="multi",
            question="?",
            gold_answer="x",
            top_k_excerpts=[],
            recalled=False,
            arm=arm,
            judge_label=label,
            judge_rationale=rationale,
        )

    report = longmemeval.arm_summary([row("a", "CORRECT"), row("b", "WRONG", "item error: ingest")])
    assert report[1]["gate"]["verdict"] == "withheld"
    assert report[1]["delta"] == "withheld"
    assert report[1]["gate"]["health_b"]["reasons"] == {"item_error": 1}
    # The table shows no accuracy of either arm of the withheld pair.
    assert [r["judge"] for r in report] == ["withheld", "withheld"]
    assert "%" not in "\n".join(longmemeval.arm_table(report))


def _lme_row(arm, qid, label, rationale="", repeat_labels=""):
    return longmemeval.ItemResult(
        question_id=qid,
        question_type="multi",
        question="?",
        gold_answer="x",
        top_k_excerpts=[],
        recalled=False,
        arm=arm,
        judge_label=label,
        judge_rationale=rationale,
        repeat_labels=repeat_labels,
    )


def _lme_arm(arm, labels, failed=(), rationale="item error: ingest"):
    return [
        _lme_row(arm, f"q{i}", label, rationale if i in failed else "")
        for i, label in enumerate(labels)
    ]


def test_longmemeval_withheld_pair_leaves_a_healthy_pair_as_it_is():
    a = _lme_arm("a", ["CORRECT"] * 20)
    b = _lme_arm("b", ["WRONG"] * 2 + ["CORRECT"] * 18, failed=(0, 1))
    c = _lme_arm("c", ["WRONG"] * 4 + ["CORRECT"] * 16)
    healthy = longmemeval.arm_summary(a + c)
    assert [r["judge"] for r in healthy] == ["20/20 (100.0%)", "16/20 (80.0%)"]
    assert healthy[1]["delta"].startswith("-20.0pp [lb ") and "W0/T16/L4" in healthy[1]["delta"]
    report = longmemeval.arm_summary(a + b + c)
    assert report[1]["gate"]["verdict"] == "withheld"
    assert (report[1]["judge"], report[1]["delta"]) == ("withheld", "withheld")
    # The healthy pair and the baseline read as they do without the withheld arm.
    assert report[0] == healthy[0] and report[2] == healthy[1]


def test_longmemeval_published_pair_reads_the_items_the_gate_paired():
    a = _lme_arm("a", ["CORRECT"] * 20)
    b = _lme_arm("b", ["WRONG"] * 3 + ["CORRECT"] * 17, failed=(0,))
    report = longmemeval.arm_summary(a + b)
    gate = report[1]["gate"]
    # One errored item in twenty is at the limit: published, and counted.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("fail", 19, 1)
    assert report[1]["judge"] == "17/19 (89.5%)"
    assert report[1]["delta"].startswith("-10.5pp [lb ") and "W0/T17/L2" in report[1]["delta"]
    assert "excluded=1" in "\n".join(longmemeval.arm_table(report))
    # The baseline reads its own usable items: none of its items errored.
    assert report[0]["judge"] == "20/20 (100.0%)"
    # An item that raised is one error row in every arm, and leaves every cell.
    a = _lme_arm("a", ["WRONG"] + ["CORRECT"] * 19, failed=(0,))
    report = longmemeval.arm_summary(a + b)
    assert [r["judge"] for r in report] == ["19/19 (100.0%)", "17/19 (89.5%)"]


def test_longmemeval_failed_judge_call_is_a_broken_run_of_its_arm():
    a = _lme_arm("a", ["CORRECT"] * 20)
    # Four answers the judge call failed on are labelled WRONG and say why.
    b = _lme_arm("b", ["WRONG"] * 4 + ["CORRECT"] * 16, (0, 1, 2, 3), "judge error: 503")
    allowed = longmemeval.arm_summary(a + b, gate_args=argparse.Namespace(gate_failure_limit=0.2))
    gate = allowed[1]["gate"]
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 16, 4)
    assert gate["delta_pp"] == 0.0 and gate["health_b"]["reasons"] == {"judge_error": 4}
    assert allowed[1]["judge"] == "16/16 (100.0%)"
    default = longmemeval.arm_summary(a + b)
    assert default[1]["gate"]["verdict"] == "withheld" and default[1]["delta"] == "withheld"
    # A repeated item is read by its labels: its first run's rationale is no receipt.
    b[0] = _lme_row("b", "q0", "CORRECT", "judge error: 503", repeat_labels="WRONG|CORRECT|CORRECT")
    repeated = longmemeval.arm_summary(a + b, gate_args=argparse.Namespace(gate_failure_limit=0.2))
    assert (repeated[1]["gate"]["n"], repeated[1]["gate"]["excluded"]) == (17, 3)


def test_longmemeval_unjudged_arms_have_no_gate():
    # Judging is off: no row has a label, an item that raised included.
    a = _lme_arm("a", [None] * 20, failed=(0,))
    b = _lme_arm("b", [None] * 20, failed=(0,))
    report = longmemeval.arm_summary(a + b)
    assert "gate" not in report[1] and "gate_lines" not in report[1]
    assert [(r["judge"], r["delta"]) for r in report] == [("—", ""), ("—", "")]
    assert report[1]["not_judged"] == 20
    table = "\n".join(longmemeval.arm_table(report))
    assert "withheld" not in table.lower() and "VERDICT" not in table
    assert "not judged: 20 item(s)" in table


def test_retrieval_request_error_does_not_publish_delta(tmp_path, monkeypatch, capsys):
    from bench.retrieval_recall import Row

    dataset = tmp_path / "dataset.json"
    dataset.write_text(
        json.dumps(
            {"org": "o", "namespace": "n", "questions": [{"query": "q", "gold_keys": ["k"]}]}
        )
    )
    out = tmp_path / "out.json"

    def run_arm(client, **kwargs):
        row = Row(query="q", gold_keys=["k"])
        row.error = "request failed" if kwargs["arm"] else ""
        return relied_on_sweep.ArmScores(kwargs["arm"], [row])

    monkeypatch.setattr(relied_on_sweep, "run_arm", run_arm)
    relied_on_sweep.main(["--dataset", str(dataset), "--arms", '[{}, {"x": 1}]', "--out", str(out)])
    result = json.loads(out.read_text())["arms"][1]
    assert result["gate"]["verdict"] == "withheld"
    assert "vs_baseline" not in result
    assert "WITHHELD" in capsys.readouterr().out


def _sweep(tmp_path, monkeypatch, capsys, arms, *flags):
    """A sweep whose arm i gets `arms[i][j]` for question j: hit, miss or error.
    Returns (exit code, the written report, the printed output)."""
    from bench.retrieval_recall import Row

    questions = [{"query": f"q{j}", "gold_keys": ["k"]} for j in range(len(arms[0]))]
    dataset = tmp_path / "dataset.json"
    dataset.write_text(json.dumps({"org": "o", "namespace": "n", "questions": questions}))
    out = tmp_path / "out.json"

    def run_arm(client, **kwargs):
        rows = []
        for j, outcome in enumerate(arms[kwargs["arm"]["i"]]):
            row = Row(query=f"q{j}", gold_keys=["k"], hit_rank=1 if outcome == "hit" else None)
            row.error = "request failed" if outcome == "error" else ""
            rows.append(row)
        return relied_on_sweep.ArmScores(kwargs["arm"], rows)

    monkeypatch.setattr(relied_on_sweep, "run_arm", run_arm)
    spec = json.dumps([{"i": i} for i in range(len(arms))])
    code = relied_on_sweep.main(
        ["--dataset", str(dataset), "--arms", spec, "--out", str(out), *flags]
    )
    return code, json.loads(out.read_text()), capsys.readouterr().out


def test_sweep_withheld_pair_shows_no_score_of_either_arm(tmp_path, monkeypatch, capsys):
    # Two failed requests in twenty are above the limit.
    arms = [["hit"] * 20, ["error"] * 2 + ["hit"] * 18]
    code, report, printed = _sweep(tmp_path, monkeypatch, capsys, arms, "--min-lb", "-1")
    assert report["arms"][1]["gate"]["verdict"] == "withheld"
    for entry in report["arms"]:
        assert not {"mrr", "hit@10", "vs_baseline"} & set(entry)
        assert len(entry["rows"]) == 20
    assert not re.search(r"(MRR|hit@10) \d", printed)
    assert "errors 2" in printed and "scores withheld" in printed
    # The exit code of --min-lb stays, and the line says why there is no bound.
    assert code == 1 and "None" not in printed
    assert "GATE: the last arm's comparison was withheld" in printed


def test_sweep_scores_no_errored_request_as_a_miss(tmp_path, monkeypatch, capsys):
    # One failed request in twenty is at the limit: published, and counted.
    arms = [["error"] + ["hit"] * 19, ["hit"] * 15 + ["miss"] * 4 + ["error"]]
    code, report, printed = _sweep(tmp_path, monkeypatch, capsys, arms, "--min-lb", "-1")
    baseline, arm = report["arms"]
    gate = arm["gate"]
    assert (gate["n"], gate["excluded"], gate["losses"]) == (18, 2, 4)
    # The arm's scores read the 18 questions the gate paired: 14 hits.
    assert arm["mrr"] == arm["hit@10"] == round(14 / 18, 4)
    assert arm["vs_baseline"]["hit@10"]["losses"] == 4
    assert arm["vs_baseline"]["mrr"]["mean"] == pytest.approx(-4 / 18)
    # The baseline's scores read the 19 requests it answered.
    assert baseline["mrr"] == baseline["hit@10"] == 1.0
    assert f"MRR {14 / 18:.3f}" in printed and "MRR 1.000" in printed
    assert "excluded=2" in printed
    assert code == 0 and "GATE" not in printed


@pytest.mark.asyncio
async def test_capture_error_withholds_even_without_gate_flag(tmp_path, monkeypatch, capsys):
    fz = route_replay.Frozen(
        route_replay.Question(qid="q", query="?", org="o", namespace="n", reference="x"),
        {"results": [], "abstain_code": "capture_error"},
    )
    monkeypatch.setattr(route_replay, "_load_frozen", lambda *args: [fz])
    monkeypatch.setattr(route_replay, "_install_replay_patches", lambda: None)

    async def run(arm, frozen, args):
        return [route_replay.ArmResult(arm=arm, qid="q", verdict="wrong")]

    monkeypatch.setattr(route_replay, "_run_arm", run)

    async def judge(rows, by_qid, args):
        return 0.0

    monkeypatch.setattr(route_replay, "_judge", judge)
    out = tmp_path / "out.json"
    args = SimpleNamespace(
        frozen="fixture",
        limit=1,
        arms="strong,cheap",
        judge="fixture",
        strong="s",
        cheap="c",
        top_k=1,
        out=str(out),
        gate=False,
    )
    await route_replay.cmd_replay(args)
    result = json.loads(out.read_text())["summary"]
    assert result["cheap_gate"]["verdict"] == "withheld"
    assert "arms" not in result and "cheap_vs_strong" not in result
    assert "WITHHELD" in capsys.readouterr().out
    # The same replay with judging off is not a judged comparison: its cost and
    # latency report is printed and written, and no gate runs.
    args.judge = ""
    await route_replay.cmd_replay(args)
    result = json.loads(out.read_text())["summary"]
    assert set(result) == {"arms", "config"} and result["arms"]["cheap"]["n"] == 1
    printed = capsys.readouterr().out
    assert "route_replay summary" in printed and "WITHHELD" not in printed
    assert "not judged: 1 of 1 question(s) (judging is off)" in printed


@pytest.mark.asyncio
async def test_rejudge_keeps_capture_failure_withheld(tmp_path, monkeypatch, capsys):
    fz = route_replay.Frozen(
        route_replay.Question(qid="q", query="?", org="o", namespace="n", reference="x"),
        {"results": [], "abstain_code": "capture_error"},
    )
    monkeypatch.setattr(route_replay, "_load_frozen", lambda *args: [fz])

    async def judge(rows, by_qid, args):
        for r in rows:
            r.verdict = "correct"
        return 0.0

    monkeypatch.setattr(route_replay, "_judge", judge)
    path = tmp_path / "results.json"
    path.write_text(
        json.dumps(
            {
                "rows": {
                    arm: [asdict(route_replay.ArmResult(arm=arm, qid="q", verdict="wrong"))]
                    for arm in ("strong", "cheap")
                }
            }
        )
    )
    await route_replay.cmd_rejudge(
        SimpleNamespace(results=str(path), frozen="fixture", judge="fixture", out="")
    )
    result = json.loads(path.read_text())["summary"]
    assert result["cheap_gate"]["verdict"] == "withheld"
    assert "cheap_vs_strong" not in result
    assert "WITHHELD" in capsys.readouterr().out


def _replay_rows(arm: str, verdicts: dict[str, str], cost: float) -> list[route_replay.ArmResult]:
    return [
        route_replay.ArmResult(arm=arm, qid=qid, verdict=verdict, cost_usd=cost, latency_ms=100)
        for qid, verdict in verdicts.items()
    ]


def _replay_frozen(
    qids: list[str], *, no_reference: tuple[str, ...] = (), capture_error: tuple[str, ...] = ()
) -> list[route_replay.Frozen]:
    return [
        route_replay.Frozen(
            route_replay.Question(
                qid=qid,
                query="?",
                org="o",
                namespace="n",
                reference="" if qid in no_reference else "x",
            ),
            {"results": [], "abstain_code": "capture_error" if qid in capture_error else ""},
        )
        for qid in qids
    ]


_QIDS = [f"q{i:02d}" for i in range(20)]


def test_unjudged_replay_keeps_its_report_and_has_no_gate(capsys):
    results = {
        "strong": _replay_rows("strong", dict.fromkeys(_QIDS, ""), 0.04),
        "cheap": _replay_rows("cheap", dict.fromkeys(_QIDS, ""), 0.01),
    }
    summary = route_replay.validated_summary(
        results, _replay_frozen(_QIDS), argparse.Namespace(judge="")
    )
    assert summary == route_replay.summarize(results)
    assert not [key for key in summary if key.endswith("_gate")]
    assert summary["arms"]["cheap"]["cost_usd"] == 0.2
    assert summary["arms"]["cheap"]["latency_p50_ms"] == 100
    assert summary["cheap_vs_strong"]["cost_saved_pct"] == 75.0
    assert summary["cheap_vs_strong"]["accuracy_delta_pp"] is None
    printed = capsys.readouterr().out
    assert "WITHHELD" not in printed and "gate" not in printed
    assert "not judged: 20 of 20 question(s) (judging is off)" in printed


def test_a_question_with_no_reference_is_no_item_of_the_replay_gate(capsys):
    verdicts = {**dict.fromkeys(_QIDS[:10], "correct"), "q07": ""}
    results = {
        "strong": _replay_rows("strong", verdicts, 0.04),
        "cheap": _replay_rows("cheap", verdicts, 0.01),
    }
    summary = route_replay.validated_summary(
        results,
        _replay_frozen(_QIDS[:10], no_reference=("q07",)),
        argparse.Namespace(judge="fixture"),
    )
    gate = summary["cheap_gate"]
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 9, 0)
    assert gate["health_a"]["expected"] == gate["health_b"]["expected"] == 9
    # The unjudged ask keeps its cost and latency in the table.
    assert summary["arms"]["cheap"]["n"] == 10 and summary["arms"]["cheap"]["graded"] == 9
    assert "excluded_qids" not in summary
    printed = capsys.readouterr().out
    assert "not judged: 1 of 10 question(s) (no reference): q07" in printed
    assert "WITHHELD" not in printed


def test_an_abstention_on_a_question_with_no_reference_is_out_of_the_gate_denominator():
    judged = dict.fromkeys(_QIDS[:10], "correct")
    results = {
        # The strong arm abstains on q03 and on q07, which has no reference.
        "strong": _replay_rows("strong", {**judged, "q03": "abstained", "q07": "abstained"}, 0.04),
        "cheap": _replay_rows("cheap", {**judged, "q07": ""}, 0.01),
    }
    summary = route_replay.validated_summary(
        results,
        _replay_frozen(_QIDS[:10], no_reference=("q07",)),
        argparse.Namespace(judge="fixture"),
    )
    gate = summary["cheap_gate"]
    assert (gate["n"], gate["accuracy_a"], gate["accuracy_b"]) == (9, 0.8889, 1.0)
    strong, cheap = summary["arms"]["strong"], summary["arms"]["cheap"]
    # The table counts both abstentions; the gate's denominator holds the one
    # on a question the gate reads.
    assert (strong["n"], strong["graded"], strong["abstained"]) == (10, 8, 2)
    assert strong["accuracy_abstain_wrong"] == round(gate["accuracy_a"], 3) == 0.889
    assert cheap["accuracy_abstain_wrong"] == round(gate["accuracy_b"], 3) == 1.0
    # The denominator saved beside the number says which abstentions it holds.
    assert "abstained on a question the gate reads" in strong["accuracy_abstain_wrong_denominator"]
    # With judging off no question is judged: an abstention is counted, and no
    # accuracy is read from it.
    asked = {**dict.fromkeys(_QIDS[:10], ""), "q03": "abstained"}
    results = {arm: _replay_rows(arm, asked, 0.01) for arm in ("strong", "cheap")}
    summary = route_replay.validated_summary(
        results, _replay_frozen(_QIDS[:10]), argparse.Namespace(judge="")
    )
    arm = summary["arms"]["strong"]
    assert (arm["abstained"], arm["accuracy"], arm["accuracy_abstain_wrong"]) == (1, None, None)


def test_replay_within_the_failure_limit_keeps_its_report_over_the_rows_left(capsys):
    strong = {**dict.fromkeys(_QIDS, "correct"), "q00": "abstained"}
    cheap = {**strong, **dict.fromkeys(_QIDS[1:5], "wrong")}
    results = {
        "strong": _replay_rows("strong", strong, 0.04),
        "cheap": _replay_rows("cheap", cheap, 0.01),
    }
    frozen = _replay_frozen(_QIDS, capture_error=("q00",))
    summary = route_replay.validated_summary(results, frozen, argparse.Namespace(judge="fixture"))
    gate = summary["cheap_gate"]
    # One capture error in twenty is at the limit: published, and counted.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("fail", 19, 1)
    assert gate["health_b"]["reasons"] == {"capture_error": 1}
    assert summary["excluded_qids"] == ["q00"]
    # The report reads the rows the gate paired.
    assert summary["arms"]["strong"]["n"] == summary["arms"]["cheap"]["n"] == gate["n"]
    assert summary["arms"]["cheap"]["abstained"] == 0
    assert summary["arms"]["cheap"]["accuracy"] == round(gate["accuracy_b"], 3)
    versus = summary["cheap_vs_strong"]
    assert sum(versus["accuracy_wtl"]) == gate["n"] and versus["accuracy_wtl"][2] == gate["losses"]
    assert versus["cost_saved_pct"] == 75.0
    printed = capsys.readouterr().out
    assert "excluded=1" in printed
    assert "excluded from every table: 1 question(s) a comparison left out: q00" in printed

    # A question one pair left out leaves every arm's table.
    results["cascade"] = _replay_rows("cascade", {**strong, "q05": "error"}, 0.02)
    summary = route_replay.validated_summary(
        results, frozen, argparse.Namespace(judge="fixture", gate_failure_limit=0.1)
    )
    assert (summary["cheap_gate"]["n"], summary["cascade_gate"]["n"]) == (19, 18)
    assert summary["excluded_qids"] == ["q00", "q05"]
    assert {arm: v["n"] for arm, v in summary["arms"].items()} == dict.fromkeys(results, 18)
    # At the default limit the cascade pair is withheld, and no report is published.
    summary = route_replay.validated_summary(results, frozen, argparse.Namespace(judge="fixture"))
    assert set(summary) == {"cheap_gate", "cascade_gate"}
    assert summary["cascade_gate"]["verdict"] == "withheld"


# Run health prints whatever the flags; `--gate` adds the statistical verdict
# block. The gate's record is written either way.


def test_locomo_compare_prints_the_verdict_block_only_under_gate(monkeypatch, capsys):
    a = _locomo_rows(["CORRECT"] * 20)
    b = _locomo_rows(["WRONG"] * 4 + ["CORRECT"] * 16)
    quiet, printed = _locomo_compare(monkeypatch, capsys, a, b)
    assert "run health: excluded=0" in printed
    assert "VERDICT" not in printed and "gate: n=" not in printed
    loud, printed = _locomo_compare(monkeypatch, capsys, a, b, gate=True)
    assert "gate: n=20" in printed and "VERDICT FAIL" in printed
    assert quiet == loud and (quiet["gate"]["verdict"], quiet["delta_pp"]) == ("fail", -20.0)


def test_membench_compare_prints_the_verdict_block_only_under_gate(tmp_path, capsys):
    a = [{"qid": f"q{i}", "correct": True} for i in range(20)]
    b = [{"qid": f"q{i}", "correct": i >= 4} for i in range(20)]
    quiet = _membench_compare(tmp_path, a, b)
    printed = capsys.readouterr().out
    assert "run health: excluded=0" in printed
    assert "VERDICT" not in printed and "gate: n=" not in printed
    loud = _membench_compare(tmp_path, a, b, gate=True)
    printed = capsys.readouterr().out
    assert "gate: n=20" in printed and "VERDICT FAIL" in printed
    assert quiet == loud and (quiet["verdict"], quiet["delta_pp"]) == ("fail", -20.0)


def test_longmemeval_table_prints_the_verdict_block_only_under_gate():
    rows = _lme_arm("a", ["CORRECT"] * 20) + _lme_arm("b", ["WRONG"] * 4 + ["CORRECT"] * 16)
    quiet = longmemeval.arm_summary(rows)
    table = "\n".join(longmemeval.arm_table(quiet))
    assert "run health: excluded=0" in table and "VERDICT" not in table
    loud = longmemeval.arm_summary(rows, gate_args=argparse.Namespace(gate=True))
    assert "VERDICT FAIL" in "\n".join(longmemeval.arm_table(loud))
    assert quiet[1]["gate"] == loud[1]["gate"] and quiet[1]["gate"]["verdict"] == "fail"
    assert quiet[1]["delta"] == loud[1]["delta"] != ""


def test_sweep_prints_the_verdict_block_only_under_gate(tmp_path, monkeypatch, capsys):
    arms = [["hit"] * 20, ["hit"] * 16 + ["miss"] * 4]
    _, quiet, printed = _sweep(tmp_path, monkeypatch, capsys, arms)
    assert "run health: excluded=0" in printed and "VERDICT" not in printed
    assert "MRR 0.800" in printed
    _, loud, printed = _sweep(tmp_path, monkeypatch, capsys, arms, "--gate")
    assert "VERDICT FAIL" in printed
    assert quiet == loud and quiet["arms"][1]["gate"]["verdict"] == "fail"


def test_replay_prints_the_verdict_block_only_under_gate(capsys):
    strong = dict.fromkeys(_QIDS, "correct")
    results = {
        "strong": _replay_rows("strong", strong, 0.04),
        "cheap": _replay_rows("cheap", {**strong, **dict.fromkeys(_QIDS[:4], "wrong")}, 0.01),
    }
    frozen = _replay_frozen(_QIDS)
    quiet = route_replay.validated_summary(results, frozen, argparse.Namespace(judge="fixture"))
    printed = capsys.readouterr().out
    assert "run health: excluded=0" in printed and "VERDICT" not in printed
    loud = route_replay.validated_summary(
        results, frozen, argparse.Namespace(judge="fixture", gate=True)
    )
    assert "VERDICT FAIL" in capsys.readouterr().out
    assert quiet == loud and quiet["cheap_gate"]["verdict"] == "fail"
    assert quiet["cheap_vs_strong"]["accuracy_delta_pp"] == -20.0


def _stub_synthesis(monkeypatch, verdict_of) -> None:
    """A replay with no model: every arm answers every question it is given, and
    the judge grades the ask of `arm` on `qid` as `verdict_of(arm, qid)`."""
    monkeypatch.setattr(route_replay, "_install_replay_patches", lambda: None)

    async def run(arm, frozen, args):
        return [
            route_replay.ArmResult(arm=arm, qid=fz.q.qid, answer="x", cost_usd=0.01)
            for fz in frozen
        ]

    async def judge(rows, by_qid, args):
        for r in rows:
            if not r.verdict and by_qid[r.qid].q.reference:
                r.verdict = verdict_of(r.arm, r.qid)
        return 0.0

    monkeypatch.setattr(route_replay, "_run_arm", run)
    monkeypatch.setattr(route_replay, "_judge", judge)


async def _replay(tmp_path, frozen, *, limit=0, repeats=1) -> Path:
    """Replay strong and cheap over a frozen file on disk; the results file."""
    path = tmp_path / "frozen.jsonl"
    route_replay._write_jsonl(
        str(path), [{"q": asdict(fz.q), "search": fz.search} for fz in frozen]
    )
    out = tmp_path / "out.json"
    args = SimpleNamespace(
        frozen=str(path),
        limit=limit,
        arms="strong,cheap",
        judge="fixture",
        strong="s",
        cheap="c",
        top_k=1,
        repeats=repeats,
        concurrency=4,
        out=str(out),
    )
    assert await route_replay.cmd_replay(args) == 0
    return out


def _saved(out: Path) -> dict:
    return json.loads(out.read_text())


async def _rejudge(out: Path) -> dict:
    args = SimpleNamespace(results=str(out), frozen="", judge="fixture", concurrency=4, out="")
    assert await route_replay.cmd_rejudge(args) == 0
    return _saved(out)


@pytest.mark.asyncio
async def test_rejudge_of_a_limited_replay_publishes(tmp_path, monkeypatch, capsys):
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    # Two frozen questions, the first replayed: the second was never asked.
    out = await _replay(tmp_path, _replay_frozen(["q0", "q1"]), limit=1)
    capsys.readouterr()
    summary = (await _rejudge(out))["summary"]
    gate = summary["cheap_gate"]
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 1, 0)
    assert gate["health_a"]["expected"] == gate["health_b"]["expected"] == 1
    assert summary["arms"]["cheap"]["n"] == 1
    assert summary["config"]["qids"] == ["q0"] and summary["config"]["rejudged"] is True
    printed = capsys.readouterr().out
    assert "WITHHELD" not in printed and "records no plan" not in printed


@pytest.mark.asyncio
async def test_rejudge_counts_no_capture_error_of_a_question_the_replay_left_out(
    tmp_path, monkeypatch
):
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    frozen = _replay_frozen([*_QIDS, "q20"], capture_error=("q20",))
    summary = (await _rejudge(await _replay(tmp_path, frozen, limit=20)))["summary"]
    gate = summary["cheap_gate"]
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 20, 0)
    assert gate["health_a"]["reasons"] == gate["health_b"]["reasons"] == {}


@pytest.mark.asyncio
async def test_rejudge_withholds_when_a_replayed_question_has_no_row(tmp_path, monkeypatch):
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    # Three frozen questions, two replayed; the file then loses q1 in both arms.
    out = await _replay(tmp_path, _replay_frozen(["q0", "q1", "q2"]), limit=2)
    data = json.loads(out.read_text())
    data["rows"] = {
        arm: [r for r in rows if r["qid"] != "q1"] for arm, rows in data["rows"].items()
    }
    out.write_text(json.dumps(data))
    summary = (await _rejudge(out))["summary"]
    gate = summary["cheap_gate"]
    assert gate["verdict"] == "withheld" and "arms" not in summary
    for health in (gate["health_a"], gate["health_b"]):
        assert (health["expected"], health["unfinished"]) == (2, 1)


@pytest.mark.asyncio
async def test_rejudge_gates_on_the_regraded_verdict_of_each_row(tmp_path, monkeypatch):
    # Three repeats: the first judge calls every cheap answer wrong.
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct" if arm == "strong" else "wrong")
    out = await _replay(tmp_path, _replay_frozen(_QIDS), repeats=3)
    saved = json.loads(out.read_text())
    assert saved["rows"]["cheap"][0]["repeat_verdicts"] == "wrong|wrong|wrong"
    assert saved["summary"]["cheap_gate"]["accuracy_b"] == 0.0
    # The second judge calls the one saved answer of every row correct.
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    data = await _rejudge(out)
    gate = data["summary"]["cheap_gate"]
    assert (gate["accuracy_a"], gate["accuracy_b"], gate["delta_pp"]) == (1.0, 1.0, 0.0)
    assert (gate["repeats_a"], gate["repeats_b"]) == (1, 1)
    # The table and the gate read the same label of each row.
    assert data["summary"]["arms"]["cheap"]["accuracy"] == 1.0
    assert data["summary"]["arms"]["cheap"]["flip_rate"] is None
    assert {r["repeat_verdicts"] for r in data["rows"]["cheap"]} == {""}


@pytest.mark.asyncio
async def test_rejudge_keeps_an_ask_that_raised_on_its_first_run_an_errored_ask(
    tmp_path, monkeypatch
):
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    answer_all = route_replay._run_arm
    asked: list[str] = []

    async def run(arm, frozen, args):
        rows = await answer_all(arm, frozen, args)
        if arm == "cheap" and arm not in asked:
            # The first of the three cheap asks of q00 raised: it has no answer.
            rows[0].answer, rows[0].verdict, rows[0].detail = "", "error", "TimeoutError: ask"
        asked.append(arm)
        return rows

    monkeypatch.setattr(route_replay, "_run_arm", run)
    out = await _replay(tmp_path, _replay_frozen(_QIDS), repeats=3)
    saved = _saved(out)
    row = saved["rows"]["cheap"][0]
    # The two later asks outvote the error, and the saved answer is the first run's.
    assert (row["qid"], row["answer"], row["verdict"]) == ("q00", "", "correct")
    assert row["repeat_verdicts"] == "error|correct|correct"
    gate = saved["summary"]["cheap_gate"]
    assert (gate["n"], gate["excluded"]) == (20, 0)
    data = await _rejudge(out)
    gate = data["summary"]["cheap_gate"]
    # There is no answer to regrade: the row is an errored ask, not a wrong answer.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 19, 1)
    assert gate["health_a"]["reasons"] == {}
    assert gate["health_b"]["reasons"] == {"all_repeats_errored": 1}
    assert (gate["accuracy_a"], gate["accuracy_b"], gate["delta_pp"]) == (1.0, 1.0, 0.0)
    row = data["rows"]["cheap"][0]
    assert (row["verdict"], row["detail"]) == ("error", "TimeoutError: ask")
    assert row["repeat_verdicts"] == ""
    assert data["summary"]["excluded_qids"] == ["q00"]


@pytest.mark.asyncio
async def test_rejudge_regrades_an_answer_whose_first_judge_call_failed(tmp_path, monkeypatch):
    # The harness's own judge over a model stub: it writes the detail a rejudge reads.
    monkeypatch.setattr(route_replay, "_install_replay_patches", lambda: None)

    async def run(arm, frozen, args):
        return [
            route_replay.ArmResult(arm=arm, qid=fz.q.qid, answer=f"{arm} {fz.q.qid}")
            for fz in frozen
        ]

    judged: list[str] = []
    fails_once = ["cheap q00"]

    class Judge:
        async def complete(self, system, user, max_tokens):
            answer = user.rsplit("\n", 1)[-1]
            judged.append(answer)
            if answer in fails_once:
                fails_once.remove(answer)
                raise TimeoutError("slow")
            return SimpleNamespace(text="CORRECT")

    monkeypatch.setattr(route_replay, "_run_arm", run)
    monkeypatch.setattr("server.llm.client.get_llm_client_for_model", lambda model: Judge())
    out = await _replay(tmp_path, _replay_frozen(_QIDS), repeats=3)
    row = _saved(out)["rows"]["cheap"][0]
    # The first of the three judge calls on the cheap answer to q00 raised. The
    # answer is on file, and the detail says the judge call is what failed.
    assert (row["qid"], row["answer"], row["verdict"]) == ("q00", "cheap q00", "correct")
    assert row["repeat_verdicts"] == "error|correct|correct"
    assert row["detail"] == "judge TimeoutError: slow"
    judged.clear()
    data = await _rejudge(out)
    gate = data["summary"]["cheap_gate"]
    # Every answer is regraded: no row is an errored ask.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 20, 0)
    assert gate["health_b"]["reasons"] == {} and "excluded_qids" not in data["summary"]
    assert len(judged) == 40 and judged.count("cheap q00") == 1
    row = data["rows"]["cheap"][0]
    assert (row["verdict"], row["detail"], row["repeat_verdicts"]) == ("correct", "CORRECT", "")
    # A judge call that fails in the rejudge too leaves the row an errored judge call.
    fails_once.append("cheap q00")
    row = (await _rejudge(out))["rows"]["cheap"][0]
    assert (row["verdict"], row["detail"]) == ("error", "judge TimeoutError: slow")
    # The next rejudge grades it: the answer is still on file.
    data = await _rejudge(out)
    assert data["rows"]["cheap"][0]["verdict"] == "correct"
    assert data["summary"]["cheap_gate"]["excluded"] == 0


@pytest.mark.asyncio
async def test_rejudge_keeps_a_first_run_abstention_an_abstention(tmp_path, monkeypatch):
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    answer_all = route_replay._run_arm
    asked: list[str] = []

    async def run(arm, frozen, args):
        rows = await answer_all(arm, frozen, args)
        if arm == "cheap" and arm not in asked:
            # The first of the three cheap asks of q00 abstained: its answer is empty.
            rows[0].answer, rows[0].verdict = "", "abstained"
        asked.append(arm)
        return rows

    monkeypatch.setattr(route_replay, "_run_arm", run)
    out = await _replay(tmp_path, _replay_frozen(_QIDS), repeats=3)
    row = _saved(out)["rows"]["cheap"][0]
    # The two later asks outvote the abstention, and the saved answer is the first run's.
    assert (row["qid"], row["answer"], row["verdict"]) == ("q00", "", "correct")
    assert row["repeat_verdicts"] == "abstained|correct|correct"
    data = await _rejudge(out)
    row = data["rows"]["cheap"][0]
    # The judge is sent no empty answer: the row is the abstention its answer is.
    assert (row["verdict"], row["repeat_verdicts"]) == ("abstained", "")
    gate = data["summary"]["cheap_gate"]
    assert (gate["n"], gate["excluded"]) == (20, 0)
    assert (gate["accuracy_a"], gate["accuracy_b"], gate["losses"]) == (1.0, 0.95, 1)
    assert data["summary"]["arms"]["cheap"]["abstained"] == 1


@pytest.mark.asyncio
async def test_rejudge_of_a_file_with_no_saved_inventory_reads_its_rows(
    tmp_path, monkeypatch, capsys
):
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    out = await _replay(tmp_path, _replay_frozen(["q0", "q1", "q2"]), limit=2)
    data = json.loads(out.read_text())
    del data["summary"]["config"]["qids"]
    out.write_text(json.dumps(data))
    capsys.readouterr()
    summary = (await _rejudge(out))["summary"]
    # The union of the arms' rows is the inventory: q2 was never replayed.
    gate = summary["cheap_gate"]
    assert (gate["verdict"], gate["n"]) == ("unresolved", 2)
    assert gate["health_a"]["expected"] == 2
    assert "qids" not in summary["config"]
    assert "records no plan" in capsys.readouterr().out
    # A question one arm holds and the other lacks is unfinished in the other.
    data["rows"]["cheap"] = data["rows"]["cheap"][:1]
    out.write_text(json.dumps(data))
    gate = (await _rejudge(out))["summary"]["cheap_gate"]
    assert gate["verdict"] == "withheld"
    assert (gate["health_a"]["unfinished"], gate["health_b"]["unfinished"]) == (0, 1)


@pytest.mark.asyncio
async def test_rejudge_refuses_a_frozen_file_that_lacks_a_replayed_question(
    tmp_path, monkeypatch, capsys
):
    _stub_synthesis(monkeypatch, lambda arm, qid: "correct")
    frozen = _replay_frozen(["q0", "q1"])
    out = await _replay(tmp_path, frozen)
    before = _saved(out)
    other = tmp_path / "other.jsonl"
    route_replay._write_jsonl(str(other), [{"q": asdict(frozen[0].q), "search": {}}])
    args = SimpleNamespace(results=str(out), frozen=str(other), judge="fixture", out="")
    # Without the question there is no reference to judge against and no capture state.
    assert await route_replay.cmd_rejudge(args) == 2
    assert "lacks 1 question(s) the replay ran: q1" in capsys.readouterr().err
    assert _saved(out) == before


def test_rejudge_takes_the_gate_flags_of_replay(tmp_path, monkeypatch, capsys):
    # One ask of the cheap arm errored and one capture failed: 2 of 20.
    errored = ("cheap", "q01")
    _stub_synthesis(monkeypatch, lambda arm, qid: "error" if (arm, qid) == errored else "correct")
    out = asyncio.run(_replay(tmp_path, _replay_frozen(_QIDS, capture_error=("q00",))))
    command = ["rejudge", "--results", str(out), "--judge", "fixture"]
    assert route_replay.main(command) == 0
    gate = json.loads(out.read_text())["summary"]["cheap_gate"]
    assert gate["verdict"] == "withheld" and gate["failure_limit"] == 0.05
    flags = ["--gate-failure-limit", "0.1", "--gate-band", "2.5", "--gate-min-delta", "-1"]
    capsys.readouterr()
    assert route_replay.main(command + flags) == 0
    gate = json.loads(out.read_text())["summary"]["cheap_gate"]
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("pass", 18, 2)
    assert (gate["failure_limit"], gate["band_pp"], gate["min_delta_pp"]) == (0.1, 2.5, -1.0)
    printed = capsys.readouterr().out
    assert "run health: excluded=2" in printed and "VERDICT" not in printed
    assert route_replay.main([*command, *flags, "--gate"]) == 0
    assert "VERDICT PASS" in capsys.readouterr().out
    # A rejudge asks the server nothing and regrades one saved answer.
    for flags in (["--credit"], ["--repeats", "3"]):
        with pytest.raises(SystemExit):
            route_replay.main(command + flags)


# ---- a build that wrote no memory -------------------------------------------
#
# One rule in the three ingesting harnesses: an item whose namespace this run
# built, from a history that had something to ingest, and whose build wrote no
# memory is a broken run of the item (`zero_evidence`). A reused namespace has
# no count, and an empty history had no evidence to write.


def _mb_rows(counts: list[int | None], **fields) -> list[dict]:
    """One usable membench row per build count: an int for an item this run
    ingested, None for a namespace reused from --namespace-json. Every item
    had text to ingest."""
    return [
        {"qid": f"q{i}", "correct": True, "stored_chars": 40, "memories_written": count, **fields}
        for i, count in enumerate(counts)
    ]


def _reasons(gate: dict) -> tuple[dict, dict]:
    return gate["health_a"]["reasons"], gate["health_b"]["reasons"]


def test_membench_build_that_wrote_no_memory_is_a_broken_run_of_its_item(tmp_path, capsys):
    # File A's run ingested item 0 and its build wrote nothing; file B's run
    # asked the same namespaces. Read as an ordinary answer, the item stays in
    # both denominators.
    reused = _mb_rows([None] * 20)
    result = _membench_compare(tmp_path, _mb_rows([0] + [7] * 19), reused)
    # One in twenty is at the limit: published over the usable items.
    assert (result["verdict"], result["n"], result["excluded"]) == ("unresolved", 19, 1)
    assert _reasons(result) == ({"zero_evidence": 1}, {})
    assert "reasons={'zero_evidence': 1}" in capsys.readouterr().out
    # Two in twenty are above it.
    result = _membench_compare(tmp_path, _mb_rows([0, 0] + [7] * 18), reused)
    assert result["verdict"] == "withheld" and _reasons(result) == ({"zero_evidence": 2}, {})


def test_membench_absent_count_or_empty_history_is_no_receipt(tmp_path):
    reused = _mb_rows([None] * 20)
    # A file written without the column pairs with one that has it.
    old = [{"qid": f"q{i}", "correct": True} for i in range(20)]
    # An item with no text to ingest had no evidence to write.
    empty = _mb_rows([0] * 20, stored_chars=0)
    for a, b in ((reused, reused), (old, _mb_rows([7] * 20)), (empty, old)):
        result = _membench_compare(tmp_path, a, b)
        assert (result["verdict"], result["n"], result["excluded"]) == ("unresolved", 20, 0)
        assert _reasons(result) == ({}, {})


def test_membench_run_that_raised_keeps_its_own_reason(tmp_path):
    rows = _mb_rows([0] + [7] * 19)
    rows[0]["error"] = "HTTPStatusError: 503"
    result = _membench_compare(tmp_path, rows, _mb_rows([None] * 20))
    # One reason per item: the run that raised, not the count it left behind.
    assert result["excluded"] == 1 and _reasons(result) == ({"execution_error": 1}, {})


async def _membench_row(monkeypatch, *, written: int, sessions: int = 2, reused=False) -> dict:
    """The row of one item run against a fake server whose every ingest call
    writes `written` memories."""

    async def post(client, path, body, token, retries=3):
        if path == "/v1/memory.set_from_messages":
            return {
                "written": [{"memory_key": f"{body['session_id']}-{i}"} for i in range(written)]
            }
        return {"answer": "A", "results": []}

    async def registered(post, **kwargs):
        return True

    monkeypatch.setattr(membench, "_post", post)
    monkeypatch.setattr(membench, "register_bench_namespace", registered)
    monkeypatch.setattr(membench, "remember_bench_namespace", lambda org, namespace: None)
    item = membench.Item(
        scenario="observation",
        qtype="Simple",
        subset="",
        tid=1,
        question="Where does Ada live?",
        choices={"A": "Lisbon", "B": "Porto"},
        ground_truth="A",
        question_date="2024-10-06",
        evidence=[],
        sessions=[
            membench.Session(
                sid=f"s{i}", date="", messages=[{"role": "user", "content": "Ada moved to Lisbon"}]
            )
            for i in range(sessions)
        ],
    )
    args = argparse.Namespace(seed=1, noise=0, org="o", token="", top_k=5)
    reuse = {item.qid: "mb-earlier"} if reused else None
    return asdict(await membench.run_item(None, args, item, [], asyncio.Semaphore(1), reuse))


async def test_membench_row_carries_what_its_ingest_wrote(monkeypatch, tmp_path):
    built = await _membench_row(monkeypatch, written=3)
    # Two sessions, three memories each.
    assert (built["memories_written"], built["error"], built["correct"]) == (6, "", True)
    starved = await _membench_row(monkeypatch, written=0)
    assert starved["memories_written"] == 0 and starved["stored_chars"] > 0
    # A namespace --namespace-json names is asked, not ingested: no count, not 0.
    reused = await _membench_row(monkeypatch, written=3, reused=True)
    assert (reused["memories_written"], reused["namespace"]) == (None, "mb-earlier")
    empty = await _membench_row(monkeypatch, written=0, sessions=0)
    assert (empty["memories_written"], empty["stored_chars"]) == (0, 0)

    # The rows the harness writes are the receipts --compare reads.
    def compare(last: dict) -> dict:
        rows_a = [{**built, "qid": f"q{i}"} for i in range(19)] + [{**last, "qid": "q19"}]
        rows_b = [{**reused, "qid": f"q{i}"} for i in range(20)]
        return _membench_compare(tmp_path, rows_a, rows_b)

    result = compare(starved)
    assert result["excluded"] == 1 and _reasons(result) == ({"zero_evidence": 1}, {})
    for usable in (empty, reused, built):
        result = compare(usable)
        assert result["excluded"] == 0 and _reasons(result) == ({}, {})


def _locomo_conversations(counts: list[str | None]) -> list[dict[str, str]]:
    """One question per conversation. `counts[i]` is the `memories_written`
    cell of conversation i: a count for a conversation this run built, "" for
    a reused namespace, None for a CSV written without the column."""
    return [
        {
            "sample_id": f"c{i}",
            "question_index": "0",
            "question": f"q{i}",
            "label": "CORRECT",
            "category_name": "multi_hop",
            "ingest_errors": "0",
            **({} if count is None else {"memories_written": count}),
        }
        for i, count in enumerate(counts)
    ]


def test_locomo_build_that_wrote_no_memory_is_a_broken_run_of_its_questions(monkeypatch, capsys):
    # File A's run built conversation 0 and wrote nothing; file B's run reused
    # the namespaces. Read as an ordinary answer, the question is a WRONG label
    # of arm A in both denominators.
    a = _locomo_conversations(["0"] + ["31"] * 19)
    a[0]["label"] = "WRONG"
    reused = _locomo_conversations([""] * 20)
    report, output = _locomo_compare(monkeypatch, capsys, a, reused)
    gate = report["gate"]
    # One in twenty is at the limit: published over the usable questions.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 19, 1)
    assert _reasons(gate) == ({"zero_evidence": 1}, {})
    assert "reasons={'zero_evidence': 1}" in output
    assert (report["paired_questions"], report["accuracy_a"], report["delta_pp"]) == (19, 1.0, 0.0)
    # Two in twenty are above it.
    report, _ = _locomo_compare(
        monkeypatch, capsys, _locomo_conversations(["0", "0"] + ["31"] * 18), reused
    )
    assert report["gate"]["verdict"] == "withheld"
    assert _reasons(report["gate"]) == ({"zero_evidence": 2}, {})


def test_locomo_absent_count_is_no_receipt(monkeypatch, capsys):
    reused = _locomo_conversations([""] * 20)
    # A CSV written without the column pairs with one that has it.
    old = _locomo_conversations([None] * 20)
    for a, b in ((reused, reused), (old, _locomo_conversations(["31"] * 20)), (old, old)):
        gate = _locomo_compare(monkeypatch, capsys, a, b)[0]["gate"]
        assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 20, 0)
        assert _reasons(gate) == ({}, {})


def test_locomo_failed_ingest_that_wrote_no_memory_reports_the_failed_ingest(monkeypatch, capsys):
    a = _locomo_conversations(["0"] + ["31"] * 19)
    a[0]["ingest_errors"] = "4"
    gate = _locomo_compare(monkeypatch, capsys, a, _locomo_conversations([""] * 20))[0]["gate"]
    # One reason per question: the failed ingest, not the count it left behind.
    assert gate["excluded"] == 1 and _reasons(gate) == ({"failed_ingest": 1}, {})


def test_locomo_build_count_reaches_every_question_row_of_the_conversation(tmp_path, capsys):
    builds = [
        locomo_qa.ConversationBuild(sample_id="c1", namespace="ns-1", sessions=4, turns=60),
        locomo_qa.ConversationBuild(
            sample_id="c2", namespace="ns-2", sessions=4, turns=60, written=31
        ),
        # A conversation with no session: nothing to ingest, so its zero is no count.
        locomo_qa.ConversationBuild(sample_id="c3", namespace="ns-3"),
    ]
    rows: list[locomo_qa.QuestionResult] = []
    # ns-4 was built by an earlier run: this run holds no build of it.
    asked = (("c1", "ns-1", 3), ("c2", "ns-2", 2), ("c3", "ns-3", 1), ("c4", "ns-4", 1))
    for sample_id, namespace, questions in asked:
        stamped = [_locomo_result(i) for i in range(questions)]
        locomo_qa.stamp_conversation(stamped, sample_id, namespace, builds)
        rows.extend(stamped)
    assert [r.memories_written for r in rows] == [0, 0, 0, 31, 31, None, None]

    # The column the harness writes is the receipt --compare reads: an absent
    # count is an empty cell.
    path = tmp_path / "run.csv"
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(rows[0])))
        writer.writeheader()
        writer.writerows(asdict(r) for r in rows)
    cells = [r["memories_written"] for r in locomo_qa._load_rows(str(path))]
    assert cells == ["0", "0", "0", "31", "31", "", ""]
    locomo_qa.compare_command(str(path), str(path), argparse.Namespace())
    printed = capsys.readouterr().out
    gate = json.loads(printed[printed.index("\n{\n") :])["gate"]
    assert gate["verdict"] == "withheld"
    assert _reasons(gate) == ({"zero_evidence": 3}, {"zero_evidence": 3})


def _lme_build(row, written: int, *, built: bool = True, segments: int = 4):
    """`row` as the first row of its item, the one that carries the build."""
    row.built, row.memories_written, row.build_segments = built, written, segments
    return row


def _lme_arms(written: list[int], **build) -> list[longmemeval.ItemResult]:
    """Two arms over one ingest per question, every answer CORRECT. The first
    arm's rows carry the builds, as the first row of an item does."""
    labels = ["CORRECT"] * len(written)
    first = [_lme_build(r, w, **build) for r, w in zip(_lme_arm("a", labels), written, strict=True)]
    return first + _lme_arm("b", labels)


def test_longmemeval_build_that_wrote_no_memory_is_a_broken_run_in_every_arm():
    # q0 was ingested in this run and its build wrote nothing: both arms
    # answered it from an empty namespace. Read as an ordinary answer, it stays
    # in both denominators.
    report = longmemeval.arm_summary(_lme_arms([0] + [9] * 19))
    gate = report[1]["gate"]
    # One in twenty is at the limit: published over the usable items.
    assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 19, 1)
    assert _reasons(gate) == ({"zero_evidence": 1}, {"zero_evidence": 1})
    # The baseline reads its own usable items too.
    assert [r["judge"] for r in report] == ["19/19 (100.0%)", "19/19 (100.0%)"]
    assert "reasons={'zero_evidence': 1}" in "\n".join(longmemeval.arm_table(report))
    # Two in twenty are above it.
    report = longmemeval.arm_summary(_lme_arms([0, 0] + [9] * 18))
    assert report[1]["gate"]["verdict"] == "withheld"
    assert _reasons(report[1]["gate"]) == ({"zero_evidence": 2}, {"zero_evidence": 2})
    assert [r["judge"] for r in report] == ["withheld", "withheld"]


def test_longmemeval_reused_namespace_or_empty_haystack_is_no_receipt():
    # A --reuse-csv namespace was built by an earlier run; a haystack with no
    # turn made no extraction call and had no evidence to write.
    for build in ({"built": False}, {"segments": 0}):
        gate = longmemeval.arm_summary(_lme_arms([0] * 20, **build))[1]["gate"]
        assert (gate["verdict"], gate["n"], gate["excluded"]) == ("unresolved", 20, 0)
        assert _reasons(gate) == ({}, {})


def test_longmemeval_receipt_order_is_item_error_then_zero_evidence_then_judge_error():
    rows = _lme_arms([0, 0] + [9] * 18)
    rows[0].judge_rationale = "item error: 503"  # q0, first arm
    rows[21].judge_rationale = "judge error: 503"  # q1, second arm
    limit = argparse.Namespace(gate_failure_limit=0.2)
    gate = longmemeval.arm_summary(rows, gate_args=limit)[1]["gate"]
    # One reason per item and arm.
    assert (gate["n"], gate["excluded"]) == (18, 2)
    assert _reasons(gate) == ({"item_error": 1, "zero_evidence": 1}, {"zero_evidence": 2})


def test_longmemeval_build_row_marks_every_k_and_arm_of_its_question():
    rows = []
    for arm in ("a", "b"):
        for k in (5, 10):
            rows.extend(_lme_arm(arm, ["CORRECT"] * 20))
            for row in rows[-20:]:
                row.sweep_k = k
    # The build rides the first row of an item: its first arm at its first k.
    for i, row in enumerate(rows[:20]):
        _lme_build(row, 0 if i == 0 else 9)
    gate = longmemeval.arm_summary(rows)[1]["gate"]
    assert (gate["n"], gate["excluded"]) == (38, 2)
    assert _reasons(gate) == ({"zero_evidence": 2}, {"zero_evidence": 2})


async def _lme_item_rows(monkeypatch, *, written: int, haystack=None, reused=False, repeats=1):
    """The rows of question q19 under two ask arms, against a fake server whose
    every ingest call writes `written` memories; every answer is judged CORRECT."""

    async def post(client, url, body, token=""):
        if url.endswith("/v1/memory.set_from_messages"):
            return {"written": [{"memory_key": f"k{i}"} for i in range(written)]}
        return {"results": [], "answer": "x"}

    async def registered(post, **kwargs):
        return True

    async def judged(*args, **kwargs):
        return "CORRECT", ""

    monkeypatch.setattr(longmemeval, "_post", post)
    monkeypatch.setattr(longmemeval, "_llm_judge", judged)
    monkeypatch.setattr(longmemeval, "register_bench_namespace", registered)
    monkeypatch.setattr(longmemeval, "remember_bench_namespace", lambda org, namespace: None)
    monkeypatch.setattr(longmemeval, "_REUSE_NAMESPACES", {"q19": "lme-earlier"} if reused else {})
    session = [{"role": "user", "content": "Ada moved to Lisbon"}]
    item = {
        "question_id": "q19",
        "question_type": "multi",
        "question": "Where does Ada live?",
        "answer": "Lisbon",
        "haystack_sessions": [session, session] if haystack is None else haystack,
    }
    return await longmemeval._run_one_item(
        None,
        "http://x",
        item,
        5,
        asyncio.Semaphore(1),
        judge_model="judge",
        judge_api_key="key",
        answerer="loom-ask",
        ask_arms=[{"label": "a"}, {"label": "b"}],
        repeats=repeats,
    )


async def test_longmemeval_first_row_of_an_item_says_whether_this_run_built_it(
    monkeypatch, tmp_path
):
    # Two sessions, two memories each, on the item's first row; folding three
    # repeats keeps the build row's fields.
    built = await _lme_item_rows(monkeypatch, written=2, repeats=3)
    assert [(r.arm, r.built, r.memories_written) for r in built] == [
        ("a", True, 4),
        ("b", False, 0),
    ]
    assert built[0].repeat_labels == "CORRECT|CORRECT|CORRECT"
    starved = await _lme_item_rows(monkeypatch, written=0)
    assert [(r.built, r.memories_written, r.build_segments) for r in starved] == [
        (True, 0, 2),
        (False, 0, 0),
    ]
    empty = await _lme_item_rows(monkeypatch, written=0, haystack=[[], []])
    assert (empty[0].built, empty[0].memories_written, empty[0].build_segments) == (True, 0, 0)
    # A --reuse-csv namespace is answered with no ingest: not built here.
    reused = await _lme_item_rows(monkeypatch, written=2, reused=True)
    assert [(r.built, r.memories_written, r.namespace) for r in reused] == [
        (False, 0, "lme-earlier")
    ] * 2
    # The CSV cell is `1` on the build row of an item this run built.
    path = tmp_path / "rows.csv"
    longmemeval._write_csv(path, built + reused)
    with path.open(newline="") as f:
        assert [r["built"] for r in csv.DictReader(f)] == ["1", "", "", ""]
    # The rows the harness makes are the receipts the arm comparison reads.
    healthy = _lme_arms([9] * 19)
    gate = longmemeval.arm_summary(healthy + starved)[1]["gate"]
    assert (gate["n"], gate["excluded"]) == (19, 1)
    assert _reasons(gate) == ({"zero_evidence": 1}, {"zero_evidence": 1})
    for usable in (built, empty, reused):
        gate = longmemeval.arm_summary(healthy + usable)[1]["gate"]
        assert (gate["n"], gate["excluded"]) == (20, 0) and _reasons(gate) == ({}, {})
