"""bench/_gate.py — the accuracy gate every judged bench reads: majority
labels, per-item flip rate, run health and the withheld verdict, the paired
clustered bootstrap over majority labels, the pass|fail|unresolved verdict,
the few-cluster sign-flip confirmation, the score gate for fractional items,
the judge TPR/FPR correction, the judged-set size under a judge's J, and the
evaluation-read defaults."""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any, get_args

import pytest

from bench._gate import (
    ASK_MEASUREMENT_FIELDS,
    DEFAULT_BAND_PP,
    DEFAULT_FAILURE_LIMIT,
    FEW_CLUSTERS,
    SEARCH_MEASUREMENT_FIELDS,
    VERDICTS,
    WORST_FIRST,
    GateResult,
    JudgeCalibration,
    JudgeFloorError,
    RunHealth,
    ScoreGateResult,
    Verdict,
    WithheldResult,
    add_gate_arguments,
    agreement,
    band_from_null,
    flip_rate,
    gate_from_args,
    identical_share,
    is_unstable,
    judged_set_size,
    labels_by_key,
    majority_label,
    mean_labels,
    measurement_fields,
    normalize_label,
    paired_gate,
    paired_score_gate,
    parse_calibration,
    printed_lines,
    verdict_for,
    worst,
)
from bench.bootstrap import paired_bootstrap, t_interval

# ------------------------------------------------------------------ labels


def test_majority_is_conservative_on_ties_and_outvotes_errors() -> None:
    assert majority_label(["CORRECT", "CORRECT", "WRONG"]) == "CORRECT"
    assert majority_label(["CORRECT", "WRONG"]) == "WRONG"  # tie → WRONG
    assert majority_label(["CORRECT", "ERROR", "ERROR"]) == "CORRECT"
    assert majority_label(["ERROR", "ERROR"]) == "ERROR"
    assert majority_label([]) == "WRONG"
    # other benches' vocabularies fold into the same vote
    assert majority_label(["correct", "wrong", "correct"]) == "CORRECT"
    assert majority_label([True, False, False]) == "WRONG"  # type: ignore[list-item]
    assert majority_label(["abstained", "correct"]) == "WRONG"


def test_missing_result_withholds_without_headline() -> None:
    result = paired_gate({"one": ["CORRECT"], "two": ["WRONG"]}, {"one": ["CORRECT"]})
    assert result.verdict == "withheld"
    assert result.as_dict()["excluded"] == 1
    assert "delta_pp" not in result.as_dict()


def test_failed_ingest_withholds_and_reports_count() -> None:
    labels = {"one": ["CORRECT"], "two": ["WRONG"]}
    result = paired_gate(labels, labels, broken_b={"two": "failed_ingest"}, failure_limit=0.1)
    assert result.verdict == "withheld"
    assert result.as_dict()["health_b"]["broken"] == 1
    assert result.as_dict()["health_b"]["reasons"] == {"failed_ingest": 1}


def test_healthy_pair_reports_excluded_count() -> None:
    labels = {"one": ["CORRECT"], "two": ["WRONG"]}
    result = paired_gate(labels, labels)
    assert result.verdict == "unresolved"
    assert result.as_dict()["excluded"] == 0
    assert "excluded=0" in "\n".join(result.lines())


def test_normalize_label_covers_bench_vocabularies() -> None:
    assert normalize_label("correct") == "CORRECT"
    assert normalize_label("abstained") == "WRONG"
    assert normalize_label(True) == "CORRECT"
    assert normalize_label("") == "ERROR"
    assert normalize_label("banana") == "ERROR"


def test_flip_rate_counts_only_repeated_items() -> None:
    assert flip_rate([["CORRECT"], ["WRONG"]]) is None  # single trials: nothing to flip
    lists = [
        ["CORRECT", "CORRECT", "CORRECT"],
        ["CORRECT", "WRONG", "CORRECT"],
        ["WRONG", "WRONG", "ERROR"],  # judged runs agree; the error is not a flip
        ["CORRECT", "WRONG"],
    ]
    assert flip_rate(lists) == 0.5
    assert is_unstable(["CORRECT", "WRONG"]) and not is_unstable(["WRONG", "ERROR", "WRONG"])
    assert agreement(["CORRECT", "WRONG", "CORRECT"]) == 0.667
    assert agreement([]) == 1.0


def test_identical_share_is_the_retrieval_pin() -> None:
    assert identical_share(["k1 | k2", "k1 | k2", "k1 | k2"]) == 1.0
    assert identical_share(["k1 | k2", "k2 | k1", "k1 | k2"]) == 0.667
    assert identical_share([]) == 1.0


# ------------------------------------------------------------------ verdicts


def test_verdict_pass_fail_and_the_two_unresolved_reasons() -> None:
    assert verdict_for(3.0, 1.0, 5.0, band_pp=4.0)[0] == "pass"
    assert verdict_for(-3.0, -5.0, -1.0, band_pp=4.0)[0] == "fail"
    # A band a null pair measured sorts an unresolved delta: 2.5 is not the default.
    v, reason = verdict_for(-1.18, -3.6, 1.2, band_pp=2.5)
    assert v == "unresolved" and "noise floor" in reason  # the noise-floor gate, inside the band
    v, reason = verdict_for(6.0, -1.0, 13.0, band_pp=2.5)
    assert v == "unresolved" and "under-powered" in reason
    # a non-inferiority threshold: the arm may be up to 0.5 pp worse
    assert verdict_for(-0.2, -0.4, 0.1, band_pp=4.0, min_delta_pp=-0.5)[0] == "pass"


def test_every_verdict_a_gate_gives_is_in_the_vocabulary() -> None:
    assert set(VERDICTS) == {"pass", "fail", "unresolved", "withheld"}
    assert VERDICTS == get_args(Verdict)
    given = {
        verdict_for(3.0, 1.0, 5.0, band_pp=4.0)[0],
        verdict_for(-3.0, -5.0, -1.0, band_pp=4.0)[0],
        verdict_for(0.0, -1.0, 1.0, band_pp=4.0)[0],
        verdict_for(0.0, -1.0, 1.0, band_pp=2.5)[0],
    }
    assert given == {"pass", "fail", "unresolved"}
    health = RunHealth(expected=0, unfinished=0, broken=0, reasons={})
    assert WithheldResult(0, health, health, 0.05, "no items").verdict in VERDICTS


