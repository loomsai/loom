"""Cost-per-session A/B on a consumer's own traffic — the number a consumer
actually decides on.

`bench/clickgap_code_replay.py` measures what loom can see: resolution,
coverage, latency, tokens injected. Passing those gates does not show that
an agent got cheaper with the index on. Loom cannot see an agent's LLM
bill; the agent's invocation ledger can. This script consumes that ledger
and computes per-arm cost, duration and findings, paired by PR/issue where
both arms ran the same item, with bootstrap confidence intervals — so the
"neutral without the block, harmful with it" result surfaces before a
production night, not after.

Ledger format (JSONL, one row per agent session; produced by the customer):
  {"session_id": "…", "agent": "pr-analyst", "arm": "on"|"off",
   "item": "PR-118968",            # what was analysed; pairs on/off rows
   "cost_usd": 1.23, "duration_s": 412.0,
   "findings": 5,                   # confirmed findings (optional)
   "index_calls": 2,                # loom calls made in-session (optional)
   "greps": 11}                     # tree greps (optional)

Usage:
  bench/session_ab.py ledger.jsonl [--agent pr-analyst] [--min-pairs 4]
      [--max-cost-delta 0.10]  # gate: paired mean cost delta (on−off)/off

Exit 1 when the gate fails. Report only, never a judgement of the index: a
positive cost delta with unchanged findings means "keep this agent off",
which is a product answer the customer needs on day one.

Per-series metrics (`--metric`): the Harbor corrections study's ledger, where
each row is one task of a series of tasks one arm ran in order, with
`repository`, `repeat`, `series_id`, `session_index` and the metric. The series
of each arm in one (repository, repeat) form a pair. For each arm against
`--baseline` the report prints the per-arm mean of series values, the paired
delta, and for a count metric the normalized gain Σ(baseline − arm) / Σ baseline.
`corrections`, `repeat_corrections` and `residual_violations` also get a
verdict per arm: `reduces`, `unresolved: <condition>` or
`not measured: G=<n> < min_pairs`.

  bench/session_ab.py ledger.jsonl --metric repeat_corrections [--baseline no-loom]

Exit 2 when two rows hold the same (series_id, session_index), when no row
holds the metric or when no row is the baseline's, else 0.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import NamedTuple

try:
    from bench.bootstrap import BootResult, paired_ratio_bootstrap, paired_sign_flip, t_interval
except ModuleNotFoundError:  # `python bench/session_ab.py` puts bench/ on sys.path
    from bootstrap import (  # type: ignore[no-redef]
        BootResult,
        paired_ratio_bootstrap,
        paired_sign_flip,
        t_interval,
    )


@dataclass
class ArmStats:
    n: int
    cost_mean: float
    duration_mean: float
    findings_mean: float | None
    index_calls_mean: float | None
    greps_mean: float | None


def _mean(xs: list[float]) -> float | None:
    return statistics.fmean(xs) if xs else None


def arm_stats(rows: list[dict]) -> ArmStats:
    def col(k: str) -> list[float]:
        return [float(r[k]) for r in rows if r.get(k) is not None]

    return ArmStats(
        n=len(rows),
        cost_mean=_mean(col("cost_usd")) or 0.0,
        duration_mean=_mean(col("duration_s")) or 0.0,
        findings_mean=_mean(col("findings")),
        index_calls_mean=_mean(col("index_calls")),
        greps_mean=_mean(col("greps")),
    )


def paired_deltas(rows: list[dict], key: str) -> list[float]:
    """Relative (on − off) / off per item that has both arms; the mean of
    each arm's sessions when an item ran more than once per arm."""
    by_item: dict[str, dict[str, list[float]]] = defaultdict(lambda: {"on": [], "off": []})
    for r in rows:
        if r.get("item") and r.get("arm") in ("on", "off") and r.get(key) is not None:
            by_item[str(r["item"])][r["arm"]].append(float(r[key]))
    out: list[float] = []
    for arms in by_item.values():
        if arms["on"] and arms["off"]:
            off = statistics.fmean(arms["off"])
            if off > 0:
                out.append((statistics.fmean(arms["on"]) - off) / off)
    return out


