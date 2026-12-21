"""bench/bootstrap.py — the paired, clustered bootstrap a ranking change
ships on, the small-sample readings beside it (sign-flip test, t intervals,
the two-sample bootstrap and its ratio), the bootstrap of any statistic of
clustered rows — and the code-intel bench's paired comparison arm built on it."""

from __future__ import annotations

import itertools
import math
import random
import statistics
from collections.abc import Sequence

import pytest

from bench.bootstrap import (
    bootstrap_statistic,
    cluster_means,
    cluster_of_path,
    paired_bootstrap,
    paired_ratio_bootstrap,
    paired_sign_flip,
    t975,
    t_interval,
    two_sample_cluster_bootstrap,
    two_sample_ratio_bootstrap,
    welch_df,
    welch_t_interval,
)
from bench.code_intel_qa import Question, Retrieval, compare_arms


def test_all_positive_deltas_have_a_positive_lower_bound() -> None:
    b = paired_bootstrap([0.2] * 20 + [0.4] * 10, resamples=2000)
    assert b.n == 30 and b.clusters == 30
    assert abs(b.mean - (0.2 * 20 + 0.4 * 10) / 30) < 1e-9
    assert b.lb > 0 and b.significant_gain and b.ub >= b.lb
    assert (b.wins, b.ties, b.losses) == (30, 0, 0)


def test_one_question_out_of_sixty_is_noise() -> None:
    # 59 ties and one win: the point estimate is +1.7pp, the bound spans zero
    b = paired_bootstrap([0.0] * 59 + [1.0], resamples=4000)
    assert abs(b.mean - 1 / 60) < 1e-9
    assert b.lb <= 0.0 < b.ub
    assert not b.significant_gain
    assert "+1.7pp" in b.line(unit="pp", scale=100.0)


def test_bootstrap_is_deterministic_under_seed_and_handles_empty() -> None:
    d = [0.1, -0.2, 0.3, 0.0, 0.05, -0.1]
    assert paired_bootstrap(d, seed=3) == paired_bootstrap(d, seed=3)
    e = paired_bootstrap([])
    assert e.n == 0 and e.lb == e.ub == 0.0


def test_clusters_widen_the_interval() -> None:
    # 40 items, 4 clusters that move together: fewer independent draws, wider bound
    deltas = [0.5] * 10 + [-0.5] * 10 + [0.5] * 10 + [-0.5] * 10
    flat = paired_bootstrap(deltas, resamples=3000)
    clustered = paired_bootstrap(deltas, [f"c{i // 10}" for i in range(40)], resamples=3000)
    assert clustered.clusters == 4 and flat.clusters == 40
    assert (clustered.ub - clustered.lb) > (flat.ub - flat.lb)


def test_cluster_of_path() -> None:
    assert cluster_of_path("src/Storages/MergeTree/MergeTreeData.cpp") == "src/Storages"
    assert cluster_of_path("src/Access") == "src/Access"
    assert cluster_of_path("README.md") == "README.md"
    assert cluster_of_path("") == "(none)"


def _q(qid: str, gold: str, qtype: str = "conceptual") -> Question:
    return Question(qid=qid, qtype=qtype, query="q", gold={"paths": [gold]})