def test_the_worst_of_several_verdicts_follows_the_verdict_order() -> None:
    assert sorted(WORST_FIRST) == sorted(VERDICTS)
    assert worst(["pass", "unresolved", "fail"]) == "fail"
    assert worst(["fail", "withheld"]) == "withheld"
    assert worst([]) == "pass"
    with pytest.raises(ValueError, match="not a verdict"):
        worst(["advisory"])


def test_an_unresolved_reason_prints_the_tested_distance() -> None:
    # The band is compared with the distance from the threshold, 1.50 points
    # here. A reason that prints |delta| = 2.50 names a number that was not
    # tested, and "the noise floor" under a band no null pair of this run
    # measured says that more items cannot resolve the run.
    v, reason = verdict_for(-2.50, -5.0, -0.5, band_pp=DEFAULT_BAND_PP, min_delta_pp=-4.0)
    assert v == "unresolved"
    assert reason == (
        "interval straddles -4.00; delta -2.50 is 1.50 pp from it, and the null band was not "
        "measured for this run (default ±4.0 pp) — raise n, or measure the band"
    )
    # The default sorts nothing on either side of it: 10 points from the threshold.
    far = verdict_for(6.0, -5.0, 17.0, band_pp=DEFAULT_BAND_PP, min_delta_pp=-4.0)[1]
    assert "delta +6.00 is 10.00 pp from it" in far and "not measured for this run" in far
    # The same interval gives the same verdict: only an unresolved reason reads the band.
    for band in (DEFAULT_BAND_PP, 1.0):
        assert verdict_for(-2.50, -3.9, -0.5, band_pp=band, min_delta_pp=-4.0) == (
            "pass",
            "lower bound -3.90 clears -4.00",
        )
        assert verdict_for(-6.0, -8.0, -4.1, band_pp=band, min_delta_pp=-4.0) == (
            "fail",
            "upper bound -4.10 is below -4.00",
        )


def test_a_measured_band_is_named_as_measured() -> None:
    inside = verdict_for(-2.50, -5.0, -0.5, band_pp=2.0, min_delta_pp=-4.0)
    assert inside == (
        "unresolved",
        "interval straddles -4.00; delta -2.50 is 1.50 pp from it, inside the measured ±2.0 pp "
        "null band — the noise floor, not a null result",
    )
    # 1.50 points is outside a band of 1.0.
    outside = verdict_for(-2.50, -5.0, -0.5, band_pp=1.0, min_delta_pp=-4.0)
    assert outside == (
        "unresolved",
        "interval straddles -4.00; delta -2.50 is 1.50 pp from it, outside the measured ±1.0 pp "
        "null band — under-powered; raise n",
    )
    # The gate carries the band a run passed into the reason its record quotes.
    labels = {f"q{i}": ["CORRECT"] for i in range(20)}
    gate = paired_gate(labels, labels, band_pp=2.5)
    assert "+0.00 is 0.00 pp from it, inside the measured ±2.5 pp null band" in gate.reason


def _labels(n: int, acc: float, seed: int) -> dict[str, list[str]]:
    rng = random.Random(seed)
    return {f"q{i}": ["CORRECT" if rng.random() < acc else "WRONG"] for i in range(n)}


def test_paired_gate_is_paired_and_reads_pass_on_a_real_gain() -> None:
    a = _labels(300, 0.7, seed=1)
    b = {k: (["CORRECT"] if i % 5 == 0 else v) for i, (k, v) in enumerate(a.items())}
    g = paired_gate(a, b, clusters={k: f"c{i % 3}" for i, k in enumerate(a)})
    assert g.n == 300 and g.clusters == 3 and g.losses == 0 and g.wins > 0
    assert g.delta_pp > 0 and g.lb_pp > 0 and g.verdict == "pass"
    assert g.accuracy_b > g.accuracy_a
    assert g.flip_rate_a is None and g.flip_rate_b is None  # single trials


def test_paired_gate_same_labels_is_a_zero_delta_unresolved_inside_the_band() -> None:
    a = _labels(200, 0.75, seed=2)
    g = paired_gate(a, dict(a))
    assert g.delta_pp == 0.0 and g.lb_pp == 0.0 and g.ub_pp == 0.0
    assert g.wins == g.losses == 0 and g.ties == 200
    # No band was passed: the default is not this pair's measured noise.
    assert g.verdict == "unresolved" and "not measured for this run" in g.reason
    assert "noise floor" not in g.reason


def test_paired_gate_votes_over_repeats_and_reports_flip_rates() -> None:
    # Arm A: single trials. Arm B: three repeats where a minority run flips
    # 40% of items; the majority keeps B identical to A → zero delta, but
    # the flip rate is visible beside it.
    rng = random.Random(3)
    a = _labels(100, 0.6, seed=3)
    b: dict[str, list[str]] = {}
    for k, (lb,) in a.items():
        other = "WRONG" if lb == "CORRECT" else "CORRECT"
        b[k] = [lb, other, lb] if rng.random() < 0.4 else [lb, lb, lb]
    g = paired_gate(a, b)
    assert g.repeats_a == 1 and g.repeats_b == 3
    assert g.delta_pp == 0.0 and g.ties == 100
    assert g.flip_rate_a is None and g.flip_rate_b is not None and 0.3 < g.flip_rate_b < 0.5
    assert g.discordance == 0.0
    lines = "\n".join(g.lines())
    assert "VERDICT UNRESOLVED" in lines and "flip rate" in lines and "discordance" in lines
    # the stable-only reading excludes the items whose repeats disagreed
    assert g.n_unstable == round(100 * g.flip_rate_b) and g.stable is not None
    assert g.stable["n"] == 100 - g.n_unstable and g.stable["n_unstable"] == 0
    assert "stable items only" in lines


def test_paired_gate_drops_items_whose_majority_errored() -> None:
    a = {"q1": ["CORRECT"], "q2": ["ERROR", "ERROR"], "q3": ["WRONG"]}
    b = {"q1": ["CORRECT"], "q2": ["CORRECT"], "q3": ["CORRECT"]}
    g = paired_gate(a, b, failure_limit=0.5)
    assert g.n == 2 and g.wins == 1 and g.ties == 1
    assert g.excluded == 1 and g.health_a.reasons == {"all_repeats_errored": 1}