def bootstrap_ci(xs: list[float], *, iters: int = 2000, seed: int = 7) -> tuple[float, float]:
    if len(xs) < 2:
        v = xs[0] if xs else 0.0
        return (v, v)
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(xs, k=len(xs))) for _ in range(iters))
    return means[int(0.025 * iters)], means[int(0.975 * iters) - 1]


def load(path: str) -> list[dict]:
    rows: list[dict] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def report(
    rows: list[dict], *, agent: str = "", min_pairs: int = 4, max_cost_delta: float | None = None
) -> int:
    if agent:
        rows = [r for r in rows if r.get("agent") == agent]
    on = [r for r in rows if r.get("arm") == "on"]
    off = [r for r in rows if r.get("arm") == "off"]
    if not on or not off:
        print("need sessions in both arms (arm: on|off)", file=sys.stderr)
        return 2
    a_on, a_off = arm_stats(on), arm_stats(off)
    print("=== session_ab" + (f" — agent {agent}" if agent else ""))
    print(f"sessions: on={a_on.n} off={a_off.n}")

    def line(label: str, on_v: float | None, off_v: float | None, fmt: str) -> None:
        if on_v is None or off_v is None:
            return
        delta = (on_v - off_v) / off_v if off_v else float("nan")
        print(f"  {label:14} on={on_v:{fmt}}  off={off_v:{fmt}}  delta={delta:+.1%}")

    line("cost_usd", a_on.cost_mean, a_off.cost_mean, ".3f")
    line("duration_s", a_on.duration_mean, a_off.duration_mean, ".0f")
    line("findings", a_on.findings_mean, a_off.findings_mean, ".2f")
    line("index_calls", a_on.index_calls_mean, a_off.index_calls_mean, ".1f")
    line("greps", a_on.greps_mean, a_off.greps_mean, ".1f")

    pairs = paired_deltas(rows, "cost_usd")
    print(f"paired items (both arms): {len(pairs)}")
    problems: list[str] = []
    if len(pairs) < min_pairs:
        print(f"  fewer than {min_pairs} paired items — unpaired means above are indicative only")
    else:
        lo, hi = bootstrap_ci(pairs)
        m = statistics.fmean(pairs)
        print(f"  paired cost delta (on−off)/off: mean {m:+.1%}  95% CI [{lo:+.1%}, {hi:+.1%}]")
        d = paired_deltas(rows, "duration_s")
        if d:
            lo2, hi2 = bootstrap_ci(d)
            print(
                f"  paired duration delta:          mean {statistics.fmean(d):+.1%}  "
                f"95% CI [{lo2:+.1%}, {hi2:+.1%}]"
            )
        verdict = (
            "index is NEUTRAL for this agent (CI spans 0)"
            if lo <= 0 <= hi
            else (
                "index is CHEAPER for this agent"
                if hi < 0
                else "index is MORE EXPENSIVE for this agent"
            )
        )
        print(f"  verdict: {verdict}")
        if max_cost_delta is not None and m > max_cost_delta:
            problems.append(f"paired mean cost delta {m:+.1%} > {max_cost_delta:+.0%}")
    if problems:
        print("GATE FAILED: " + "; ".join(problems))
        return 1
    print("gate passed" if max_cost_delta is not None else "no gate requested")
    return 0


# Per-series metrics: the Harbor corrections study's ledger.

COUNT_METRICS = frozenset(
    {
        "corrections",
        "repeat_corrections",
        "stale_rule_corrections",
        "old_rule_carried",
        "residual_violations",
        "loom_initiated_turns",
        "loom_relayed_questions",
    }
)
# The count metrics where fewer than the baseline is the effect: each gets a verdict.
REDUCTION_METRICS = frozenset({"corrections", "repeat_corrections", "residual_violations"})
# Null in every row of a launch whose qualified conventions hold no replacement pair.
REPLACEMENT_METRICS = frozenset({"stale_rule_corrections", "old_rule_carried"})
PAIR_KEYS = ("repository", "repeat")
REDUCES = "reduces"
# One-sided: the sign-flip p a `reduces` verdict must stay under.
SIGN_FLIP_ALPHA = 0.025


