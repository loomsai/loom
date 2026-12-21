"""Paired, cluster-aware bootstrap for A/B deltas: the number a ranking
change ships on.

A point estimate on 60 questions moves by one question. What a gate needs is
the LOWER BOUND of the paired delta: resample the questions (or the clusters
they belong to; questions about the same mechanism are not independent draws),
recompute the mean delta each time, and read the 2.5th percentile. A gain ships
only when that bound clears zero.

Assumptions: the percentile interval of a nonparametric bootstrap, with whole
clusters resampled with replacement. It is honest when the clusters are many
and exchangeable; with a handful of clusters the interval is too narrow, so
read `clusters` beside the bound. The point estimate is the item mean, which is
what the resampled means average to.

For fewer clusters than a gate trusts the bootstrap with, two small-sample
readings over the per-cluster means: `paired_sign_flip`, an exact (or seeded
Monte Carlo) one-sided test under sign symmetry, and `t_interval`, the t(G − 1)
interval. `two_sample_cluster_bootstrap` and `welch_t_interval` compare two
independent samples that share no items, and `two_sample_ratio_bootstrap` takes the
ratio of their means. `bootstrap_statistic` resamples clusters of paired rows for a
statistic that is not a mean of deltas, such as a ratio of percentiles.

Pure Python, deterministic under `seed`, no numpy.
"""

from __future__ import annotations

import math
import random
import statistics
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

# t(0.975, df) for df = 1..100, at index df − 1: the quantile a two-sided 95%
# t interval reads. A table because bench/ runs without scipy; the values are
# the regularized incomplete beta function inverted, rounded to 4 places, and
# `test_t_table_matches_the_t_distribution` integrates the density to check
# each one. A df above 100 reads the df=100 entry: slightly wider than exact.
_T975 = (
    12.7062, 4.3027, 3.1824, 2.7764, 2.5706, 2.4469, 2.3646, 2.3060, 2.2622, 2.2281,
    2.2010, 2.1788, 2.1604, 2.1448, 2.1314, 2.1199, 2.1098, 2.1009, 2.0930, 2.0860,
    2.0796, 2.0739, 2.0687, 2.0639, 2.0595, 2.0555, 2.0518, 2.0484, 2.0452, 2.0423,
    2.0395, 2.0369, 2.0345, 2.0322, 2.0301, 2.0281, 2.0262, 2.0244, 2.0227, 2.0211,
    2.0195, 2.0181, 2.0167, 2.0154, 2.0141, 2.0129, 2.0117, 2.0106, 2.0096, 2.0086,
    2.0076, 2.0066, 2.0057, 2.0049, 2.0040, 2.0032, 2.0025, 2.0017, 2.0010, 2.0003,
    1.9996, 1.9990, 1.9983, 1.9977, 1.9971, 1.9966, 1.9960, 1.9955, 1.9949, 1.9944,
    1.9939, 1.9935, 1.9930, 1.9925, 1.9921, 1.9917, 1.9913, 1.9908, 1.9905, 1.9901,
    1.9897, 1.9893, 1.9890, 1.9886, 1.9883, 1.9879, 1.9876, 1.9873, 1.9870, 1.9867,
    1.9864, 1.9861, 1.9858, 1.9855, 1.9853, 1.9850, 1.9847, 1.9845, 1.9842, 1.9840,
)  # fmt: skip

# Up to this many clusters the sign-flip test enumerates every sign vector
# (2^16 = 65,536); above it, it samples them.
EXACT_SIGN_FLIP_MAX = 16

# Sums closer than this are a tie, as in `paired_bootstrap`'s `tie_eps`.
_TIE_EPS = 1e-9


@dataclass(frozen=True)
class BootResult:
    n: int
    clusters: int
    mean: float
    lb: float
    ub: float
    wins: int
    ties: int
    losses: int
    resamples: int

    @property
    def significant_gain(self) -> bool:
        return self.lb > 0

    def line(self, unit: str = "", scale: float = 1.0, digits: int = 1) -> str:
        f = f"{{:+.{digits}f}}"
        lo, hi = f.format(self.lb * scale), f.format(self.ub * scale)
        wtl = f"{self.wins}/{self.ties}/{self.losses}"
        return (
            f"paired delta {f.format(self.mean * scale)}{unit} "
            f"(95% bootstrap {lo}{unit} .. {hi}{unit}; "
            f"n={self.n}, clusters={self.clusters}, win/tie/loss {wtl})"
        )