def test_an_item_only_one_arm_holds_withholds_at_any_limit() -> None:
    a = {"q1": ["CORRECT"], "q2": ["ERROR", "ERROR"], "q3": ["WRONG"]}
    b = {"q1": ["CORRECT"], "q2": ["CORRECT"], "q3": ["CORRECT"], "q9": ["CORRECT"]}
    g = paired_gate(a, b, failure_limit=1.0)
    assert g.verdict == "withheld"
    assert g.excluded == 2


@pytest.mark.parametrize("limit, verdict", [(0.25, "unresolved"), (0.249, "withheld")])
def test_failure_limit_boundary_and_symmetric_exclusion(limit, verdict) -> None:
    a = {str(i): ["CORRECT"] for i in range(4)}
    b = {**a, "0": ["WRONG"]}
    result = paired_gate(a, b, broken_b={"0": "failed_ingest"}, failure_limit=limit)
    assert result.verdict == verdict
    assert result.excluded == 1
    if verdict != "withheld":
        assert result.n == 3 and result.delta_pp == 0


@pytest.mark.parametrize("labels", [[], [""], ["ERROR", "ERROR"]])
def test_unusable_labels_withhold_at_the_default_limit(labels) -> None:
    result = paired_gate({"q": ["CORRECT"]}, {"q": labels})
    assert result.verdict == "withheld"
    assert "accuracy_a" not in result.as_dict()
    assert not any("delta" in line for line in result.lines())


def test_expected_item_missing_from_both_arms_withholds() -> None:
    result = paired_gate({"q": ["WRONG"]}, {"q": ["WRONG"]}, expected=["q", "missing"])
    assert result.verdict == "withheld"
    assert result.health_a.unfinished == result.health_b.unfinished == 1


def test_zero_evaluated_evidence_withholds() -> None:
    labels = {"q": ["CORRECT"], "healthy": ["CORRECT"]}
    result = paired_gate(labels, labels, broken_a={"q": "zero_evidence"}, failure_limit=0.25)
    assert result.verdict == "withheld"
    assert result.health_a.reasons == {"zero_evidence": 1}


@pytest.mark.parametrize("limit", [-0.1, 1.1, float("nan"), float("inf")])
def test_invalid_failure_limit_is_rejected(limit) -> None:
    with pytest.raises(ValueError, match="failure_limit"):
        paired_gate({}, {}, failure_limit=limit)


def test_judged_repeats_still_outvote_errors() -> None:
    result = paired_gate({"q": ["CORRECT", "ERROR"]}, {"q": ["CORRECT"]})
    assert result.verdict == "unresolved" and result.excluded == 0


def test_withheld_result_cannot_supply_a_null_band() -> None:
    with pytest.raises(ValueError, match="withheld"):
        band_from_null(paired_gate({}, {}))


def test_cli_zero_limit_is_not_treated_as_unset() -> None:
    parser = argparse.ArgumentParser()
    add_gate_arguments(parser)
    args = parser.parse_args(["--gate-failure-limit", "0"])
    result = gate_from_args(args, {"q": ["CORRECT"]}, {"q": ["CORRECT"]})
    assert result.failure_limit == 0


@pytest.mark.parametrize("broken_count, verdict", [(1, "unresolved"), (2, "withheld")])
@pytest.mark.parametrize("arm", ["a", "b"])
def test_default_failure_limit_allows_five_percent_but_not_more(broken_count, verdict, arm):
    labels = {str(i): ["CORRECT"] for i in range(20)}
    broken = {str(i): "failed_ingest" for i in range(broken_count)}
    result = paired_gate(labels, labels, **{f"broken_{arm}": broken})
    assert result.failure_limit == DEFAULT_FAILURE_LIMIT == 0.05
    assert result.verdict == verdict and result.excluded == broken_count
    if verdict != "withheld":
        assert result.n == 19 and result.accuracy_a == result.accuracy_b == 1.0


def test_default_is_used_by_cli_and_namespace_callers() -> None:
    parser = argparse.ArgumentParser()
    add_gate_arguments(parser)
    for args in (parser.parse_args([]), argparse.Namespace()):
        labels = {str(i): ["CORRECT"] for i in range(20)}
        result = gate_from_args(args, labels, labels, broken_b={"0": "failed_ingest"})
        assert result.failure_limit == 0.05 and result.verdict == "unresolved"


@pytest.mark.parametrize("limit", [DEFAULT_FAILURE_LIMIT, 1.0])
def test_small_unfinished_share_always_withholds(limit) -> None:
    labels = {str(i): ["CORRECT"] for i in range(100)}
    result = paired_gate(labels, {k: v for k, v in labels.items() if k != "0"}, failure_limit=limit)
    assert result.verdict == "withheld" and result.reason == "an arm has unfinished items"
    # The item is unfinished, not broken: the share the limit applies to is 0.
    assert (result.health_b.unfinished, result.health_b.broken) == (1, 0)
    assert result.health_b.broken_share == 0
    assert result.excluded == 1 and result.health_b.reasons == {"no_output": 1}


def test_an_unfinished_item_is_not_counted_in_the_broken_share() -> None:
    labels = {str(i): ["CORRECT"] for i in range(20)}
    missing = {k: v for k, v in labels.items() if k != "0"}
    result = paired_gate(labels, missing, broken_b={"1": "failed_ingest"})
    assert result.verdict == "withheld" and result.excluded == 2
    # One item of twenty has a receipt: the printed share is the one the limit reads.
    assert result.lines()[2] == (
        "  B: expected=20 unfinished=1 broken=1 share=0.0500 "
        "reasons={'no_output': 1, 'failed_ingest': 1}"
    )
    health = result.as_dict()["health_b"]
    assert (health["unfinished"], health["broken"], health["broken_share"]) == (1, 1, 0.05)


def test_symmetric_exclusion_can_exceed_the_per_arm_limit() -> None:
    labels = {str(i): ["CORRECT"] for i in range(20)}
    result = paired_gate(
        labels, labels, broken_a={"0": "failed_ingest"}, broken_b={"1": "failed_ingest"}
    )
    assert result.verdict == "unresolved" and result.n == 18
    assert result.excluded == 2
    assert result.health_a.broken_share == result.health_b.broken_share == 0.05