@dataclass(frozen=True)
class Verdict:
    arm: str
    text: str  # "reduces" | "unresolved: <condition>" | "not measured: G=<n> < min_pairs"
    pairs: int  # G: pairs where the arm and the baseline both hold a value
    withheld: int  # pairs with a baseline value and no arm value
    gain: BootResult | None  # normalized gain, paired_ratio_bootstrap
    sign_flip_p: float | None
    repository_means: dict[str, float]  # mean reduction per repository
    t_interval: tuple[float, float] | None  # t(G − 1) interval of the mean reduction
    baseline_mean: float | None  # the baseline's mean series value over the G pairs
    # True when the effect's upper bounds sit below `min_effect` in both computations;
    # None without min_effect, below min_pairs, or when baseline_mean is 0.
    below_min_effect: bool | None
    # The same computation with each withheld pair at zero reduction (None when
    # nothing is withheld): what `below_min_effect` and the attrition check read.
    withheld_at_zero: Verdict | None = None


class _Pair(NamedTuple):
    repository: str
    baseline: float
    arm: float


def duplicate_series_rows(rows: list[dict]) -> list[tuple[str, int]]:
    """(series_id, session_index) pairs held by more than one row."""
    counts = Counter(
        (row["series_id"], row["session_index"])
        for row in rows
        if row.get("series_id") is not None and row.get("session_index") is not None
    )
    return sorted(key for key, n in counts.items() if n > 1)


def series_values(
    rows: list[dict],
    metric: str,
    *,
    arms: tuple[str, str],
    pair_keys: tuple[str, ...] = PAIR_KEYS,
    min_session_index: int = 2,
) -> dict[tuple, dict[str, float]]:
    """{pair key: {arm: value}} for the two `arms` compared, (arm, baseline), over
    each series' tasks with session_index >= min_session_index.

    A count metric's value is the series' sum; a series with a null in any of those
    rows gets no value. Any other metric's value is the mean over the tasks whose
    row holds a value in both series of the pair, so both means cover the same
    tasks; a series without its partner keeps the mean over its own valued tasks."""
    values: dict[tuple, dict[str, float]] = defaultdict(dict)
    for key, by_arm in _series_tasks(rows, metric, arms, pair_keys, min_session_index).items():
        if metric in COUNT_METRICS:
            for arm, tasks in by_arm.items():
                known = [v for v in tasks.values() if v is not None]
                if len(known) == len(tasks):
                    values[key][arm] = sum(known)
        else:
            for arm, kept in _tasks_with_values(by_arm).items():
                if kept:
                    values[key][arm] = statistics.fmean(kept.values())
    return dict(values)


def metric_verdicts(
    rows: list[dict],
    *,
    metric: str,
    baseline: str,
    pair_keys: tuple[str, ...] = PAIR_KEYS,
    min_session_index: int = 2,
    min_pairs: int = 4,
    min_effect: float | None = None,
) -> dict[str, Verdict]:
    """One Verdict per arm other than baseline; REDUCTION_METRICS only.

    A pair's value is its reduction r = baseline − arm. `reduces` needs the
    normalized gain's bootstrap lower bound above 0, a one-sided sign-flip p over
    the pairs' r below 0.025 (the bootstrap undercovers with few clusters), and a
    mean r above 0 in every repository. The verdict is computed a second time with
    each withheld arm series at r = 0, and reads `reduces` only when both do."""
    if metric not in REDUCTION_METRICS:
        raise ValueError(f"{metric} gets no verdict; verdicts cover {sorted(REDUCTION_METRICS)}")
    verdicts = {}
    for arm in _arms(rows):
        if arm == baseline:
            continue
        values = series_values(
            rows,
            metric,
            arms=(arm, baseline),
            pair_keys=pair_keys,
            min_session_index=min_session_index,
        )
        observed, withheld, _ = _split_pairs(values, arm, baseline, pair_keys)
        verdicts[arm] = _verdict(arm, observed, withheld, min_pairs, min_effect)
    return verdicts