def paired_bootstrap(
    deltas: Sequence[float],
    clusters: Sequence[str] | None = None,
    *,
    resamples: int = 10_000,
    seed: int = 7,
    alpha: float = 0.05,
    tie_eps: float = 1e-9,
) -> BootResult:
    """Bootstrap the mean of paired per-item deltas (B minus A).

    With `clusters`, whole clusters are resampled with replacement and every
    item in a drawn cluster contributes — the clustered bootstrap that keeps
    correlated questions from narrowing the interval. Without clusters each
    item is its own cluster."""
    n = len(deltas)
    if n == 0:
        return BootResult(0, 0, 0.0, 0.0, 0.0, 0, 0, 0, 0)
    keys = list(clusters) if clusters is not None else [str(i) for i in range(n)]
    sums, sizes = _cluster_totals(deltas, keys)
    mean = sum(deltas) / n
    wins = sum(1 for d in deltas if d > tie_eps)
    losses = sum(1 for d in deltas if d < -tie_eps)
    ties = n - wins - losses
    rng = random.Random(seed)
    means = sorted(_resampled_mean(sums, sizes, rng) for _ in range(max(1, resamples)))
    lb, ub = _percentile_bounds(means, alpha)
    return BootResult(
        n=n,
        clusters=len(sums),
        mean=mean,
        lb=lb,
        ub=ub,
        wins=wins,
        ties=ties,
        losses=losses,
        resamples=len(means),
    )


def paired_ratio_bootstrap(
    b: Sequence[tuple[float, float]],
    a: Sequence[tuple[float, float]] | None = None,
    clusters: Sequence[str] | None = None,
    *,
    resamples: int = 10_000,
    seed: int = 7,
    alpha: float = 0.05,
    tie_eps: float = 1e-9,
) -> BootResult:
    """Bootstrap a ratio of sums over items: B's, or B's minus A's on the same items.

    Each item is a (numerator, denominator) pair per arm, and each resample recomputes
    both ratios from its sums. A micro-averaged precision, recall or F1 is such a ratio,
    which a mean of per-item deltas is not. With `clusters`, whole clusters are resampled
    with replacement, as `paired_bootstrap` does; without, each item is its own cluster. A
    ratio over a zero denominator is 0. Wins, ties and losses compare each item's own two
    ratios."""
    n = len(b)
    pairs_a = list(a) if a is not None else [(0.0, 0.0)] * n
    if len(pairs_a) != n:
        raise ValueError("a and b must pair item by item")
    keys = list(clusters) if clusters is not None else [str(i) for i in range(n)]
    if len(keys) != n:
        raise ValueError("clusters must align with the items")
    if n == 0:
        return BootResult(0, 0, 0.0, 0.0, 0.0, 0, 0, 0, 0)
    groups: dict[str, list[int]] = defaultdict(list)
    for i, k in enumerate(keys):
        groups[k].append(i)
    members = list(groups.values())
    m = len(members)
    rng = random.Random(seed)

    def delta(items: Sequence[int]) -> float:
        bn = bd = an = ad = 0.0
        for i in items:
            bn, bd = bn + b[i][0], bd + b[i][1]
            an, ad = an + pairs_a[i][0], ad + pairs_a[i][1]
        return (bn / bd if bd else 0.0) - (an / ad if ad else 0.0)

    def resample() -> list[int]:
        return [i for _ in range(m) for i in members[rng.randrange(m)]]

    per_item = [delta([i]) for i in range(n)]
    wins = sum(1 for d in per_item if d > tie_eps)
    losses = sum(1 for d in per_item if d < -tie_eps)
    means = sorted(delta(resample()) for _ in range(max(1, resamples)))
    lb, ub = _percentile_bounds(means, alpha)
    return BootResult(
        n=n,
        clusters=m,
        mean=delta(range(n)),
        lb=lb,
        ub=ub,
        wins=wins,
        ties=n - wins - losses,
        losses=losses,
        resamples=len(means),
    )