def test_stable_only_result_keeps_the_requested_failure_limit() -> None:
    labels = {"q": ["CORRECT", "WRONG"], "stable": ["CORRECT"]}
    result = paired_gate(labels, labels, failure_limit=0.02)
    assert result.stable["failure_limit"] == 0.02


def test_same_broken_item_in_both_arms_is_excluded_once() -> None:
    labels = {"q": ["WRONG"], "ok": ["CORRECT"]}
    result = paired_gate(
        labels,
        labels,
        broken_a={"q": "failed_ingest"},
        broken_b={"q": "failed_ingest"},
        failure_limit=0.5,
    )
    assert result.excluded == 1 and result.n == 1
    assert result.health_a.broken == result.health_b.broken == 1


def test_a_receipt_without_labels_is_broken_and_no_labels_without_a_receipt_is_unfinished() -> None:
    labels = {str(i): ["CORRECT"] for i in range(20)}
    missing = {k: v for k, v in labels.items() if k != "0"}
    # The harness left the errored item out of arm B and named why it has no label.
    broken = paired_gate(labels, missing, broken_b={"0": "request_error"})
    assert broken.verdict == "unresolved" and (broken.n, broken.excluded) == (19, 1)
    assert broken.health_b.unfinished == 0
    assert broken.health_b.reasons == {"request_error": 1}
    # The same gap with no receipt: nothing says the item ran.
    unfinished = paired_gate(labels, missing)
    assert unfinished.verdict == "withheld" and unfinished.health_b.unfinished == 1
    assert unfinished.health_b.reasons == {"no_output": 1}
    # A receipt names the failure of an item that also carries a label.
    labelled = paired_gate(labels, {**labels, "0": ["WRONG"]}, broken_b={"0": "request_error"})
    assert labelled.health_b == broken.health_b and labelled.n == 19


def test_run_health_prints_whatever_the_flag_and_the_verdict_block_under_gate() -> None:
    labels = {str(i): ["CORRECT"] for i in range(20)}
    published = paired_gate(labels, {**labels, "1": ["WRONG"]}, broken_b={"0": "failed_ingest"})
    quiet = printed_lines(published, argparse.Namespace(gate=False))
    # The excluded count stands beside every report; the statistics do not.
    assert quiet == published.health_lines() and "excluded=1" in quiet[0]
    assert not any("VERDICT" in line or "delta" in line for line in quiet)
    assert printed_lines(published, argparse.Namespace()) == quiet
    assert printed_lines(published, None) == quiet
    full = printed_lines(published, argparse.Namespace(gate=True))
    assert full == published.lines() and full[: len(quiet)] == quiet
    assert "VERDICT UNRESOLVED" in full[-1]
    # A withheld pair says so with or without the flag.
    withheld = paired_gate(labels, {})
    for args in (argparse.Namespace(gate=False), argparse.Namespace(gate=True), None):
        assert printed_lines(withheld, args) == withheld.lines()
    assert "VERDICT WITHHELD" in withheld.lines()[-1]


def test_gate_names_the_items_of_the_validated_pair() -> None:
    labels = {str(i): ["CORRECT"] for i in range(20)}
    result = paired_gate(
        labels, {**labels, "7": ["ERROR"]}, expected=list(labels), broken_a={"3": "failed_ingest"}
    )
    assert result.excluded == 2 and result.n == 18
    assert result.keys == tuple(k for k in labels if k not in ("3", "7"))
    # The record carries the count; the keys are for the harness's own report.
    assert "keys" not in result.as_dict()
    assert not hasattr(paired_gate(labels, {}), "keys")


def test_majority_voting_narrows_the_null_band_on_synthetic_reader_noise() -> None:
    """The mechanism the gate rests on: a reader that flips each label with
    probability p per trial gives a same-config pair a band that shrinks
    under a 3-trial majority (per-item flip ≈ 3p² − 2p³ < p)."""
    rng = random.Random(4)
    truth = {f"q{i}": rng.random() < 0.7 for i in range(400)}
    p = 0.085  # the measured single-trial flip rate

    def trial(seed: int, reps: int) -> dict[str, list[str]]:
        r = random.Random(seed)
        out: dict[str, list[str]] = {}
        for k, t in truth.items():
            labels = []
            for _ in range(reps):
                flipped = r.random() < p
                labels.append("CORRECT" if (t != flipped) else "WRONG")
            out[k] = labels
        return out

    g1 = paired_gate(trial(10, 1), trial(11, 1), resamples=2000)
    g3 = paired_gate(trial(12, 3), trial(13, 3), resamples=2000)
    assert band_from_null(g3) < band_from_null(g1)
    # between-arm discordance of the label: single-trial ≈ 2p(1−p) ≈ 15.6%,
    # 3-trial majority ≈ 2q(1−q) with q = 3p² − 2p³ ≈ 2% → ≈ 4%
    assert g1.discordance is not None and g3.discordance is not None
    assert g3.discordance < g1.discordance / 2
    # within-run disagreement is the other reading: 1 − (1−p)³ − p³ ≈ 23%
    assert g3.flip_rate_a is not None and 0.15 < g3.flip_rate_a < 0.32
    assert g1.flip_rate_a is None
    assert g1.verdict == "unresolved" and g3.verdict == "unresolved"


def test_stable_only_pair_removes_coin_flip_items() -> None:
    """An item whose per-trial label is a fair coin stays discordant under any
    vote; the stable-only pair drops it and reports the rest."""
    a = {f"q{i}": ["CORRECT"] * 3 for i in range(50)}
    b = {f"q{i}": ["CORRECT"] * 3 for i in range(50)}
    a["q0"], b["q0"] = ["CORRECT", "WRONG", "CORRECT"], ["WRONG", "CORRECT", "WRONG"]
    a["q1"], b["q1"] = ["WRONG", "WRONG", "WRONG"], ["CORRECT", "CORRECT", "CORRECT"]  # a real move
    g = paired_gate(a, b)
    assert g.discordance == round(2 / 50, 4) and g.n_unstable == 1
    assert (
        g.stable is not None and g.stable["n"] == 49 and g.stable["discordance"] == round(1 / 49, 4)
    )
    assert g.stable["wins"] == 1 and g.stable["losses"] == 0