def metric_report(
    rows: list[dict],
    *,
    metric: str,
    baseline: str,
    pair_keys: tuple[str, ...] = PAIR_KEYS,
    min_session_index: int = 2,
    min_pairs: int = 4,
) -> int:
    duplicates = duplicate_series_rows(rows)
    if duplicates:
        for series_id, session_index in duplicates:
            print(
                f"duplicate rows for series {series_id} task {session_index}: "
                "two ledgers hold the same repeat",
                file=sys.stderr,
            )
        return 2
    # A null value still holds the field: the replacement metrics' null report reads it.
    if all(metric not in r for r in rows):
        print(f"{metric}: no row holds this field", file=sys.stderr)
        return 2
    if baseline not in _arms(rows):
        print(f"baseline {baseline}: no rows", file=sys.stderr)
        return 2
    scoped = [r for r in rows if _in_scope(r, min_session_index)]
    null_line = ""
    if metric in COUNT_METRICS:
        null_repositories = sorted(
            {str(r.get("repository")) for r in scoped if r.get(metric) is None}
        )
        if null_repositories:
            reason = (
                "no replacement pair qualified" if metric in REPLACEMENT_METRICS else "null value"
            )
            null_line = f"{metric}: not measured: {reason} ({', '.join(null_repositories)})"
            if all(r.get(metric) is None for r in scoped):
                print(null_line)
                return 0
    print(f"=== session_ab --metric {metric} (baseline {baseline}, tasks {min_session_index}+)")
    if null_line:
        print(null_line)
    verdicts = (
        metric_verdicts(
            rows,
            metric=metric,
            baseline=baseline,
            pair_keys=pair_keys,
            min_session_index=min_session_index,
            min_pairs=min_pairs,
        )
        if metric in REDUCTION_METRICS
        else {}
    )
    for arm in _arms(rows):
        if arm == baseline:
            continue
        arms = (arm, baseline)
        values = series_values(
            rows, metric, arms=arms, pair_keys=pair_keys, min_session_index=min_session_index
        )
        _print_comparison(arm, baseline, metric, values, pair_keys)
        if metric not in COUNT_METRICS:
            left_out = _tasks_left_out(rows, metric, arms, pair_keys, min_session_index)
            print(
                "  tasks left out for a null value: "
                + " | ".join(f"{a} {left_out[a]}" for a in arms)
            )
        if arm in verdicts:
            print("  verdict: " + _verdict_line(verdicts[arm]))
    return 0


def _in_scope(row: dict, min_session_index: int) -> bool:
    index = row.get("session_index")
    return index is not None and index >= min_session_index


def _arms(rows: list[dict]) -> list[str]:
    """The arms in the order their rows first appear (the ledger's arm order)."""
    return list(dict.fromkeys(str(r["arm"]) for r in rows if r.get("arm")))


def _series_tasks(
    rows: list[dict],
    metric: str,
    arms: tuple[str, str],
    pair_keys: tuple[str, ...],
    min_session_index: int,
) -> dict[tuple, dict[str, dict[int, float | None]]]:
    """{pair key: {arm: {session_index: value or None}}} for the two arms."""
    tasks: dict[tuple, dict[str, dict[int, float | None]]] = defaultdict(dict)
    for row in rows:
        if row.get("arm") not in arms or not _in_scope(row, min_session_index):
            continue
        key = tuple(row.get(k) for k in pair_keys)
        value = row.get(metric)
        tasks[key].setdefault(row["arm"], {})[row["session_index"]] = (
            None if value is None else float(value)
        )
    return tasks


def _tasks_with_values(
    by_arm: dict[str, dict[int, float | None]],
) -> dict[str, dict[int, float]]:
    """The tasks a mean metric averages per arm, {arm: {session_index: value}}:
    those holding a value in both series of the pair, or a lone series' own
    valued tasks."""
    valued = {
        arm: {i: v for i, v in tasks.items() if v is not None} for arm, tasks in by_arm.items()
    }
    if len(valued) == 2:
        common = set.intersection(*(set(tasks) for tasks in valued.values()))
        return {arm: {i: tasks[i] for i in common} for arm, tasks in valued.items()}
    return valued