def test_compare_arms_is_paired_and_skips_errors_and_non_conceptual() -> None:
    qs = [
        _q("a", "src/A/x.cpp"),
        _q("b", "src/A/y.cpp"),
        _q("c", "src/B/z.cpp"),
        _q("s", "src/S/s.cpp", qtype="symbol_def"),
        _q("e", "src/E/e.cpp"),
    ]
    arm_a = [
        (qs[0], Retrieval(paths=["src/other.cpp"])),  # miss
        (qs[1], Retrieval(paths=["src/A/y.cpp"])),  # hit
        (qs[2], Retrieval(paths=["src/B/z.cpp"])),  # hit
        (qs[3], Retrieval(paths=["src/S/s.cpp"])),  # symbol_def: ignored
        (qs[4], Retrieval(paths=[], error="timeout")),  # errored: skipped
    ]
    arm_b = [
        (qs[0], Retrieval(paths=["src/A/x.cpp"])),  # fixed: +1
        (qs[1], Retrieval(paths=["src/A/y.cpp"])),  # same
        (qs[2], Retrieval(paths=["src/nope.cpp"])),  # broken: -1
        (qs[3], Retrieval(paths=["src/S/s.cpp"])),
        (qs[4], Retrieval(paths=["src/E/e.cpp"])),
    ]
    cmp = compare_arms(arm_a, arm_b)
    assert cmp["n"] == 3
    assert abs(cmp["recall5_a"] - 2 / 3) < 1e-9 and abs(cmp["recall5_b"] - 2 / 3) < 1e-9
    assert cmp["moved"] == [("c", -1.0), ("a", 1.0)]
    b = cmp["boot"]
    assert (b.wins, b.ties, b.losses) == (1, 1, 1) and b.clusters == 2  # src/A, src/B
    assert b.lb < 0 < b.ub and abs(b.mean) < 1e-9
    # recall@10 and MRR ride along on the same pairs and clusters
    sec = cmp["secondary"]
    assert sec["recall@10"]["boot"].n == sec["mrr"]["boot"].n == 3
    assert abs(sec["recall@10"]["a"] - 2 / 3) < 1e-9 and abs(sec["recall@10"]["b"] - 2 / 3) < 1e-9
    assert abs(sec["mrr"]["a"] - 2 / 3) < 1e-9 and abs(sec["mrr"]["b"] - 2 / 3) < 1e-9


def test_a_ratio_bootstrap_resamples_whole_items_and_recomputes_each_ratio() -> None:
    b = [(2, 2), (0, 2), (2, 2), (2, 2)]
    alone = paired_ratio_bootstrap(b, resamples=500)
    assert (alone.mean, alone.n, alone.wins, alone.ties) == (0.75, 4, 3, 1)
    assert 0 <= alone.lb <= 0.75 <= alone.ub <= 1
    paired = paired_ratio_bootstrap(b, [(1, 2)] * 4, resamples=500)
    assert (paired.mean, paired.wins, paired.losses) == (0.25, 3, 1)
    with pytest.raises(ValueError):
        paired_ratio_bootstrap(b, [(1, 2)])
    with pytest.raises(ValueError):
        paired_ratio_bootstrap(b, clusters=["x"])