def test_a_pair_whose_items_are_all_unstable_has_a_withheld_stable_block_and_no_line() -> None:
    g = paired_gate({"q": ["CORRECT", "WRONG"]}, {"q": ["CORRECT", "CORRECT"]})
    assert (g.n, g.n_unstable) == (1, 1)
    # The stable-only pair has no item left, so it holds no number to print.
    assert g.stable is not None and g.stable["verdict"] == "withheld"
    assert not {"n", "delta_pp", "lb_pp"} & set(g.stable)
    lines = "\n".join(g.lines())
    assert "stable items only" not in lines and "VERDICT" in lines


# ------------------------------------------------------------------ calibration


def test_judge_calibration_de_attenuates_by_youden_and_widens() -> None:
    cal = JudgeCalibration(tpr=0.9, fpr=0.1, n_pos=100, n_neg=100)
    assert cal.youden == pytest.approx(0.8)
    assert cal.correct_accuracy(0.74) == pytest.approx(0.8)
    d, lo, hi = cal.correct_delta(2.0, 0.5, 3.5)
    assert d == pytest.approx(2.5)
    assert hi - lo > 3.5 - 0.5  # the interval carries the calibration variance
    assert lo < d < hi
    # a perfect judge changes nothing but the (tiny) variance term
    perfect = JudgeCalibration(tpr=1.0, fpr=0.0, n_pos=100, n_neg=100)
    assert perfect.correct_delta(2.0, 0.5, 3.5) == pytest.approx((2.0, 0.5, 3.5))
    # a judge with no information leaves the inputs alone
    useless = JudgeCalibration(tpr=0.5, fpr=0.5, n_pos=10, n_neg=10)
    assert useless.correct_delta(2.0, 0.5, 3.5) == (2.0, 0.5, 3.5)


def test_paired_gate_with_calibration_can_turn_a_pass_unresolved() -> None:
    a = _labels(300, 0.7, seed=5)
    b = {k: (["CORRECT"] if i % 6 == 0 else v) for i, (k, v) in enumerate(a.items())}
    plain = paired_gate(a, b)
    weak = paired_gate(a, b, calibration=JudgeCalibration(0.75, 0.25, 20, 20))
    assert plain.verdict == "pass"
    assert weak.calibration is not None and weak.calibration["delta_pp"] > plain.delta_pp
    assert weak.calibration["lb_pp"] < plain.lb_pp
    assert weak.reason.startswith("judge-calibrated")


def test_parse_calibration_inline_and_file(tmp_path) -> None:
    assert parse_calibration("") is None
    c = parse_calibration("0.98,0.03,100,100")
    assert c is not None and (c.tpr, c.fpr, c.n_pos, c.n_neg) == (0.98, 0.03, 100, 100)
    f = tmp_path / "cal.json"
    f.write_text('{"tpr": 1.0, "fpr": 0.01, "n_pos": 100, "n_neg": 100, "judge_model": "j"}')
    c2 = parse_calibration(str(f))
    assert c2 is not None and c2.judge_model == "j" and c2.youden == pytest.approx(0.99)
    with pytest.raises(ValueError):
        parse_calibration("0.9,0.1")


# ------------------------------------------------------------------ CLI glue


def test_add_gate_arguments_and_gate_from_args() -> None:
    p = argparse.ArgumentParser()
    add_gate_arguments(p)
    args = p.parse_args(
        ["--repeats", "3", "--gate", "--gate-band", "2.5", "--gate-min-delta", "-0.5"]
    )
    assert args.repeats == 3 and args.gate and args.gate_band == 2.5 and not args.credit
    a = _labels(120, 0.7, seed=6)
    g = gate_from_args(args, a, dict(a))
    assert g.band_pp == 2.5 and g.min_delta_pp == -0.5 and g.verdict == "pass"
    # a bench with its own --repeats help text keeps it
    q = argparse.ArgumentParser()
    q.add_argument("--repeats", type=int, default=1)
    add_gate_arguments(q, repeats=False)
    assert q.parse_args([]).gate_band == DEFAULT_BAND_PP
    # a command that regrades saved answers reads no memory and asks nothing again
    r = argparse.ArgumentParser()
    add_gate_arguments(r, repeats=False, credit=False)
    assert {"gate", "gate_failure_limit"} <= set(vars(r.parse_args([])))
    assert not {"credit", "repeats"} & set(vars(r.parse_args([])))


def test_labels_by_key_reads_repeat_cells_else_the_label() -> None:
    rows = [
        {
            "sample_id": "c",
            "question_index": "1",
            "label": "CORRECT",
            "repeat_labels": "CORRECT|WRONG|CORRECT",
        },
        {"sample_id": "c", "question_index": "2", "label": "WRONG", "repeat_labels": ""},
    ]
    out = labels_by_key(rows, key=("sample_id", "question_index"))
    assert out[("c", "1")] == ["CORRECT", "WRONG", "CORRECT"] and out[("c", "2")] == ["WRONG"]
    assert labels_by_key(rows, key="question_index")["2"] == ["WRONG"]


def test_measurement_fields_are_the_evaluation_read_unless_credit() -> None:
    assert measurement_fields("search") == SEARCH_MEASUREMENT_FIELDS == {"auto_touch": False}
    assert measurement_fields("memory.ask") == ASK_MEASUREMENT_FIELDS == {"reinforce": False}
    assert measurement_fields("search", credit=True) == {}
    assert measurement_fields("ask", credit=True) == {}
    assert measurement_fields("other") == {}
    # an arm's own override merged after the defaults wins
    assert {**measurement_fields("ask"), **{"reinforce": True}} == {"reinforce": True}