def _tasks_left_out(
    rows: list[dict],
    metric: str,
    arms: tuple[str, str],
    pair_keys: tuple[str, ...],
    min_session_index: int,
) -> dict[str, int]:
    """Per arm, the tasks of paired series a null value kept out of the means."""
    left_out = dict.fromkeys(arms, 0)
    for by_arm in _series_tasks(rows, metric, arms, pair_keys, min_session_index).values():
        if len(by_arm) < 2:
            continue
        for arm, kept in _tasks_with_values(by_arm).items():
            left_out[arm] += len(by_arm[arm]) - len(kept)
    return left_out


def _split_pairs(
    values: dict[tuple, dict[str, float]], arm: str, baseline: str, pair_keys: tuple[str, ...]
) -> tuple[list[_Pair], list[_Pair], int]:
    """(pairs where both hold a value, withheld arm series, withheld baseline series).

    A pair key with a baseline value and no arm value is a withheld arm series; it
    is returned with the arm at the baseline's value, the zero reduction the
    attrition check counts it at. A pair key with no baseline value has nothing to
    compare with and is only counted."""
    observed: list[_Pair] = []
    withheld: list[_Pair] = []
    baseline_withheld = 0
    for key, by_arm in values.items():
        repository = str(dict(zip(pair_keys, key, strict=True)).get("repository", ""))
        if baseline not in by_arm:
            if arm in by_arm:
                baseline_withheld += 1
        elif arm in by_arm:
            observed.append(_Pair(repository, by_arm[baseline], by_arm[arm]))
        else:
            withheld.append(_Pair(repository, by_arm[baseline], by_arm[baseline]))
    return observed, withheld, baseline_withheld


def _normalized_gain(pairs: Sequence[_Pair]) -> BootResult:
    """Σ(baseline − arm) / Σ baseline over the pairs, each pair its own cluster, so a
    pair with a baseline of 1 does not dominate; a zero total reads 0."""
    return paired_ratio_bootstrap([(p.baseline - p.arm, p.baseline) for p in pairs])


def _verdict(
    arm: str,
    observed: list[_Pair],
    withheld: list[_Pair],
    min_pairs: int,
    min_effect: float | None,
) -> Verdict:
    if len(observed) < max(min_pairs, 1):
        return Verdict(
            arm=arm,
            text=f"not measured: G={len(observed)} < min_pairs",
            pairs=len(observed),
            withheld=len(withheld),
            gain=None,
            sign_flip_p=None,
            repository_means={},
            t_interval=None,
            baseline_mean=None,
            below_min_effect=None,
        )
    as_observed = _one_computation(arm, observed)
    below = _below_min_effect(as_observed, min_effect)
    if not withheld:
        return replace(as_observed, below_min_effect=below)
    at_zero = _one_computation(arm, observed + withheld)
    text = as_observed.text
    if text == REDUCES and at_zero.text != REDUCES:
        text = f"unresolved: attrition ({len(withheld)} withheld)"
    if below is not None:
        below = below and _below_min_effect(at_zero, min_effect) is True
    return replace(
        as_observed,
        text=text,
        withheld=len(withheld),
        below_min_effect=below,
        withheld_at_zero=at_zero,
    )


def _one_computation(arm: str, pairs: list[_Pair]) -> Verdict:
    reductions = [p.baseline - p.arm for p in pairs]
    gain = _normalized_gain(pairs)
    p_value = paired_sign_flip(reductions, side="greater")
    by_repository: dict[str, list[float]] = defaultdict(list)
    for pair, reduction in zip(pairs, reductions, strict=True):
        by_repository[pair.repository].append(reduction)
    repository_means = {
        repository: statistics.fmean(values) for repository, values in sorted(by_repository.items())
    }
    return Verdict(
        arm=arm,
        text=_verdict_text(gain, p_value, repository_means),
        pairs=len(pairs),
        withheld=0,
        gain=gain,
        sign_flip_p=p_value,
        repository_means=repository_means,
        t_interval=t_interval(reductions) if len(reductions) >= 2 else None,
        baseline_mean=statistics.fmean(p.baseline for p in pairs),
        below_min_effect=None,
    )