def two_sample_cluster_bootstrap(
    deltas_a: Sequence[float],
    clusters_a: Sequence[str],
    deltas_b: Sequence[float],
    clusters_b: Sequence[str],
    *,
    resamples: int = 10_000,
    seed: int = 7,
    alpha: float = 0.05,
) -> BootResult:
    """Bootstrap mean(A) − mean(B) for two independent samples that share no items.

    Each resample draws A's clusters from A and B's clusters from B, with
    replacement and never from the pooled set (a cluster name that appears in
    both samples names two different clusters), and takes the difference of the
    two item means. The bounds are percentiles, as in `paired_bootstrap`.
    `clusters` counts both samples' clusters; nothing is paired, so wins, ties
    and losses are 0."""
    if not deltas_a or not deltas_b:
        raise ValueError("both samples need at least one item")
    sums_a, sizes_a = _cluster_totals(deltas_a, clusters_a)
    sums_b, sizes_b = _cluster_totals(deltas_b, clusters_b)
    rng = random.Random(seed)
    diffs = sorted(
        _resampled_mean(sums_a, sizes_a, rng) - _resampled_mean(sums_b, sizes_b, rng)
        for _ in range(max(1, resamples))
    )
    lb, ub = _percentile_bounds(diffs, alpha)
    return BootResult(
        n=len(deltas_a) + len(deltas_b),
        clusters=len(sums_a) + len(sums_b),
        mean=sum(deltas_a) / len(deltas_a) - sum(deltas_b) / len(deltas_b),
        lb=lb,
        ub=ub,
        wins=0,
        ties=0,
        losses=0,
        resamples=len(diffs),
    )


def two_sample_ratio_bootstrap(
    b: Sequence[float],
    clusters_b: Sequence[str],
    a: Sequence[float],
    clusters_a: Sequence[str],
    *,
    resamples: int = 10_000,
    seed: int = 7,
    alpha: float = 0.05,
) -> BootResult:
    """Bootstrap mean(B) / mean(A) for two independent samples that share no items, such
    as a randomized held-back arm A beside B.

    Each resample draws B's clusters from B and A's clusters from A, with replacement and
    never from the pooled set, and divides B's item mean by A's. The bounds are
    percentiles, as in `two_sample_cluster_bootstrap`. A cost-weighted mean is this mean
    with each item's value its cost. `mean` is the ratio over all items; nothing is
    paired, so wins, ties and losses are 0. Raises ValueError when an arm is empty, a
    value is negative or not finite, or A's item mean is 0 in the full sample or in a
    resample (the ratio is undefined)."""
    for name, values in (("B", b), ("A", a)):
        if not values:
            raise ValueError(f"arm {name} has no item")
        if not all(math.isfinite(v) and v >= 0 for v in values):
            raise ValueError(f"arm {name} has a negative or non-finite value")
    if not any(a):
        raise ValueError("arm A's mean is 0: the ratio is undefined")
    sums_b, sizes_b = _cluster_totals(b, clusters_b)
    sums_a, sizes_a = _cluster_totals(a, clusters_a)
    rng = random.Random(seed)
    ratios = []
    for _ in range(max(1, resamples)):
        mean_b = _resampled_mean(sums_b, sizes_b, rng)
        mean_a = _resampled_mean(sums_a, sizes_a, rng)
        if mean_a == 0:
            raise ValueError("a resample of arm A has mean 0: the ratio is undefined")
        ratios.append(mean_b / mean_a)
    ratios.sort()
    lb, ub = _percentile_bounds(ratios, alpha)
    return BootResult(
        n=len(a) + len(b),
        clusters=len(sums_a) + len(sums_b),
        mean=(sum(b) / len(b)) / (sum(a) / len(a)),
        lb=lb,
        ub=ub,
        wins=0,
        ties=0,
        losses=0,
        resamples=len(ratios),
    )