def test_verdict_reads_the_unrounded_interval_and_records_the_resampling(monkeypatch) -> None:
    """An upper bound of -0.004 pp is below zero: rounding it to -0.00 first would
    have read the interval as straddling the threshold."""
    import bench._gate as g
    from bench.bootstrap import BootResult

    monkeypatch.setattr(
        g,
        "paired_bootstrap",
        lambda deltas, cl, resamples, seed: BootResult(
            len(deltas), len(deltas), -5e-5, -6e-5, -4e-5, 0, len(deltas) - 1, 1, resamples
        ),
    )
    a = {f"q{i}": ["CORRECT"] for i in range(10)}
    b = {**a, "q0": ["WRONG"]}
    r = g.paired_gate(a, b, resamples=500, seed=11)
    assert r.verdict == "fail" and r.ub_pp == -0.0
    assert r.resamples == 500 and r.seed == 11
    assert r.as_dict()["seed"] == 11


# ------------------------------------------------------------------ few clusters


Labels = dict[str, list[str]]
Scores = dict[str, list[float | None]]


def _clustered_gain(
    clusters: int, wins_per_cluster: int, size: int = 20
) -> tuple[Labels, Labels, dict[str, str]]:
    """`clusters` clusters of `size` items, every other one WRONG in arm A; arm
    B gets `wins_per_cluster` of those right in each cluster, so every cluster
    gains the same."""
    a: Labels = {}
    b: Labels = {}
    cl: dict[str, str] = {}
    for c in range(clusters):
        for i in range(size):
            key = f"c{c}q{i}"
            wrong = i % 2 == 0
            a[key] = ["WRONG" if wrong else "CORRECT"]
            b[key] = ["CORRECT"] if wrong and i < 2 * wins_per_cluster else a[key]
            cl[key] = f"c{c}"
    return a, b, cl