def _verdict_text(gain: BootResult, p_value: float, repository_means: dict[str, float]) -> str:
    """`reduces`, or `unresolved:` and the first of the three conditions that failed."""
    if gain.lb <= 0:
        return f"unresolved: gain lb {gain.lb:.2f} ≤ 0"
    if p_value >= SIGN_FLIP_ALPHA:
        return f"unresolved: sign-flip p={p_value:.3g} ≥ {SIGN_FLIP_ALPHA}"
    for repository, mean in repository_means.items():
        if mean <= 0:
            return f"unresolved: {repository} mean reduction {mean:.2f} ≤ 0"
    return REDUCES


def _below_min_effect(v: Verdict, min_effect: float | None) -> bool | None:
    """Both upper bounds of the effect below min_effect: the normalized gain's
    bootstrap bound, and the t bound of the mean reduction as a share of the
    baseline's mean (the same ratio of sums). None when either cannot be read."""
    if min_effect is None or not v.baseline_mean or v.gain is None or v.t_interval is None:
        return None
    return v.gain.ub < min_effect and v.t_interval[1] / v.baseline_mean < min_effect


def _print_comparison(
    arm: str,
    baseline: str,
    metric: str,
    values: dict[tuple, dict[str, float]],
    pair_keys: tuple[str, ...],
) -> None:
    observed, withheld, baseline_withheld = _split_pairs(values, arm, baseline, pair_keys)
    print(f"{arm} vs {baseline}: {len(observed)} pairs")
    means = []
    for a in (arm, baseline):
        series = [by_arm[a] for by_arm in values.values() if a in by_arm]
        means.append(f"{a} {statistics.fmean(series):.2f}" if series else f"{a} -")
    print("  mean per series: " + " | ".join(means))
    if observed:
        deltas = [p.arm - p.baseline for p in observed]
        lo, hi = bootstrap_ci(deltas)
        print(
            f"  paired delta ({arm} − {baseline}): {statistics.fmean(deltas):+.2f}  "
            f"95% CI [{lo:+.2f}, {hi:+.2f}]"
        )
        if metric in COUNT_METRICS:
            gain = _normalized_gain(observed)
            print(
                f"  normalized gain Σ({baseline} − {arm}) / Σ {baseline}: {gain.mean:.2f}  "
                f"95% CI [{gain.lb:.2f}, {gain.ub:.2f}]"
            )
    if withheld or baseline_withheld:
        how = (
            "counted at zero reduction in the attrition check"
            if metric in REDUCTION_METRICS
            else "left out"
        )
        print(
            f"  withheld: {arm} {len(withheld)} ({how}) | {baseline} {baseline_withheld} (left out)"
        )


def _verdict_line(v: Verdict) -> str:
    if v.gain is None:
        return v.text
    parts = [v.text]
    if "sign-flip" not in v.text:
        parts.append(f"sign-flip p={v.sign_flip_p:.3g}")
    if v.t_interval is not None:
        parts.append(f"t [{v.t_interval[0]:.2f}, {v.t_interval[1]:.2f}]")
    parts.append(", ".join(f"{repo} {mean:.2f}" for repo, mean in v.repository_means.items()))
    return " | ".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("ledger")
    ap.add_argument("--agent", default="")
    ap.add_argument("--min-pairs", type=int, default=4)
    ap.add_argument("--max-cost-delta", type=float, default=None)
    ap.add_argument(
        "--metric",
        default=None,
        help="a per-series ledger field: the series report instead of the cost report",
    )
    ap.add_argument("--baseline", default="no-loom", help="the arm every other arm is read against")
    args = ap.parse_args()
    if args.metric and (args.agent or args.max_cost_delta is not None):
        ap.error("--agent and --max-cost-delta apply to the cost report, not to --metric")
    if args.metric:
        return metric_report(
            load(args.ledger),
            metric=args.metric,
            baseline=args.baseline,
            min_pairs=args.min_pairs,
        )
    return report(
        load(args.ledger),
        agent=args.agent,
        min_pairs=args.min_pairs,
        max_cost_delta=args.max_cost_delta,
    )


if __name__ == "__main__":
    sys.exit(main())
