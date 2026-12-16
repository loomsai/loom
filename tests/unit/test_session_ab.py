"""bench/session_ab.py — the customer-side cost-per-session gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bench"))
import session_ab


def _rows(on_costs, off_costs, agent="pr-analyst"):
    rows = []
    for i, (a, b) in enumerate(zip(on_costs, off_costs, strict=True)):
        rows.append(
            {
                "agent": agent,
                "arm": "on",
                "item": f"PR-{i}",
                "cost_usd": a,
                "duration_s": 100 * a,
                "findings": 5,
            }
        )
        rows.append(
            {
                "agent": agent,
                "arm": "off",
                "item": f"PR-{i}",
                "cost_usd": b,
                "duration_s": 100 * b,
                "findings": 6,
            }
        )
    return rows


def test_paired_deltas_are_relative_per_item() -> None:
    d = session_ab.paired_deltas(_rows([1.1, 2.2], [1.0, 2.0]), "cost_usd")
    assert [round(x, 3) for x in d] == [0.1, 0.1]


def test_report_flags_the_analyst_case(capsys) -> None:
    # +63% with the index on, findings unchanged: the gate must fail loudly.
    rows = _rows([1.63, 3.26, 0.815, 2.445], [1.0, 2.0, 0.5, 1.5])
    rc = session_ab.report(rows, agent="pr-analyst", min_pairs=4, max_cost_delta=0.10)
    out = capsys.readouterr().out
    assert rc == 1 and "MORE EXPENSIVE" in out and "GATE FAILED" in out


def test_report_neutral_within_noise(capsys) -> None:
    rows = _rows([1.05, 1.9, 0.52, 1.6], [1.0, 2.0, 0.5, 1.5])
    rc = session_ab.report(rows, min_pairs=4, max_cost_delta=0.10)
    out = capsys.readouterr().out
    assert rc == 0 and "NEUTRAL" in out


def test_report_needs_both_arms() -> None:
    assert session_ab.report([{"arm": "on", "cost_usd": 1.0}]) == 2


# Per-series metrics: the Harbor corrections study's ledger.


def _series(repository, repeat, arm, *, total, metric="repeat_corrections", task1=5):
    """One series of 8 tasks: `task1` on task 1, which the series value skips, and
    `total` on task 2, so the series value from task 2 on is `total` (a null
    `total` makes every later task null)."""
    rest = None if total is None else 0
    rows = []
    for index in range(1, 9):
        value = task1 if index == 1 else (total if index == 2 else rest)
        rows.append(
            {
                "arm": arm,
                "repository": repository,
                "repeat": repeat,
                "series_id": f"{repository}:{arm}:r{repeat}",
                "session_index": index,
                metric: value,
            }
        )
    return rows


def _pairs(reductions, *, baseline=3.0, arm="session-memory", repositories=("flask",)):
    """A ledger whose pairs have these reductions (baseline − arm), split evenly
    over the repositories, each pair one repeat."""
    rows = []
    per_repository = len(reductions) // len(repositories)
    for i, reduction in enumerate(reductions):
        repository = repositories[i // per_repository]
        repeat = i % per_repository
        rows += _series(repository, repeat, "no-loom", total=baseline)
        rows += _series(repository, repeat, arm, total=baseline - reduction)
    return rows


def test_metric_report_series_sum_from_index_2(capsys) -> None:
    rows = []
    for repeat in range(4):
        rows += _series("flask", repeat, "no-loom", total=3, task1=0)
        rows += _series("flask", repeat, "session-memory", total=1, task1=9)
    values = session_ab.series_values(
        rows, "repeat_corrections", arms=("session-memory", "no-loom")
    )
    assert values[("flask", 0)] == {"no-loom": 3.0, "session-memory": 1.0}
    assert session_ab.metric_report(rows, metric="repeat_corrections", baseline="no-loom") == 0
    out = capsys.readouterr().out
    assert "session-memory vs no-loom: 4 pairs" in out
    assert "mean per series: session-memory 1.00 | no-loom 3.00" in out


def test_normalized_gain_ratio_of_sums(capsys) -> None:
    # Reductions 1 of 1 and 0 of 9, and a zero-baseline pair kept: a ratio of sums
    # reads 1/10, where a mean of per-pair ratios would read 0.5.
    rows = _series("flask", 0, "no-loom", total=1) + _series("flask", 0, "both", total=0)
    rows += _series("flask", 1, "no-loom", total=9) + _series("flask", 1, "both", total=9)
    rows += _series("flask", 2, "no-loom", total=0) + _series("flask", 2, "both", total=0)
    session_ab.metric_report(rows, metric="repeat_corrections", baseline="no-loom")
    out = capsys.readouterr().out
    assert "both vs no-loom: 3 pairs" in out
    assert "normalized gain Σ(no-loom − both) / Σ no-loom: 0.10" in out


def test_metric_verdict_needs_sign_flip(capsys) -> None:
    # 10 pairs, 3 against the arm: the gain's bound clears 0, the sign-flip does not.
    rows = _pairs([2, 2, 2, 2, -1, 2, 2, 2, -1, -1], repositories=("flask", "django"))
    verdict = session_ab.metric_verdicts(rows, metric="repeat_corrections", baseline="no-loom")[
        "session-memory"
    ]
    assert verdict.gain is not None and verdict.gain.lb > 0
    assert verdict.text == "unresolved: sign-flip p=0.0352 ≥ 0.025"
    assert verdict.pairs == 10 and verdict.withheld == 0
    # 9 of 10 equal reductions: confirmed, with the t interval beside it.
    rows = _pairs([2] * 9 + [0], repositories=("flask", "django"))
    verdict = session_ab.metric_verdicts(rows, metric="repeat_corrections", baseline="no-loom")[
        "session-memory"
    ]
    assert verdict.text == "reduces" and verdict.sign_flip_p is not None
    assert verdict.sign_flip_p < 0.025
    assert verdict.repository_means == {"django": 1.6, "flask": 2.0}
    session_ab.metric_report(rows, metric="repeat_corrections", baseline="no-loom")
    out = capsys.readouterr().out
    assert (
        "verdict: reduces | sign-flip p=0.00195 | t [1.35, 2.25] | django 1.60, flask 2.00" in out
    )


def test_metric_verdict_single_repository_g5_unresolved() -> None:
    # One repository at 5 repeats: every pair favours the arm, and the smallest
    # exact one-sided p over 5 pairs is 1/32, above 0.025.
    rows = _pairs([2] * 5)
    verdict = session_ab.metric_verdicts(rows, metric="repeat_corrections", baseline="no-loom")[
        "session-memory"
    ]
    assert verdict.sign_flip_p == 1 / 32
    assert verdict.text == "unresolved: sign-flip p=0.0312 ≥ 0.025"


def test_metric_verdict_attrition_sensitivity() -> None:
    rows = _pairs([2] * 6)
    # django's only kept repeat lost its session-memory series: at zero reduction
    # django's mean is 0, so the verdict holds only without the withheld pair.
    rows += _series("django", 0, "no-loom", total=3)
    # A pair whose baseline series is missing is out of both computations.
    rows += _series("flask", 9, "session-memory", total=0)
    verdict = session_ab.metric_verdicts(rows, metric="repeat_corrections", baseline="no-loom")[
        "session-memory"
    ]
    assert verdict.pairs == 6 and verdict.withheld == 1
    assert verdict.text == "unresolved: attrition (1 withheld)"
    assert verdict.withheld_at_zero is not None
    assert verdict.withheld_at_zero.pairs == 7
    assert verdict.withheld_at_zero.text == "unresolved: django mean reduction 0.00 ≤ 0"
    assert verdict.repository_means == {"flask": 2.0}


def test_metric_below_min_pairs_not_measured(capsys) -> None:
    rows = _pairs([2, 2, 2])
    verdict = session_ab.metric_verdicts(rows, metric="repeat_corrections", baseline="no-loom")[
        "session-memory"
    ]
    assert verdict.text == "not measured: G=3 < min_pairs"
    assert verdict.gain is None and verdict.t_interval is None
    assert verdict.below_min_effect is None
    session_ab.metric_report(rows, metric="repeat_corrections", baseline="no-loom")
    assert "verdict: not measured: G=3 < min_pairs" in capsys.readouterr().out


def test_mean_metric_drops_null_task_from_both_series(capsys) -> None:
    rows = []
    for arm, outcomes in (("no-loom", [1, 0, 1]), ("both", [1, 1, None])):
        for index, resolved in enumerate(outcomes, start=2):
            rows.append(
                {
                    "arm": arm,
                    "repository": "flask",
                    "repeat": 0,
                    "series_id": f"flask:{arm}:r0",
                    "session_index": index,
                    "resolved": resolved,
                }
            )
    values = session_ab.series_values(rows, "resolved", arms=("both", "no-loom"))
    # Task 4 is null in `both`: it leaves both series, so each mean covers tasks 2-3.
    assert values[("flask", 0)] == {"both": 1.0, "no-loom": 0.5}
    session_ab.metric_report(rows, metric="resolved", baseline="no-loom")
    assert "tasks left out for a null value: both 1 | no-loom 1" in capsys.readouterr().out


def test_metric_verdict_min_effect() -> None:
    def below(rows, min_effect=0.30):
        verdicts = session_ab.metric_verdicts(
            rows, metric="repeat_corrections", baseline="no-loom", min_effect=min_effect
        )
        return verdicts["session-memory"].below_min_effect

    small = _pairs([1] * 10, baseline=10)
    assert below(small) is True
    # With a withheld pair at zero the bounds stay below δ, so the claim holds.
    assert below(small + _series("flask", 20, "no-loom", total=10)) is True
    # The bootstrap's upper bound (0.225) is below δ, the t bound (0.31) is not.
    wide = _pairs([0, 0, 0, 3], baseline=10)
    verdict = session_ab.metric_verdicts(
        wide, metric="repeat_corrections", baseline="no-loom", min_effect=0.30
    )["session-memory"]
    assert verdict.gain is not None and verdict.gain.ub < 0.30
    assert verdict.below_min_effect is False
    assert below(small, min_effect=None) is None
    assert below(_pairs([0] * 4, baseline=0)) is None


def test_no_verdict_for_stale_and_initiated_turns(capsys) -> None:
    for metric in ("stale_rule_corrections", "old_rule_carried", "loom_initiated_turns"):
        rows = []
        for repeat in range(6):
            rows += _series("flask", repeat, "no-loom", total=1, metric=metric)
            rows += _series("flask", repeat, "session-memory", total=2, metric=metric)
        # A lost session-memory series: no attrition check runs without a verdict.
        rows += _series("flask", 6, "no-loom", total=1, metric=metric)
        assert session_ab.metric_report(rows, metric=metric, baseline="no-loom") == 0
        out = capsys.readouterr().out
        assert "normalized gain" in out and "verdict" not in out
        assert "withheld: session-memory 1 (left out) | no-loom 0 (left out)" in out
        with pytest.raises(ValueError, match=metric):
            session_ab.metric_verdicts(rows, metric=metric, baseline="no-loom")


def test_no_metric_keeps_cost_report(capsys, monkeypatch, tmp_path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    rows = _rows([1.05, 1.9, 0.52, 1.6], [1.0, 2.0, 0.5, 1.5])
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(sys, "argv", ["session_ab.py", str(ledger)])
    assert session_ab.main() == 0
    out = capsys.readouterr().out
    assert "paired cost delta" in out and "NEUTRAL" in out


def test_metric_cli_prints_verdict_and_refuses_duplicates(capsys, monkeypatch, tmp_path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    rows = _pairs([2] * 9 + [0], repositories=("flask", "django"))
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    argv = ["session_ab.py", str(ledger), "--metric", "repeat_corrections", "--baseline", "no-loom"]
    monkeypatch.setattr(sys, "argv", argv)
    assert session_ab.main() == 0
    out = capsys.readouterr().out
    assert "session-memory vs no-loom: 10 pairs" in out and "verdict: reduces" in out
    monkeypatch.setattr(sys, "argv", [*argv, "--min-pairs", "11"])
    assert session_ab.main() == 0
    assert "verdict: not measured: G=10 < min_pairs" in capsys.readouterr().out
    # The cost report's filters do not apply to a series ledger.
    monkeypatch.setattr(sys, "argv", [*argv, "--agent", "pr-analyst"])
    with pytest.raises(SystemExit) as refused:
        session_ab.main()
    assert refused.value.code == 2
    capsys.readouterr()
    ledger.write_text("".join(json.dumps(r) + "\n" for r in [*rows, rows[-1]]))
    monkeypatch.setattr(sys, "argv", argv)
    assert session_ab.main() == 2
    assert "duplicate rows for series" in capsys.readouterr().err


def test_metric_refuses_unknown_metric_and_baseline(capsys) -> None:
    rows = _pairs([2] * 4)
    assert session_ab.metric_report(rows, metric="repeat_correction", baseline="no-loom") == 2
    assert capsys.readouterr().err == "repeat_correction: no row holds this field\n"
    assert session_ab.metric_report(rows, metric="repeat_corrections", baseline="no_loom") == 2
    assert capsys.readouterr().err == "baseline no_loom: no rows\n"


def test_metric_refuses_duplicate_series_rows(capsys) -> None:
    rows = _pairs([2] * 4)
    # Two ledgers concatenated by hand hold the same repeat's task 8.
    rows += [r for r in _series("flask", 1, "no-loom", total=3) if r["session_index"] == 8]
    assert session_ab.duplicate_series_rows(rows) == [("flask:no-loom:r1", 8)]
    assert session_ab.metric_report(rows, metric="repeat_corrections", baseline="no-loom") == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        "duplicate rows for series flask:no-loom:r1 task 8: two ledgers hold the same repeat"
        in captured.err
    )


def test_metric_report_null_metric_not_measured(capsys) -> None:
    metric = "stale_rule_corrections"
    rows = []
    for repeat in range(4):
        rows += _series("flask", repeat, "no-loom", total=1, metric=metric)
        rows += _series("flask", repeat, "both", total=0, metric=metric)
        rows += _series("django", repeat, "no-loom", total=None, metric=metric, task1=None)
        rows += _series("django", repeat, "both", total=None, metric=metric, task1=None)
    assert session_ab.metric_report(rows, metric=metric, baseline="no-loom") == 0
    out = capsys.readouterr().out
    assert f"{metric}: not measured: no replacement pair qualified (django)" in out
    assert "both vs no-loom: 4 pairs" in out
    # Null everywhere: the line is the whole report.
    for row in rows:
        row[metric] = None
    assert session_ab.metric_report(rows, metric=metric, baseline="no-loom") == 0
    expected = f"{metric}: not measured: no replacement pair qualified (django, flask)\n"
    assert capsys.readouterr().out == expected