@dataclass(frozen=True, slots=True)
class StatResult:
    n: int
    clusters: int
    value: float  # the statistic over all rows
    lb: float
    ub: float
    resamples: int  # the resamples where the statistic is defined
    undefined: int


def bootstrap_statistic[T](
    rows: Sequence[T],
    stat: Callable[[Sequence[T]], float | None],
    clusters: Sequence[str],
    *,
    resamples: int = 10_000,
    seed: int = 7,
    alpha: float = 0.05,
    undefined_max: float = 0.01,
) -> StatResult:
    """Resample whole clusters of `rows` with replacement and evaluate `stat` on each
    resample's rows, in the draw order `paired_bootstrap` uses, so a mean of deltas gives
    its bounds. `stat` returns None where the statistic is undefined (a cost-of-pass with
    no correct trial). Raises ValueError when more than `undefined_max` of the resamples
    are undefined, or the statistic over all rows is."""
    if len(clusters) != len(rows):
        raise ValueError("clusters must align with the rows")
    groups: dict[str, list[T]] = defaultdict(list)
    for key, row in zip(clusters, rows, strict=True):
        groups[key].append(row)
    members = list(groups.values())
    m = len(members)
    rng = random.Random(seed)
    total = max(1, resamples)
    values = []
    for _ in range(total):
        value = stat([row for _ in range(m) for row in members[rng.randrange(m)]])
        if value is not None:
            values.append(value)
    undefined = total - len(values)
    if undefined > undefined_max * total:
        raise ValueError(f"undefined in {undefined} of {total} resamples")
    whole = stat(rows)
    if whole is None:
        raise ValueError("undefined over all rows")
    values.sort()
    lb, ub = _percentile_bounds(values, alpha)
    return StatResult(
        n=len(rows),
        clusters=m,
        value=whole,
        lb=lb,
        ub=ub,
        resamples=len(values),
        undefined=undefined,
    )


def cluster_means(deltas: Sequence[float], clusters: Sequence[str]) -> list[float]:
    """The mean delta of each cluster, in the order the clusters first appear:
    the values a few-cluster test treats as independent draws."""
    sums, sizes = _cluster_totals(deltas, clusters)
    return [total / size for total, size in zip(sums, sizes, strict=True)]


def paired_sign_flip(
    cluster_means: Sequence[float],
    *,
    shift: float = 0.0,
    side: Literal["greater", "less"] = "greater",
    resamples: int = 20_000,
    seed: int = 7,
) -> float:
    """One-sided p-value that the mean of (cluster_means − shift) is above zero
    (`side="greater"`) or below it (`"less"`), under sign symmetry.

    `shift` is the margin as a fraction (−0.03 for −3 pp). With no effect each
    shifted cluster mean is as likely negative as positive, so every way of
    flipping their signs is equally likely; p is the share of sign vectors whose
    sum is at least as extreme as the observed one, ties counted as extreme.
    Exact over all 2^G vectors for G ≤ `EXACT_SIGN_FLIP_MAX`, else a Monte
    Carlo of `resamples` vectors seeded by `seed`, with the observed vector
    counted. The smallest exact p is 1/2^G: 1/32 for 5 clusters."""
    if side not in ("greater", "less"):
        raise ValueError("side must be 'greater' or 'less'")
    values = [m - shift for m in cluster_means]
    if side == "less":
        # A mean below zero is a negated mean above zero.
        values = [-v for v in values]
    # Flipping the signs of a subset S moves the sum from T to T − 2·sum(S), so a
    # flipped sum is at least the observed one exactly when sum(S) ≤ 0.
    if len(values) <= EXACT_SIGN_FLIP_MAX:
        subset_sums = [0.0]  # the empty subset: the observed vector
        for v in values:
            subset_sums += [s + v for s in subset_sums]
        return sum(1 for s in subset_sums if s <= _TIE_EPS) / len(subset_sums)
    rng = random.Random(seed)
    as_extreme = 1  # the observed vector
    for _ in range(resamples):
        flipped = rng.getrandbits(len(values))
        subset_sum = sum(v for i, v in enumerate(values) if flipped >> i & 1)
        if subset_sum <= _TIE_EPS:
            as_extreme += 1
    return as_extreme / (resamples + 1)