def test_few_clusters_unconfirmed_pass_is_unresolved() -> None:
    # Five clusters that each gain: every bootstrap resample gains, so the
    # bootstrap passes, but the smallest exact sign-flip p over 5 is 1/32.
    a, b, cl = _clustered_gain(5, 3)
    assert paired_gate(a, b, clusters=cl).verdict == "pass"
    g = paired_gate(a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert g.verdict == "unresolved"
    assert g.reason == "few clusters (G=5): sign-flip p=0.0312 does not confirm the pass"
    assert g.small_sample is not None
    assert (g.small_sample["side"], g.small_sample["p"], g.small_sample["confirms"]) == (
        "greater",
        1 / 32,
        False,
    )
    # A fail is checked from the other side.
    lost = paired_gate(b, a, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert lost.reason == "few clusters (G=5): sign-flip p=0.0312 does not confirm the fail"
    assert lost.small_sample is not None and lost.small_sample["side"] == "less"
    # An unresolved verdict has nothing to confirm; its t interval is still recorded.
    same = paired_gate(a, dict(a), clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert same.verdict == "unresolved" and same.small_sample is not None
    assert same.small_sample["p"] is None and same.small_sample["t_lb"] == 0.0
    assert "no pass or fail for a sign-flip test to confirm" in "\n".join(same.lines())


def test_few_clusters_confirmed_pass_stays() -> None:
    a, b, cl = _clustered_gain(8, 3)
    plain = paired_gate(a, b, clusters=cl)
    g = paired_gate(a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert g.verdict == plain.verdict == "pass" and g.reason == plain.reason
    assert g.small_sample is not None
    assert (g.small_sample["p"], g.small_sample["confirms"]) == (1 / 256, True)
    # From FEW_CLUSTERS up the bootstrap carries the verdict alone.
    a, b, cl = _clustered_gain(FEW_CLUSTERS, 3, size=4)
    many = paired_gate(a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert many.clusters == FEW_CLUSTERS and many.small_sample is None
    assert "small_sample" not in many.as_dict()


def _chat_scores(means: list[float], questions: int = 4) -> tuple[Scores, Scores, dict[str, str]]:
    """A score gate's input: per chat, `questions` items that arm B scores
    higher than arm A by the chat's mean delta."""
    a: Scores = {}
    b: Scores = {}
    chats: dict[str, str] = {}
    for c, mean in enumerate(means):
        for q in range(questions):
            key = f"chat{c}:{q}"
            a[key], b[key], chats[key] = [0.5], [0.5 + mean], f"chat{c}"
    return a, b, chats


def test_g35_pass_needs_sign_flip_confirmation() -> None:
    # 35 chats (BEAM 500K) spread evenly from -13.5 to +20.5 pp around +3.5 pp:
    # the percentile bootstrap's lower bound clears 0, and with 35 clusters it
    # is too narrow to trust. The sign-flip test, sampled past 16 clusters,
    # does not confirm, and the t(34) interval straddles 0 as well.
    spread = [0.035 + 0.01 * (i - 17) for i in range(35)]
    a, b, cl = _chat_scores(spread)
    assert paired_score_gate(a, b, clusters=cl).verdict == "pass"
    g = paired_score_gate(a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert g.verdict == "unresolved" and g.reason.startswith("few clusters (G=35): sign-flip p=")
    s = g.small_sample
    assert s is not None and s["clusters"] == 35 and 0.025 <= s["p"] < 0.05
    assert s["t_lb"] < 0 < g.lb_pp
    assert "| t(34) 95% CI [" in "\n".join(g.lines())
    # Every chat gains (+0.1 to +6.9 pp): confirmed, p at the sampling floor.
    steady = [0.035 + 0.002 * (i - 17) for i in range(35)]
    a, b, cl = _chat_scores(steady)
    ok = paired_score_gate(a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert ok.verdict == "pass" and ok.small_sample is not None
    assert ok.small_sample["p"] == 1 / 20_001 and ok.small_sample["confirms"] is True


def test_small_sample_t_interval() -> None:
    a, b, cl = _chat_scores([0.01, 0.03, -0.02, 0.04, 0.02, 0.0])
    g = paired_score_gate(a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    lo, hi = t_interval([0.01, 0.03, -0.02, 0.04, 0.02, 0.0])
    assert g.small_sample is not None
    assert (g.small_sample["t_lb"], g.small_sample["t_ub"]) == (
        round(100 * lo, 2),
        round(100 * hi, 2),
    )
    line = next(x for x in g.lines() if x.startswith("  few clusters"))
    assert line.endswith(f"| t(5) 95% CI [{100 * lo:+.2f}, {100 * hi:+.2f}]")
    # One cluster has no spread to read a t interval from.
    one = paired_score_gate(
        {"q": [0.2]}, {"q": [0.9]}, clusters={"q": "only"}, confirm_few_clusters=2
    )
    assert one.small_sample is not None and one.small_sample["t_lb"] is None
    assert "no t interval from one cluster" in one.lines()[-2]


def test_confirm_default_off_keeps_verdict() -> None:
    a, b, cl = _clustered_gain(5, 3)
    score_a, score_b, chats = _chat_scores([0.05] * 5)
    for g in (
        paired_gate(a, b, clusters=cl),
        gate_from_args(argparse.Namespace(), a, b, clusters=cl),
        paired_score_gate(score_a, score_b, clusters=chats),
    ):
        assert g.verdict == "pass" and g.small_sample is None
        assert "small_sample" not in g.as_dict()
        assert not any("few clusters" in line for line in g.lines())
    on = gate_from_args(argparse.Namespace(), a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    assert on.verdict == "unresolved"


def test_small_sample_in_as_dict() -> None:
    a, b, cl = _clustered_gain(5, 3)
    g = paired_gate(a, b, clusters=cl, confirm_few_clusters=FEW_CLUSTERS)
    record = g.as_dict()
    # Every cluster gains 3 of 20 items: +15 pp with no spread between clusters.
    assert record["small_sample"] == {
        "clusters": 5,
        "side": "greater",
        "p": 1 / 32,
        "confirms": False,
        "t_lb": 15.0,
        "t_ub": 15.0,
    }
    # Appended after the fields every harness already parses; nothing renamed.
    keys = list(record)
    assert keys[keys.index("seed") + 1] == "small_sample"
    assert g.lines()[-2] == (
        "  few clusters (G=5): sign-flip p=0.0312 does not confirm the pass "
        "| t(4) 95% CI [+15.00, +15.00]"
    )


def test_few_clusters_sign_flip_reads_the_calibrated_threshold() -> None:
    # Each cluster gains 1.5 pp observed; a judge with J = 0.5 makes that 3 pp,
    # which clears a +2 pp threshold. The observed means are tested against
    # 2 pp × J = 1 pp, so the sign-flip confirms the calibrated pass.
    a, b, cl = _clustered_gain(8, 3, size=200)
    cal = JudgeCalibration(tpr=0.75, fpr=0.25, n_pos=10_000, n_neg=10_000)
    g = paired_gate(
        a, b, clusters=cl, min_delta_pp=2.0, calibration=cal, confirm_few_clusters=FEW_CLUSTERS
    )
    assert g.delta_pp == 1.5 and g.calibration is not None and g.calibration["lb_pp"] > 2.0
    assert g.verdict == "pass" and g.small_sample is not None
    assert g.small_sample["p"] == 1 / 256


# ------------------------------------------------------------------ fractional scores


def test_score_gate_mean_delta_and_interval() -> None:
    a = {"q1": [0.5, 0.7], "q2": [0.2], "q3": [1.0, None], "q4": [0.0, 0.5]}
    b = {"q1": [0.8, 0.6], "q2": [0.4], "q3": [0.75], "q4": [None, 0.5]}
    cl = {"q1": "x", "q2": "x", "q3": "y", "q4": "y"}
    g = paired_score_gate(a, b, clusters=cl, resamples=500)
    assert isinstance(g, ScoreGateResult)
    # Item values: A 0.6, 0.2, 1.0, 0.25; B 0.7, 0.4, 0.75, 0.5.
    deltas = [0.1, 0.2, -0.25, 0.25]
    boot = paired_bootstrap(deltas, ["x", "x", "y", "y"], resamples=500, seed=7)
    assert (g.accuracy_a, g.accuracy_b) == (0.5125, 0.5875)
    assert g.delta_pp == round(100 * boot.mean, 2) == 7.5
    assert (g.lb_pp, g.ub_pp) == (round(100 * boot.lb, 2), round(100 * boot.ub, 2))
    assert (g.wins, g.ties, g.losses) == (3, 0, 1) and g.clusters == 2
    assert (g.repeats_a, g.repeats_b) == (2, 2) and g.keys == ("q1", "q2", "q3", "q4")
    assert g.flip_rate_a is None and g.flip_rate_b is None and g.calibration is None
    assert g.stable is None and g.n_unstable == 0 and g.discordance is None
    assert "(mean scores)" in g.lines()[3] and "discordance -" in g.lines()[5]
    assert g.as_dict()["verdict"] == g.verdict


def test_score_gate_counts_none_as_broken() -> None:
    a = {f"q{i}": [0.6] for i in range(20)}
    b = {**a, "q0": [None, None], "q1": [None, 0.9]}
    g = paired_score_gate(a, b)
    # q0 has no judged score: a broken run of B, out of both arms. q1 keeps 0.9.
    assert g.verdict != "withheld" and (g.n, g.excluded) == (19, 1)
    assert g.health_b.broken == 1 and g.health_b.reasons == {"all_repeats_errored": 1}
    assert g.accuracy_b == round((0.6 * 18 + 0.9) / 19, 4)
    # A receipt marks an item broken whatever its scores.
    receipted = paired_score_gate(a, a, broken_a={"q3": "request_error"})
    assert receipted.health_a.reasons == {"request_error": 1} and receipted.n == 19


def test_score_gate_withholds_on_failure_limit() -> None:
    a = {f"q{i}": [0.6] for i in range(20)}
    over = paired_score_gate(a, {**a, "q0": [None], "q1": [None]})
    assert isinstance(over, WithheldResult)
    assert over.reason == "an arm's broken-run share exceeds the failure limit"
    assert paired_score_gate(a, {**a, "q0": [None], "q1": [None]}, failure_limit=0.1).n == 18
    unfinished = paired_score_gate(a, {k: v for k, v in a.items() if k != "q0"})
    assert unfinished.verdict == "withheld" and unfinished.reason == "an arm has unfinished items"
    empty = paired_score_gate(a, {**a, "q0": []})
    assert empty.verdict == "withheld" and empty.health_b.unfinished == 1
    assert paired_score_gate({}, {}).verdict == "withheld"


def test_mean_labels() -> None:
    assert mean_labels(["CORRECT", "WRONG", "CORRECT"]) == pytest.approx(2 / 3)
    assert mean_labels(["correct", "ERROR", "abstained"]) == 0.5
    assert mean_labels([True, True]) == 1.0  # type: ignore[list-item]
    assert mean_labels(["ERROR", ""]) is None
    assert mean_labels([]) is None
    # LongMemEval's mean over repeats: the score gate over each item's share.
    a = {"q1": ["CORRECT", "WRONG", "CORRECT"], "q2": ["WRONG"] * 3}
    b = {"q1": ["CORRECT"] * 3, "q2": ["CORRECT", "WRONG", "ERROR"]}
    g = paired_score_gate(
        {k: [mean_labels(v)] for k, v in a.items()}, {k: [mean_labels(v)] for k, v in b.items()}
    )
    assert (g.accuracy_a, g.accuracy_b) == (round(1 / 3, 4), 0.75)


# ------------------------------------------------------------------ the record harnesses parse

# `fixtures/gate_record_golden.json` holds `as_dict()` and `lines()` of the gates
# below as the harnesses wrote them before the few-cluster rule and the score
# gate existed. Regenerate with `python -m tests.unit.test_bench_gate --capture`
# ONLY when a record field or a printed line changes on purpose.
GOLDEN = Path(__file__).parent / "fixtures" / "gate_record_golden.json"


def _golden_gates() -> list[tuple[str, GateResult | WithheldResult]]:
    """One gate per shape a harness records: clustered (few clusters, the case
    the new rule reads), repeats with unstable items and a judge calibration, a
    broken item under a measured band, a withheld pair, and the CLI path."""
    a = _labels(60, 0.6, seed=21)
    b = {k: (["CORRECT"] if i % 2 == 0 else v) for i, (k, v) in enumerate(a.items())}
    clusters = {k: f"c{i // 10}" for i, k in enumerate(a)}
    rng = random.Random(22)
    a3 = {k: [v[0], v[0], v[0] if rng.random() < 0.8 else "ERROR"] for k, v in a.items()}
    b3 = {k: [v[0], "WRONG" if rng.random() < 0.2 else v[0], v[0]] for k, v in b.items()}
    parser = argparse.ArgumentParser()
    add_gate_arguments(parser)
    args = parser.parse_args(["--gate", "--gate-band", "2.5", "--gate-min-delta", "-3"])
    return [
        ("clustered_pass", paired_gate(a, b, clusters=clusters, resamples=2000)),
        (
            "repeats_unstable_calibrated",
            paired_gate(
                a3,
                b3,
                clusters=clusters,
                calibration=JudgeCalibration(0.9, 0.1, 50, 50, "judge"),
                resamples=2000,
                seed=3,
            ),
        ),
        (
            "broken_item_measured_band",
            paired_gate(
                a,
                {**b, "q1": ["WRONG"]},
                broken_b={"q1": "failed_ingest"},
                band_pp=2.5,
                min_delta_pp=-3.0,
                failure_limit=0.1,
                resamples=2000,
            ),
        ),
        ("withheld_unfinished", paired_gate(a, {k: v for k, v in b.items() if k != "q0"})),
        ("from_args", gate_from_args(args, a, b, clusters=clusters, expected=list(a))),
    ]


def _golden_rows() -> list[dict[str, Any]]:
    return [{"name": n, "record": g.as_dict(), "lines": g.lines()} for n, g in _golden_gates()]


def _capture() -> None:
    rows = _golden_rows()
    GOLDEN.write_text(json.dumps(rows, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {len(rows)} gate records to {GOLDEN}")


# ------------------------------------------------------------------ verdict vocabulary


@pytest.mark.parametrize(
    "j, margin_pp, size",
    [(1.0, 7, 250), (1.0, 5, 490), (0.8, 7, 391), (0.6, 7, 695), (0.7, 2, 6250), (1.0, 1.4, 6250)],
)
def test_judged_set_size_is_exact(j: float, margin_pp: float, size: int) -> None:
    # In binary floats 0.7² and 1.4² are not exact, and the ceiling lands one question high.
    assert judged_set_size(j, margin_pp) == size


def test_judged_set_size_refuses_a_weak_judge_and_a_bad_margin() -> None:
    with pytest.raises(JudgeFloorError, match="below the 0.6 floor"):
        judged_set_size(0.59, 7)
    for j, margin_pp in ((1.0, 0), (1.0, -7), (1.1, 7)):
        with pytest.raises(ValueError) as caught:
            judged_set_size(j, margin_pp)
        assert not isinstance(caught.value, JudgeFloorError)


def test_verdict_for_gives_only_verdict_members() -> None:
    members = set(get_args(Verdict))
    seen = set()
    for lb in (-6.0, -2.0, 0.5, 3.0):
        for width in (0.5, 4.0, 9.0):
            for band in (DEFAULT_BAND_PP, 1.0, 8.0):
                for threshold in (-5.0, 0.0, 2.0):
                    verdict, _ = verdict_for(
                        lb + width / 2, lb, lb + width, band_pp=band, min_delta_pp=threshold
                    )
                    seen.add(verdict)
    assert seen <= members and seen == {"pass", "fail", "unresolved"}


def test_withheld_result_keeps_its_record() -> None:
    health = RunHealth(expected=4, unfinished=1, broken=0, reasons={})
    result = WithheldResult(1, health, health, 0.05, "an arm has unfinished items")
    assert result.verdict == "withheld"
    one = {"expected": 4, "unfinished": 1, "broken": 0, "reasons": {}, "broken_share": 0.0}
    assert result.as_dict() == {
        "excluded": 1,
        "health_a": one,
        "health_b": one,
        "failure_limit": 0.05,
        "reason": "an arm has unfinished items",
        "verdict": "withheld",
    }


def test_existing_gate_records_and_lines_are_byte_identical() -> None:
    golden = {r["name"]: r for r in json.loads(GOLDEN.read_text())}
    rows = _golden_rows()
    assert [r["name"] for r in rows] == list(golden)
    for r in rows:
        g = golden[r["name"]]
        # Key order is part of the bytes a harness writes.
        assert json.dumps(r["record"]) == json.dumps(g["record"]), f"{r['name']}: record changed"
        assert r["lines"] == g["lines"], f"{r['name']}: printed lines changed"


if __name__ == "__main__":
    if "--capture" in sys.argv:
        _capture()