def test_clustering_the_ratio_bootstrap_widens_its_interval() -> None:
    # 40 items, 10 of them wrong: as 40 independent items, or 4 names of 10 notes each.
    b = [(0, 2) if i < 10 else (2, 2) for i in range(40)]
    alone = paired_ratio_bootstrap(b, resamples=1000)
    by_name = paired_ratio_bootstrap(b, clusters=[str(i // 10) for i in range(40)], resamples=1000)
    assert alone.mean == by_name.mean == 0.75
    assert (alone.clusters, by_name.clusters) == (40, 4)
    assert by_name.lb < alone.lb and by_name.ub - by_name.lb > 2 * (alone.ub - alone.lb)


# ------------------------------------------------------------------ few clusters


def _brute_force_sign_flip(values: list[float]) -> float:
    """Every sign vector, summed directly: the definition the fast path must match."""
    observed = sum(values)
    vectors = list(itertools.product((1, -1), repeat=len(values)))
    extreme = sum(
        1
        for signs in vectors
        if sum(s * v for s, v in zip(signs, values, strict=True)) >= observed - 1e-9
    )
    return extreme / len(vectors)


def test_sign_flip_exact_small_g() -> None:
    # Five clusters all on one side: only the observed vector is as extreme.
    assert paired_sign_flip([0.1, 0.2, 0.05, 0.3, 0.1]) == 1 / 32
    assert paired_sign_flip([0.1, 0.2, 0.05, 0.3, 0.1], side="less") == 1.0
    # Of 16 vectors, the observed one and the one flipping only -0.1 reach 0.8.
    assert paired_sign_flip([0.3, 0.2, -0.1, 0.4]) == 2 / 16
    assert paired_sign_flip([0.3, 0.2, -0.1, 0.4], side="less") == 15 / 16
    # A cluster at exactly zero ties under both of its signs.
    assert paired_sign_flip([0.1, 0.1, 0.0]) == 2 / 8
    rng = random.Random(1)
    for g in (1, 6, 10):
        values = [rng.gauss(0.05, 0.2) for _ in range(g)]
        assert paired_sign_flip(values) == pytest.approx(_brute_force_sign_flip(values))
    assert paired_sign_flip([]) == 1.0
    with pytest.raises(ValueError, match="side"):
        paired_sign_flip([0.1], side="two-sided")  # type: ignore[arg-type]


def test_sign_flip_monte_carlo_seeded() -> None:
    rng = random.Random(2)
    values = [rng.gauss(0.03, 0.1) for _ in range(20)]
    # Above 16 clusters the vectors are sampled: the same seed, the same p.
    p = paired_sign_flip(values, seed=5)
    assert p == paired_sign_flip(values, seed=5)
    assert p != paired_sign_flip(values, seed=6)
    # The sample estimates the exact p: all 2^20 subset sums, built by doubling.
    subset_sums = [0.0]
    for v in values:
        subset_sums += [s + v for s in subset_sums]
    exact = sum(1 for s in subset_sums if s <= 1e-9) / len(subset_sums)
    assert abs(p - exact) < 0.01
    # The observed vector is counted, so p never reads 0.
    assert paired_sign_flip([0.1] * 30, resamples=999) == 1 / 1000


def test_sign_flip_shift_applies_margin() -> None:
    gains = [0.01] * 6
    assert paired_sign_flip(gains) == 1 / 64
    # +1 pp everywhere does not show a gain of more than 2 pp ...
    assert paired_sign_flip(gains, shift=0.02) == 1.0
    # ... and -1 pp everywhere shows the arm is not 3 pp worse.
    assert paired_sign_flip([-0.01] * 6, shift=-0.03) == 1 / 64
    assert paired_sign_flip([-0.01] * 6, shift=-0.03, side="less") == 1.0


def test_cluster_means() -> None:
    deltas = [1.0, 0.0, 1.0, -1.0, 0.5]
    assert cluster_means(deltas, ["b", "a", "b", "c", "a"]) == [1.0, 0.25, -1.0]
    assert cluster_means([], []) == []
    with pytest.raises(ValueError, match="align"):
        cluster_means(deltas, ["a"])


def test_two_sample_cluster_bootstrap_resamples_within_each_sample() -> None:
    # Both samples name their clusters c0 and c1. A pooled draw would mix 1.0s
    # into B and 0.0s into A; drawn apart, every resample's difference is 1.0.
    apart = two_sample_cluster_bootstrap(
        [1.0] * 6, ["c0", "c0", "c0", "c1", "c1", "c1"], [0.0] * 4, ["c0", "c0", "c1", "c1"]
    )
    assert (apart.mean, apart.lb, apart.ub) == (1.0, 1.0, 1.0)
    assert (apart.n, apart.clusters, apart.wins, apart.ties, apart.losses) == (10, 4, 0, 0, 0)
    rng = random.Random(3)
    a = [rng.gauss(0.02, 0.1) for _ in range(140)]
    b = [rng.gauss(0.0, 0.1) for _ in range(80)]
    ca = [f"chat{i // 4}" for i in range(140)]
    cb = [f"chat{i // 4}" for i in range(80)]
    r = two_sample_cluster_bootstrap(a, ca, b, cb, resamples=2000, seed=7)
    assert r.mean == pytest.approx(sum(a) / len(a) - sum(b) / len(b))
    assert r.lb < r.mean < r.ub and (r.clusters, r.resamples) == (55, 2000)
    assert r == two_sample_cluster_bootstrap(a, ca, b, cb, resamples=2000, seed=7)
    assert r != two_sample_cluster_bootstrap(a, ca, b, cb, resamples=2000, seed=8)
    with pytest.raises(ValueError, match="both samples"):
        two_sample_cluster_bootstrap(a, ca, [], [])


def test_welch_t_interval() -> None:
    a, b = [1.0, 2.0, 3.0, 4.0], [2.0, 2.5, 3.0]
    # s_a²/G_a = (5/3)/4, s_b²/G_b = 0.25/3; Welch–Satterthwaite gives 4.08,
    # floored to 4.
    va, vb = (5 / 3) / 4, 0.25 / 3
    assert (va + vb) ** 2 / (va**2 / 3 + vb**2 / 2) == pytest.approx(4.0755, abs=1e-4)
    assert welch_df(a, b) == 4
    half = 2.7764 * math.sqrt(va + vb)
    assert welch_t_interval(a, b) == pytest.approx((-half, half))
    # A df above the table reads its last row; one below it reads df=1.
    rng = random.Random(4)
    big_a = [rng.gauss(0, 1) for _ in range(300)]
    big_b = [rng.gauss(0, 1) for _ in range(300)]
    assert welch_df(big_a, big_b) == 100
    lo, hi = welch_t_interval(big_a, big_b)
    se = math.sqrt(statistics.variance(big_a) / 300 + statistics.variance(big_b) / 300)
    assert (hi - lo) / 2 == pytest.approx(1.9840 * se)
    assert welch_df([0.0, 1.0], [5.0, 5.0]) == 1
    # Two constant samples have no spread: the interval is the difference itself.
    assert welch_t_interval([1.0, 1.0], [0.5, 0.5, 0.5]) == (0.5, 0.5)
    with pytest.raises(ValueError):
        welch_t_interval([1.0], [1.0, 2.0])


def test_t_interval_of_cluster_means() -> None:
    means = [0.01, 0.03, -0.02, 0.04, 0.02, 0.0]
    mean = sum(means) / 6
    sd = math.sqrt(sum((m - mean) ** 2 for m in means) / 5)
    half = 2.5706 * sd / math.sqrt(6)  # t(0.975, 5)
    assert t_interval(means) == pytest.approx((mean - half, mean + half))
    with pytest.raises(ValueError, match="two cluster means"):
        t_interval([0.1])


def test_t_table_matches_the_t_distribution() -> None:
    """Each tabulated t(0.975, df) is the 97.5th percentile to its 4 places: the
    t CDF there, integrated from the density, is 0.975 within what rounding the
    quantile by 0.00005 moves it."""

    def density(x: float, df: int) -> float:
        log_c = math.lgamma((df + 1) / 2) - math.lgamma(df / 2) - 0.5 * math.log(df * math.pi)
        return math.exp(log_c) * (1 + x * x / df) ** (-(df + 1) / 2)

    def cdf(x: float, df: int, steps: int = 2000) -> float:
        h = x / steps  # Simpson's rule over [0, x]
        odd = sum(density((2 * i - 1) * h, df) for i in range(1, steps // 2 + 1))
        even = sum(density(2 * i * h, df) for i in range(1, steps // 2))
        return 0.5 + h / 3 * (density(0, df) + 4 * odd + 2 * even + density(x, df))

    for df in range(1, 101):
        q = t975(df)
        assert abs(cdf(q, df) - 0.975) <= density(q, df) * 0.00005, df
    assert (t975(0), t975(34), t975(250)) == (12.7062, 2.0322, 1.9840)


def test_a_statistic_that_is_the_mean_of_deltas_has_the_paired_bootstraps_bounds() -> None:
    rng = random.Random(3)
    deltas = [rng.gauss(0.05, 0.3) for _ in range(90)]
    clusters = [f"c{i // 3}" for i in range(90)]
    paired = paired_bootstrap(deltas, clusters, resamples=2000, seed=11)
    stat = bootstrap_statistic(deltas, statistics.fmean, clusters, resamples=2000, seed=11)
    assert (stat.n, stat.clusters, stat.resamples, stat.undefined) == (90, 30, 2000, 0)
    assert stat.value == pytest.approx(paired.mean)
    assert stat.lb == pytest.approx(paired.lb) and stat.ub == pytest.approx(paired.ub)
    again = bootstrap_statistic(deltas, statistics.fmean, clusters, resamples=2000, seed=11)
    assert again == stat


def _spend_per_pass(drawn: Sequence[tuple[float, int]]) -> float | None:
    """Spend over correct answers, as a cost-of-pass: undefined in a draw without one."""
    correct = sum(c for _, c in drawn)
    return sum(spend for spend, _ in drawn) / correct if correct else None


def test_a_statistic_undefined_in_too_many_resamples_raises() -> None:
    def rows(correct: int) -> list[tuple[float, int]]:
        return [(1.0, int(i < correct)) for i in range(10)]

    clusters = [str(i) for i in range(10)]
    # A draw of 10 clusters misses all 3 correct ones with chance 0.7^10, about 2.8%: over
    # the 1% allowed.
    with pytest.raises(ValueError, match=r"undefined in \d+ of 1000 resamples"):
        bootstrap_statistic(rows(3), _spend_per_pass, clusters, resamples=1000)
    # It misses all 4 with chance 0.6^10, about 0.6%: those draws are counted and left out.
    res = bootstrap_statistic(rows(4), _spend_per_pass, clusters, resamples=1000)
    assert 0 < res.undefined <= 10 and res.resamples == 1000 - res.undefined
    assert res.value == 2.5


def test_the_ratio_of_two_independent_means_is_bootstrapped_within_each_arm() -> None:
    rng = random.Random(5)
    a = [math.exp(rng.gauss(0.0, 0.4)) for _ in range(200)]
    b = [0.8 * x for x in a]
    res = two_sample_ratio_bootstrap(
        b, [f"b{i}" for i in range(200)], a, [f"a{i}" for i in range(200)], resamples=2000
    )
    assert abs(res.mean - 0.8) < 1e-12
    assert res.lb <= 0.8 <= res.ub < 1
    assert (res.n, res.clusters, res.wins, res.ties, res.losses) == (400, 400, 0, 0, 0)
    same = two_sample_ratio_bootstrap(
        b, [f"b{i}" for i in range(200)], a, [f"a{i}" for i in range(200)], resamples=2000
    )
    assert same == res

    names = [f"u{i}" for i in range(200)]
    equal = two_sample_ratio_bootstrap(a, names, a, names, resamples=2000)
    assert equal.mean == 1.0 and equal.lb < 1 <= equal.ub


def test_each_arm_of_the_ratio_is_drawn_from_itself_never_from_both() -> None:
    # One cluster name in both arms: drawing from the pooled set would mix 1s and 2s.
    res = two_sample_ratio_bootstrap([1.0] * 5, ["u"] * 5, [2.0] * 5, ["u"] * 5, resamples=500)
    assert res.lb == res.ub == res.mean == 0.5


@pytest.mark.parametrize(
    "b, a",
    [([], [1.0]), ([1.0], []), ([1.0, -1.0], [1.0, 1.0]), ([1.0], [math.nan]), ([1.0], [0.0, 0.0])],
    ids=["empty B", "empty A", "negative", "NaN", "all-zero A"],
)
def test_the_ratio_refuses_an_empty_arm_a_bad_value_and_a_zero_denominator(
    b: list[float], a: list[float]
) -> None:
    with pytest.raises(ValueError):
        two_sample_ratio_bootstrap(
            b, [str(i) for i in range(len(b))], a, [str(i) for i in range(len(a))], resamples=100
        )