def t975(df: int) -> float:
    """t(0.975, df), with df clamped to the table's 1–100."""
    return _T975[min(max(df, 1), len(_T975)) - 1]


def t_interval(cluster_means: Sequence[float]) -> tuple[float, float]:
    """The 95% t interval of the mean of the cluster means:
    mean ± t(0.975, G − 1) × sd / √G. With few clusters the percentile
    bootstrap undercovers and this interval does not. Needs G ≥ 2."""
    g = len(cluster_means)
    if g < 2:
        raise ValueError("a t interval needs at least two cluster means")
    mean = statistics.fmean(cluster_means)
    half = t975(g - 1) * math.sqrt(_variance_of_mean(cluster_means))
    return mean - half, mean + half


def welch_df(means_a: Sequence[float], means_b: Sequence[float]) -> int:
    """Welch–Satterthwaite degrees of freedom of mean(A) − mean(B), floored and
    clamped to the t table's 1–100. Each sample needs at least two means."""
    va, vb = _variance_of_mean(means_a), _variance_of_mean(means_b)
    df: float
    if va + vb == 0:
        # Both samples are constant: the interval has no width whatever the
        # df, so report the pooled one.
        df = len(means_a) + len(means_b) - 2
    else:
        df = (va + vb) ** 2 / (va**2 / (len(means_a) - 1) + vb**2 / (len(means_b) - 1))
    return min(max(int(df), 1), len(_T975))


def welch_t_interval(means_a: Sequence[float], means_b: Sequence[float]) -> tuple[float, float]:
    """The 95% interval of mean(A) − mean(B) for two independent sets of cluster
    means: the difference ± t(0.975, `welch_df`) × √(s_a²/G_a + s_b²/G_b)."""
    diff = statistics.fmean(means_a) - statistics.fmean(means_b)
    se = math.sqrt(_variance_of_mean(means_a) + _variance_of_mean(means_b))
    half = t975(welch_df(means_a, means_b)) * se
    return diff - half, diff + half


def cluster_of_path(path: str, depth: int = 2) -> str:
    """Cluster key for a gold path: its first `depth` directory segments
    (`src/Storages/MergeTree/x.cpp` -> `src/Storages`). Questions about the
    same subsystem move together under a ranking change."""
    parts = [p for p in (path or "").strip("/").split("/") if p]
    return "/".join(parts[:depth]) if parts else "(none)"


def _variance_of_mean(values: Sequence[float]) -> float:
    """s² / n: the squared standard error of the mean of `values`."""
    return statistics.variance(values) / len(values)


def _cluster_totals(
    values: Sequence[float], clusters: Sequence[str]
) -> tuple[list[float], list[int]]:
    """Per cluster, in the order the clusters first appear: the sum of its
    values and its item count. A resample draws clusters, so their sums are
    computed once here and not again on every draw."""
    if len(clusters) != len(values):
        raise ValueError("clusters must align with deltas")
    groups: dict[str, list[float]] = defaultdict(list)
    for key, value in zip(clusters, values, strict=True):
        groups[key].append(float(value))
    return [sum(g) for g in groups.values()], [len(g) for g in groups.values()]


def _resampled_mean(sums: Sequence[float], sizes: Sequence[int], rng: random.Random) -> float:
    """The item mean of one resample: len(sums) clusters drawn with replacement."""
    m = len(sums)
    total = 0.0
    count = 0
    for _ in range(m):
        j = rng.randrange(m)
        total += sums[j]
        count += sizes[j]
    return total / count if count else 0.0


def _percentile_bounds(means: list[float], alpha: float) -> tuple[float, float]:
    """The alpha/2 and 1 − alpha/2 percentiles of sorted resampled means."""
    last = len(means) - 1
    lo_i = max(0, min(last, int(round((alpha / 2) * last))))
    hi_i = max(0, min(last, int(round((1 - alpha / 2) * last))))
    return means[lo_i], means[hi_i]
