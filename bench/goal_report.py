"""The measured-goal report: what the read surface costs and saves against each cohort's
per-system tools, under the decision rule docs/benchmarks/methodology.md states.

`--from <manifest.json>` reads only the stored records the manifest names, each checked
against its sha256 (`goal_records.load_manifest`): the trace decomposition, the replay run
folder (plan, rows, proofs, calibration), the A/A rows, the held-back window and the owner
exceptions. It writes report.md and report.json:

  per cohort   spend and traffic share, lever caps, and B against A0 and A5 on every
               measure with paired 95% intervals: tokens per question, tool definitions,
               calls and turns, time to first evidence, time to answer, answer quality
               (the gate's verdict), cost-of-pass, upstream calls, selection errors and
               Loom-side cost; each ablation arm's tokens against B, and the share of
               tokens and time the levers can address
  verdicts     one cost and one time sentence for each guarded main cohort; after a
               cutover, the held-back comparison the cutover guard reads beside the
               replay's bounds
  run          the triggers a replay can measure, and the lint findings

The lint turns every verdict that breaks the decision rule into `withheld`, naming the
rule, and the command exits 1. `--check` regenerates the report and fails on any byte
that differs from the stored report.md or report.json.

    PYTHONPATH=$PWD .venv/bin/python bench/goal_report.py --from DIR/manifest.json \
        [--out DIR] [--check]

Exit codes: 0 clean; 1 a lint error or a --check difference; 2 a manifest or record
refused. The command calls no server and no provider, and prints only the lint findings
(and, with --check, the difference). The report holds no wall clock: its date is the
step's.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import difflib
import functools
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

from bench._gate import (
    DEFAULT_BAND_PP,
    FEW_CLUSTERS,
    JUDGE_J_FLOOR,
    GateResult,
    WithheldResult,
    band_from_null,
    judged_set_size,
    majority_label,
    paired_gate,
)
from bench.bootstrap import (
    BootResult,
    bootstrap_statistic,
    paired_bootstrap,
    two_sample_ratio_bootstrap,
)
from bench.goal_records import (
    BASES,
    JUDGE_FAILURE,
    PER_QUESTION,
    CohortComponents,
    CohortPlan,
    HeldBackUnit,
    LiveLegs,
    Manifest,
    Proof,
    Row,
    StaleHits,
    WorkerCost,
    load_manifest,
)


@dataclasses.dataclass(frozen=True, slots=True)
class Rules:
    # not a setting: the decision rule docs/benchmarks/methodology.md states
    margins_pp: tuple[float, ...] = (7.0, 5.0)  # the non-inferiority margins a plan may state
    trials: int = 3  # judged trials per question
    j_floor: float = JUDGE_J_FLOOR  # no answer-quality gate under a judge below it
    saving_bound: float = 0.15  # cost-of-pass at least this much below A5 claims a saving
    p95_guard: float = 1.1  # B's p95 time to answer within this multiple of A5's
    min_units: int = 30  # a cohort or held-back arm below it is reported, never gated
    main_spend: float = 0.8  # the main cohorts: the fewest carrying this share of spend
    decomposition_max_age: timedelta = timedelta(days=14)
    guard_refused_max: float = 0.05  # an ablation whose guard refused more is not interpretable
    time_z: float = 1.96 + 0.84  # paired n = ceil(time_z² · sd² / ln(1.1)²) for a time verdict
    resamples: int = 10_000
    seed: int = 7


RULES = Rules()

# key -> printed name: the only source of a measure's or trigger's label.
NAMES: Final[Mapping[str, str]] = {
    "tokens": "tokens per question",
    "definitions": "tool definitions",
    "calls_turns": "calls and turns",
    "first_evidence_time": "time to first evidence",
    "answer_time": "time to answer",
    "quality": "answer quality",
    "cost_of_pass": "cost-of-pass",
    "fallback_rate": "fallback rate",
    "identity_skips": "legs skipped for identity",
    "upstream_calls": "upstream calls",
    "stale_hit_rate": "stale-hit rate",
    "selection_errors": "selection errors",
    "loom_cost": "Loom-side cost",
    "cost_per_answer": "cost per answer",
    "answer_latency": "answer latency",
    "dependent_chain_share": "dependent-chain share",
    "selection_failure": "selection or multi-hop failure",
    "linked_multi_hop_failure": "linked multi-hop failure",
    "semantic_recall": "semantic-class recall",
    "batched_query_saving": "batched-query saving",
    "table_default_quality": "table-default quality",
}

# not a setting: the sentences docs/benchmarks/methodology.md states, chosen in order.
COST_SENTENCES: Final = (
    "Quality was not shown non-inferior (`fail`, `unresolved` or `withheld`): no saving is "
    "claimed.",
    "Tokens per question or time to answer is not below A0 (the B/A0 upper bound on tokens per "
    "question or time to answer is not below 1): the cohort's cutover is held until a lever "
    "closes the gap or the owner records a named exception with the figures.",
    "Tokens and time to answer are below A0 and cost-of-pass is at least 15% lower than A5 at "
    "non-inferior quality: the saving is claimed.",
    "Tokens and time to answer are below A0, and cost-of-pass is less than 15% below A5: the "
    "migration is justified on governance, one credential boundary, erasure and quality.",
)
TIME_SENTENCES: Final = (
    "Time saving claimed: the upper bound of B/A5 time to answer is below 1.",
    "No time saving; within the 1.1× non-inferiority guard.",
    "Slower: B's p95 time to answer passes 1.1 × A5; no claim is made for this cohort.",
)

A0, A5, B, AA = "a0", "a5", "b", "aa"
BASELINE_ARMS: Final = (A0, A5)  # the per-system arms B is compared with: no Loom-side cost
ADDRESSABLE_ARMS: Final = ("b_snippet", "b_rank", "b_fanout")  # the levers the share reads
TABLE_ARM: Final = "b_table"
BATCHED_TAG: Final = "batched_queries"  # the plan's tag of an arm that batches its queries
IDENTITY_SKIPS: Final = ("skipped:identity", "skipped:owner")  # live legs skipped for identity

# not a setting: the trigger floors docs/benchmarks/methodology.md states.
CHAIN_SHARE, CHAIN_TURNS = 0.20, 200
SELECTION_LB, MULTI_HOP_FAILURE, JUDGED_MIN, MULTI_HOP_MIN = 0.10, 0.15, 250, 50
LINKED_FAILURE, LINKED_MIN, SINGLE_HOP_MIN = 0.15, 50, 200
SEMANTIC_GAIN_PP, CLASS_MIN = 3.0, 300
BATCHED_CUT = 0.9


# ---------------------------------------------------------------- arms and pairs


@dataclasses.dataclass(frozen=True, slots=True)
class _Arm:
    """One arm's rows: its ok trials and its cluster by question, the questions its proof
    names broken, and the questions its rows show the label judge grades."""

    ok: Mapping[str, tuple[Row, ...]]
    clusters: Mapping[str, str]
    broken: Mapping[str, str]
    judged: frozenset[str]

    def on(self, cases: Collection[str]) -> _Arm:
        """The arm over `cases` alone."""
        return _Arm(
            {c: rows for c, rows in self.ok.items() if c in cases},
            {c: cl for c, cl in self.clusters.items() if c in cases},
            {c: reason for c, reason in self.broken.items() if c in cases},
            self.judged.intersection(cases),
        )


def _arm(rows: Iterable[Row], proofs: Iterable[Proof | None] = (), *, pooled: bool = False) -> _Arm:
    """`pooled` keys questions by cohort and case, for an arm read over every cohort."""
    ok: dict[str, list[Row]] = defaultdict(list)
    clusters = {}
    judged = set()
    for r in sorted(rows, key=lambda r: (r.cohort, r.case_id, r.trial)):
        key = f"{r.cohort}/{r.case_id}" if pooled else r.case_id
        clusters[key] = f"{r.cohort}/{r.cluster}" if pooled else r.cluster
        if r.status == "ok":
            ok[key].append(r)
        # The judge grades only a question with gold: a label, gold evidence or a judge
        # failure on any of its trials, ok or broken, shows it has gold.
        if r.label or r.gold_in_reach is not None or r.broken_reason == JUDGE_FAILURE:
            judged.add(key)
    broken = {
        f"{p.cohort}/{case}" if pooled else case: reason
        for p in proofs
        if p is not None
        for case, reason in p.broken.items()
    }
    return _Arm({k: tuple(v) for k, v in ok.items()}, clusters, broken, frozenset(judged))


@dataclasses.dataclass(frozen=True, slots=True)
class _Pairs:
    """Per-question values of two arms over the questions both answered, in case order."""

    cases: tuple[str, ...]
    a: tuple[float, ...]
    b: tuple[float, ...]
    clusters: tuple[str, ...]
    dropped: Counter[str]

    def where(self, keep: Callable[[float, float], bool], reason: str) -> _Pairs:
        kept = [i for i, (x, y) in enumerate(zip(self.a, self.b, strict=True)) if keep(x, y)]
        dropped = self.dropped + Counter({reason: len(self.a) - len(kept)})
        return _Pairs(
            tuple(self.cases[i] for i in kept),
            tuple(self.a[i] for i in kept),
            tuple(self.b[i] for i in kept),
            tuple(self.clusters[i] for i in kept),
            dropped,
        )


def _value(rows: Sequence[Row], of: Callable[[Row], float | None]) -> float | None:
    """A question's value in one arm: the mean over its ok trials that have one."""
    values = [v for r in rows if (v := of(r)) is not None]
    return sum(values) / len(values) if values else None


def _pairs(
    a: _Arm, b: _Arm, of: Callable[[Row], float | None], missing: str = "no_value"
) -> _Pairs:
    """A question enters only when both arms have an ok trial with a value; the rest are
    counted by reason, never filled in."""
    cases, va, vb, clusters = [], [], [], []
    dropped: Counter[str] = Counter()
    for case in sorted(a.ok.keys() | b.ok.keys()):
        if case not in a.ok or case not in b.ok:
            dropped["no_ok_trial"] += 1
            continue
        x, y = _value(a.ok[case], of), _value(b.ok[case], of)
        if x is None or y is None:
            dropped[missing] += 1
            continue
        cases.append(case)
        va.append(x)
        vb.append(y)
        clusters.append(b.clusters[case])
    return _Pairs(tuple(cases), tuple(va), tuple(vb), tuple(clusters), dropped)


def _boot(values: Sequence[float], clusters: Sequence[str]) -> BootResult:
    return paired_bootstrap(values, clusters, resamples=RULES.resamples, seed=RULES.seed)


def _ratio_cell(mean: float, lb: float, ub: float) -> dict[str, Any]:
    """A log-ratio statistic as a ratio: exp of the mean and of each bound."""
    ratio = math.exp(mean)
    return {
        "ratio": round(ratio, 4),
        "lb": round(math.exp(lb), 4),
        "ub": round(math.exp(ub), 4),
        "delta_pct": round((ratio - 1) * 100, 2),
    }


def _not_measured(reason: str, **extra: Any) -> dict[str, Any]:
    return {"not_measured": reason, **extra}


def _counts(counter: Counter[str]) -> dict[str, int]:
    return {k: v for k, v in sorted(counter.items()) if v}


def _positive(p: _Pairs, zero: str = "zero_value") -> _Pairs:
    """The pairs above 0 on both sides: a log ratio is undefined at 0, so a question with
    0 on a side leaves, counted under `zero`."""
    return p.where(lambda x, y: x > 0 and y > 0, zero)


def _log_ratio(p: _Pairs, zero: str = "zero_value") -> dict[str, Any]:
    """B/A as the mean paired log ratio; a question with 0 on a side leaves the pair."""
    return _mean_log_ratio(_positive(p, zero))


def _mean_log_ratio(p: _Pairs) -> dict[str, Any]:
    """B/A as the mean paired log ratio of pairs above 0 on both sides."""
    if not p.a:
        return _not_measured("no paired question", dropped=_counts(p.dropped))
    boot = _boot([math.log(y) - math.log(x) for x, y in zip(p.a, p.b, strict=True)], p.clusters)
    return {
        **_ratio_cell(boot.mean, boot.lb, boot.ub),
        "n": boot.n,
        "clusters": boot.clusters,
        "dropped": _counts(p.dropped),
    }


def _difference(p: _Pairs, digits: int = 4) -> dict[str, Any]:
    """B − A as the mean paired difference, with each arm's mean."""
    if not p.a:
        return _not_measured("no paired question", dropped=_counts(p.dropped))
    boot = _boot([y - x for x, y in zip(p.a, p.b, strict=True)], p.clusters)
    return {
        "a": round(statistics.fmean(p.a), digits),
        "b": round(statistics.fmean(p.b), digits),
        "diff": round(boot.mean, digits),
        "lb": round(boot.lb, digits),
        "ub": round(boot.ub, digits),
        "n": boot.n,
        "clusters": boot.clusters,
        "dropped": _counts(p.dropped),
    }


def _quantile(values: Sequence[float], q: float) -> float:
    """The nearest-rank quantile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _spread(p: _Pairs, digits: int = 1) -> dict[str, Any]:
    return {
        f"p{round(q * 100)}": {
            "a": round(_quantile(p.a, q), digits),
            "b": round(_quantile(p.b, q), digits),
        }
        for q in (0.5, 0.95)
    }


def _p95_ratio(p: _Pairs) -> dict[str, Any]:
    """p95(B) / p95(A) with a cluster bootstrap of the ratio itself."""

    def ratio(rows: Sequence[tuple[float, float]]) -> float | None:
        base = _quantile([x for x, _ in rows], 0.95)
        return _quantile([y for _, y in rows], 0.95) / base if base > 0 else None

    try:
        res = bootstrap_statistic(
            list(zip(p.a, p.b, strict=True)),
            ratio,
            p.clusters,
            resamples=RULES.resamples,
            seed=RULES.seed,
        )
    except ValueError as e:
        return _not_measured(str(e))
    return {"ratio": round(res.value, 4), "lb": round(res.lb, 4), "ub": round(res.ub, 4)}


def _timing(a: _Arm, b: _Arm, of: Callable[[Row], float | None], missing: str) -> dict[str, Any]:
    p = _positive(_pairs(a, b, of, missing))
    cell = _mean_log_ratio(p)
    if "not_measured" in cell:
        return cell
    return {**cell, **_spread(p), "p95_ratio": _p95_ratio(p)}


def _basis(values: Iterable[str]) -> str:
    """The weakest basis of the inputs; '' when one has none of the three."""
    seen = set(values)
    if not seen <= BASES:
        return ""
    return next((b for b in ("modelled", "estimated") if b in seen), "measured")


def _first_evidence(row: Row) -> float | None:
    # Only a question with gold evidence has a time to its first evidence.
    return None if row.gold_in_reach is None else row.first_evidence_ms


def _labels(arm: _Arm) -> dict[str, list[str]]:
    """Each judged question's label per trial: the gate takes their majority."""
    return {
        case: labels
        for case, rows in arm.ok.items()
        if (labels := [r.label for r in rows if r.label])
    }


def _quality_gate(
    m: Manifest, a: _Arm, b: _Arm, *, band_pp: float, min_delta_pp: float
) -> tuple[GateResult | WithheldResult, dict[str, list[str]], dict[str, list[str]]]:
    """The answer-quality gate of B against A. Its run health counts every question either
    arm's rows show is judged, so one broken in both arms or labelled in neither stays in
    the broken share or reads unfinished. The one question the rows cannot show is one
    without gold evidence whose every trial broke before the judge in both arms: it leaves
    the inventory and both broken shares."""
    la, lb = _labels(a), _labels(b)
    judged = a.judged | b.judged
    result = paired_gate(
        la,
        lb,
        clusters={**a.clusters, **b.clusters},
        band_pp=band_pp,
        min_delta_pp=min_delta_pp,
        calibration=m.calibration,
        resamples=RULES.resamples,
        seed=RULES.seed,
        expected=sorted(judged),
        broken_a={c: r for c, r in a.broken.items() if c in judged},
        broken_b={c: r for c, r in b.broken.items() if c in judged},
        confirm_few_clusters=FEW_CLUSTERS,
    )
    return result, la, lb


def _usable(a: _Arm, b: _Arm) -> int:
    """The judged questions a gate of A and B compares: labelled and unbroken in both."""
    la, lb = _labels(a), _labels(b)
    return sum(1 for c in la.keys() & lb.keys() if c not in a.broken and c not in b.broken)


Null = Callable[[], tuple[float, int] | None]  # the A/A arm's null band and its n, read lazily


def _aa_null(m: Manifest, b: _Arm, aa: _Arm | None) -> tuple[float, int] | None:
    """The A/A arm's null band and its n: B against the A/A arm over the A/A arm's
    questions. One per cohort, whichever arm B is then gated against."""
    if aa is None or not aa.ok:
        return None
    result, _, _ = _quality_gate(
        m, b.on(aa.clusters.keys()), aa, band_pp=DEFAULT_BAND_PP, min_delta_pp=0.0
    )
    if isinstance(result, WithheldResult) or result.n == 0:
        return None
    return band_from_null(result), result.n


def _band(null: tuple[float, int] | None, n: int) -> float:
    """The A/A null band scaled from its n to the gate's: √(n_AA ÷ n)."""
    if null is None or n == 0:
        return DEFAULT_BAND_PP
    band, n_aa = null
    return round(band * math.sqrt(n_aa / n), 2)


def _quality(m: Manifest, a: _Arm, b: _Arm, null: Null, j: float | None) -> dict[str, Any]:
    """The answer-quality gate of B against A under the A/A arm's band. Under a judge
    below the floor no gate runs, the band's neither."""
    assert m.plan is not None
    if j is None or j < RULES.j_floor:
        return {"verdict": "withheld", "reason": "no gate runs under this judge"}
    band_pp = _band(null(), _usable(a, b))
    result, la, lb = _quality_gate(m, a, b, band_pp=band_pp, min_delta_pp=-m.plan.margin_pp)
    if isinstance(result, WithheldResult):
        return {"verdict": "withheld", "reason": result.reason, "excluded": result.excluded}
    return {
        "verdict": result.verdict,
        "reason": result.reason,
        "n": result.n,
        "clusters": result.clusters,
        "delta_pp": result.delta_pp,
        "lb_pp": result.lb_pp,
        "ub_pp": result.ub_pp,
        "calibrated": None
        if result.calibration is None
        else {k: result.calibration[k] for k in ("delta_pp", "lb_pp", "ub_pp")},
        "margin_pp": m.plan.margin_pp,
        "band_pp": round(band_pp, 2),
        "excluded": result.excluded,
        # the fewest judged trials of a compared question, per arm
        "trials": {
            "a": min((len(la[c]) for c in result.keys), default=0),
            "b": min((len(lb[c]) for c in result.keys), default=0),
        },
    }


def _cost_of_pass(a: _Arm, b: _Arm) -> dict[str, Any]:
    """ln(cop_B) − ln(cop_A), cop = (model cost + Loom cost) / correct trials, over the
    judged questions both arms answered, by a cluster bootstrap of the statistic."""
    rows, clusters, bases = [], [], []
    for case in sorted(a.ok.keys() & b.ok.keys()):
        ra = [r for r in a.ok[case] if r.label]
        rb = [r for r in b.ok[case] if r.label]
        if not ra or not rb:
            continue
        rows.append((_spend(ra), _correct(ra), _spend(rb), _correct(rb)))
        clusters.append(b.clusters[case])
        bases += [r.model_cost_basis for r in (*ra, *rb)]
    basis = _basis(bases)
    if not rows:
        return _not_measured("no judged question in both arms", basis=basis)

    def log_ratio(drawn: Sequence[tuple[float, int, float, int]]) -> float | None:
        spend_a, correct_a, spend_b, correct_b = (sum(col) for col in zip(*drawn, strict=True))
        if not (correct_a and correct_b and spend_a > 0 and spend_b > 0):
            return None
        return math.log(spend_b / correct_b) - math.log(spend_a / correct_a)

    try:
        res = bootstrap_statistic(
            rows, log_ratio, clusters, resamples=RULES.resamples, seed=RULES.seed
        )
    except ValueError as e:
        return _not_measured(f"{e}: too few correct trials", basis=basis)
    return {
        **_ratio_cell(res.value, res.lb, res.ub),
        "n": res.n,
        "clusters": res.clusters,
        "basis": basis,
    }


def _spend(rows: Sequence[Row]) -> float:
    return sum(r.model_cost_usd + r.loom_cost_usd for r in rows)


def _correct(rows: Sequence[Row]) -> int:
    return sum(r.label == "CORRECT" for r in rows)


def _worker_share(m: Manifest) -> float:
    """Loom's background cost per question, when it is a result (not modelled)."""
    w = m.worker_cost
    if w is None or w.basis == "modelled" or not w.questions:
        return 0.0
    return w.usd / w.questions


def _pair(
    m: Manifest, base: str, a: _Arm, b: _Arm, *, null: Null, j: float | None
) -> dict[str, Any]:
    """B against one per-system arm on every measure."""
    tokens_basis = _basis(
        r.tokens_basis for arm in (a, b) for rows in arm.ok.values() for r in rows
    )
    worker = _worker_share(m)
    definitions = _pairs(a, b, _definitions_per_call)
    first = _timing(a, b, _first_evidence, "no_first_evidence")
    if "not_measured" not in first:
        first["basis"] = {
            side: sorted(
                {
                    r.first_evidence_basis
                    for case in a.ok.keys() & b.ok.keys()
                    for r in arm.ok[case]
                    if _first_evidence(r) is not None
                }
            )
            for side, arm in (("a", a), ("b", b))
        }
    selection = _pairs(
        a, b, lambda r: None if r.selection_error is None else float(r.selection_error)
    )
    return {
        "tokens": {**_log_ratio(_pairs(a, b, _tokens), "zero_tokens"), "basis": tokens_basis},
        "definitions": {
            **_log_ratio(definitions),
            **(_spread(definitions) if definitions.a else {}),
            "count": {
                side: round(
                    statistics.fmean(r.definitions_count for rows in arm.ok.values() for r in rows),
                    1,
                )
                if arm.ok
                else None
                for side, arm in (("a", a), ("b", b))
            },
        },
        "calls_turns": {
            "tool_calls": _difference(_pairs(a, b, lambda r: r.tool_calls), 2),
            "model_calls": _difference(_pairs(a, b, lambda r: r.model_calls), 2),
            "calls_per_turn": _difference(
                _pairs(a, b, lambda r: r.tool_calls / r.tool_turns if r.tool_turns else None), 2
            ),
        },
        "first_evidence_time": first,
        "answer_time": _timing(a, b, lambda r: r.answer_ms, "no_value"),
        "quality": _quality(m, a, b, null, j),
        "cost_of_pass": _cost_of_pass(a, b),
        "upstream_calls": _difference(_pairs(a, b, lambda r: r.upstream_calls), 2),
        "selection_errors": {
            "a": _share(selection.a, selection.clusters),
            "b": _share(selection.b, selection.clusters),
            "diff": _difference(selection),
        },
        "loom_cost": {
            **_difference(
                _pairs(
                    a,
                    b,
                    lambda r: r.loom_cost_usd + (0.0 if r.arm in BASELINE_ARMS else worker),
                ),
                6,
            ),
            "basis": m.worker_cost.basis if worker and m.worker_cost else "measured",
        },
        "cost_per_answer": {"a": _cost_per_answer(a), "b": _cost_per_answer(b)},
    }


def _definitions_per_call(row: Row) -> float | None:
    return row.tokens_by_part.get("definitions", 0) / row.model_calls if row.model_calls else None


def _cost_per_answer(arm: _Arm) -> float | None:
    """The arm's mean spend per ok trial; None without one."""
    spend = [_spend([r]) for rows in arm.ok.values() for r in rows]
    return round(statistics.fmean(spend), 6) if spend else None


def _share(values: Sequence[float], clusters: Sequence[str]) -> dict[str, Any]:
    if not values:
        return _not_measured("no question with gold evidence in reach in both arms")
    boot = _boot(values, clusters)
    return {"share": round(boot.mean, 4), "lb": round(boot.lb, 4), "ub": round(boot.ub, 4)}


# ---------------------------------------------------------------- cohorts


def _tokens(row: Row) -> float:
    return row.tokens_uncached + row.tokens_cache_write + row.tokens_cache_read + row.tokens_output


def _main_cohorts(decomposition: Sequence[CohortComponents]) -> tuple[set[str], str]:
    """The fewest cohorts carrying at least `RULES.main_spend` of the decomposition's
    spend, and why a cohort outside them is not gated; none while a cohort's spend is
    unknown."""
    if any(c.spend_share is None for c in decomposition):
        return set(), "a cohort's spend share is unknown, so no cohort is main"
    main: set[str] = set()
    carried = 0.0
    for c in sorted(decomposition, key=lambda c: (-(c.spend_share or 0.0), c.cohort)):
        if carried >= RULES.main_spend - 1e-9:
            break
        main.add(c.cohort)
        carried += c.spend_share or 0.0
    return main, "outside the main cohorts"


def _unscored(
    m: Manifest, cohort: str, arm: str, view: _Arm | None, *, ablation: bool = False
) -> dict[str, Any] | None:
    """Why an arm's numbers may not print, or None: nothing of an arm whose proof failed
    is printed, nor the score of an ablation whose guard refused too many questions."""
    proof = m.proofs.get((cohort, arm))
    if proof is not None and not proof.proved:
        return {"no_score": "proof failed"}
    if ablation and proof is not None and not _interpretable(proof):
        return {"not_interpretable": proof.guard_refused_share}
    if view is None:
        return _not_measured(f"{arm} did not run")
    return {"no_score": "no proof"} if proof is None else None


def _interpretable(proof: Proof) -> bool:
    share = proof.guard_refused_share
    return proof.interpretable and (share is None or share <= RULES.guard_refused_max)


def held_back_comparison(m: Manifest, cohort: str) -> dict[str, Any] | None:
    """B against the randomized held-back A0 arm on each unit's token cost and its time to
    answer: the ratio of the arms' unit means, each arm resampled from its own units. The
    units are different conversations or runs, so nothing is paired. An arm below
    `RULES.min_units` prints its mean and gives no bound."""
    entry = m.held_back.get(cohort)
    if entry is None:
        return None
    if entry.cannot_split:
        return {"cannot_split": entry.cannot_split}
    units = {
        arm: sorted((u for u in entry.units if u.arm == arm), key=lambda u: u.unit)
        for arm in (A0, B)
    }
    counts = {arm: len(v) for arm, v in units.items()}
    cell: dict[str, Any] = {"units": counts, "gated": min(counts.values()) >= RULES.min_units}
    measures: tuple[tuple[str, Callable[[HeldBackUnit], float | None]], ...] = (
        ("tokens", lambda u: u.token_cost_usd),
        ("answer_time", lambda u: u.answer_ms),
    )
    for key, of in measures:
        drawn = {arm: [of(u) for u in v] for arm, v in units.items()}
        values = {arm: [x for x in xs if x is not None] for arm, xs in drawn.items()}
        if not all(drawn.values()):
            cell[key] = _not_measured("an arm has no unit")
        elif any(None in xs for xs in drawn.values()):
            cell[key] = _not_measured("unpriced units in the held-back window")
        elif not cell["gated"]:
            cell[key] = {
                "reported": {arm: round(statistics.fmean(v), 6) for arm, v in values.items()}
            }
        else:
            try:
                boot = two_sample_ratio_bootstrap(
                    values[B],
                    [u.unit for u in units[B]],
                    values[A0],
                    [u.unit for u in units[A0]],
                    resamples=RULES.resamples,
                    seed=RULES.seed,
                )
            except ValueError as e:
                cell[key] = _not_measured(str(e))
                continue
            cell[key] = {
                "ratio": round(boot.mean, 4),
                "lb": round(boot.lb, 4),
                "ub": round(boot.ub, 4),
                "delta_pct": round((boot.mean - 1) * 100, 2),
            }
    return cell


def guard_bounds(c: Mapping[str, Any]) -> dict[str, float | None]:
    """The upper bounds the cutover guard reads: the replay's B/A0 tokens per question and
    time to answer, and the held-back comparison's when it gates."""
    pair = c.get("pairs", {}).get(A0, {})
    bounds = {k: pair.get(k, {}).get("ub") for k in ("tokens", "answer_time")}
    held = c.get("held_back") or {}
    if held.get("gated"):
        bounds |= {f"held_back_{k}": held.get(k, {}).get("ub") for k in ("tokens", "answer_time")}
    return bounds


def guard_failed(c: Mapping[str, Any]) -> bool | None:
    """Whether an upper bound the guard reads is not below 1; None when one is missing."""
    bounds = guard_bounds(c)
    known = [b for b in bounds.values() if b is not None]
    if len(known) < len(bounds):
        return None
    return any(b >= 1 for b in known)


def cost_sentence(c: Mapping[str, Any]) -> int:
    """The first cost sentence that applies; upper bounds decide, never a point."""
    verdicts = c["verdicts"]
    if any(verdicts.get(f"quality:{arm}", {}).get("verdict") != "pass" for arm in BASELINE_ARMS):
        return 1
    if guard_failed(c) is not False:  # a missing bound holds the cohort, and the lint says so
        return 2
    ub = c["pairs"][A5].get("cost_of_pass", {}).get("ub")
    return 3 if ub is not None and ub <= 1 - RULES.saving_bound else 4


def time_sentence(c: Mapping[str, Any]) -> int:
    """The first time sentence that applies; upper bounds decide, never a point. A missing
    bound falls through to the last sentence, and the lint withholds it
    (`time_verdict_basis`)."""
    answer = c["pairs"][A5].get("answer_time", {})
    if answer.get("ub") is not None and answer["ub"] < 1:
        return 1
    p95 = answer.get("p95_ratio", {}).get("ub")
    return 2 if p95 is not None and p95 <= RULES.p95_guard else 3


def _addressable(
    comp: CohortComponents | None, b: _Arm, arms: Mapping[str, _Arm], cells: Mapping[str, Any]
) -> dict[str, Any]:
    """The share of B's tokens and time the levers address: each cut is 1 − B's mean over
    the ablation arm's on the questions both answered, weighted by the A0 shares."""
    if comp is None:
        return _not_measured("no decomposition of the cohort")
    for arm in ADDRESSABLE_ARMS:
        cell = cells.get(arm)
        if cell is None:
            return _not_measured(f"{arm} did not run")
        if "tokens" not in cell:
            return _not_measured(f"{arm}: {_cell(cell)}")
    levers: tuple[tuple[str, Callable[[Row], float]], ...] = (
        ("b_snippet", lambda r: r.tokens_by_part.get("tool_results", 0)),
        ("b_rank", lambda r: r.tool_turns),
        ("b_fanout", lambda r: r.tool_time_critical_ms),
    )
    cuts = []
    for arm, of in levers:
        p = _pairs(arms[arm], b, of)
        if not sum(p.a):
            return _not_measured(f"{arm} has nothing to compare on the questions B answered")
        cuts.append(1 - sum(p.b) / sum(p.a))
    s = comp.shares
    share = (
        s.get("tool_results", 0.0) * cuts[0]
        + (s.get("output", 0.0) + s.get("history", 0.0)) * cuts[1]
        + s.get("index_tool_time", 0.0) * cuts[2]
    )
    return {
        "share": round(share, 4),
        **{
            k: round(v, 4)
            for k, v in zip(("compaction", "turn_cut", "critical_cut"), cuts, strict=True)
        },
    }


def _decomposition(comp: CohortComponents | None) -> dict[str, Any] | None:
    if comp is None:
        return None
    return {
        "window_start": _iso(comp.window_start),
        "window_end": _iso(comp.window_end),
        "units": comp.units,
        "basis": comp.tokens_basis,
        "models": [name for name, _, _ in comp.models],
        "prompt_versions": [name for name, _, _ in comp.prompt_versions],
        "per_question": {
            k: None if (v := comp.per_question.get(k)) is None else round(v, 2)
            for k in PER_QUESTION
        },
    }


def _after_cutover(
    m: Manifest, name: str, comp: CohortComponents | None, live: Mapping[str, Any]
) -> dict[str, Any]:
    """The fallback rate per integration and week, upstream calls per question, and the
    decomposition before and after the cutover."""
    out: dict[str, Any] = {"notices": []}
    if comp is None:
        missing = _not_measured("no decomposition of the cohort")
        return {**out, "fallback_rate": missing, "upstream_calls": missing, "before_after": missing}
    if comp.integrations is None:
        out["fallback_rate"] = _not_measured("the decomposition ran without --integration-map")
    elif not comp.integrations:
        out["fallback_rate"] = _not_measured(
            "the integration map names no integration of the cohort"
        )
    else:
        weeks = [
            {
                "integration": integration,
                "week": week.isoformat(),
                "fallback": fallback,
                "in_scope": in_scope,
                "lookups": lookups,
                "rate": round(fallback / in_scope, 4) if in_scope else None,
            }
            for integration in sorted(comp.integrations)
            for week, (fallback, in_scope, lookups) in sorted(
                comp.integrations[integration].items()
            )
        ]
        out["fallback_rate"] = {"weeks": weeks}
        out["notices"] = [
            f"Fallback rate is {w['rate'] * 100:.1f}% for {w['integration']} in the week of "
            f"{w['week']}: its cutover is reopened."
            for w in weeks
            if w["rate"]
        ]
    per_system = sum(
        comp.tool_calls_by_class.get(k, 0) for k in ("consumer_read", "consumer_write")
    )
    out["upstream_calls"] = {
        "per_system": round(per_system / comp.units, 4) if comp.units else None,
        "live_legs": live,
    }
    out["before_after"] = _before_after(m, name, comp)
    return out


def _before_after(m: Manifest, name: str, comp: CohortComponents) -> dict[str, Any]:
    if m.baseline_report is None:
        return _not_measured("no stored baseline report")
    before = next(
        (
            c.get("decomposition")
            for c in m.baseline_report.get("cohorts") or ()
            if c.get("cohort") == name
        ),
        None,
    )
    if not before:
        return _not_measured("the baseline report has no decomposition of the cohort")
    after = _decomposition(comp) or {}
    figures = {}
    for key in PER_QUESTION:
        was, now = before.get("per_question", {}).get(key), after["per_question"][key]
        figures[key] = {
            "before": was,
            "after": now,
            "delta_pct": round((now / was - 1) * 100, 2) if was and now is not None else None,
        }
    return {
        "figures": figures,
        "basis": {"before": before.get("basis"), "after": comp.tokens_basis},
    }


def _cohort(
    m: Manifest,
    name: str,
    plan: CohortPlan | None,
    comp: CohortComponents | None,
    outside: str,
    rows: Mapping[tuple[str, str], Sequence[Row]],
    j: float | None,
    live: Mapping[str, Any],
) -> dict[str, Any]:
    """One cohort's section. `outside` says why it is not a main cohort, '' when it is."""
    units = plan.units if plan else comp.units if comp else 0
    not_gated = ""
    if m.step.kind == "baseline":
        not_gated = "a baseline gives no verdict"
    elif outside:
        not_gated = outside
    elif units < RULES.min_units:
        not_gated = f"{units} units, below {RULES.min_units}"
    c: dict[str, Any] = {
        "cohort": name,
        "guarded": plan is not None and plan.guarded,
        "answer_app": plan is not None and not plan.guarded,
        "can_split_traffic": plan is not None and plan.can_split_traffic,
        "main": not outside,
        "units": units,
        "gated": not not_gated,
        "not_gated": not_gated,
        "spend_share": None
        if comp is None or comp.spend_share is None
        else round(comp.spend_share, 4),
        "traffic_share": None if comp is None else round(comp.traffic_share, 4),
        "decomposition": _decomposition(comp),
        "lever_caps": None
        if comp is None
        else {
            k: round(comp.shares.get(k, 0.0), 4)
            for k in ("definitions", "tool_results", "history", "output", "tool_time")
        },
        "arm_figures": {},
        "pairs": {},
        "attribution": {},
        "addressable_share": None,
        "held_back": None,
        "after_cutover": None,
        "verdicts": {},
    }
    if plan is None or m.plan is None:
        return c
    present = sorted({arm for cohort, arm in (*rows, *m.proofs) if cohort == name})
    arms = {
        arm: _arm(rows.get((name, arm), ()), [m.proofs.get((name, arm))])
        for arm in present
        if (name, arm) in rows
    }
    if m.step.kind == "baseline":  # A0's own figures: no B column, no verdict
        c["arm_figures"][A0] = _unscored(m, name, A0, arms.get(A0)) or _arm_figures(arms[A0])
        return c
    b = arms.get(B)
    null = functools.cache(lambda: None if b is None else _aa_null(m, b, arms.get(AA)))
    for base in BASELINE_ARMS:
        c["pairs"][base] = (
            _unscored(m, name, B, b)
            or _unscored(m, name, base, arms.get(base))
            or _pair(m, base, arms[base], arms[B], null=null, j=j)
        )
    for arm in present:
        if arm in (A0, A5, B, AA):
            continue
        c["attribution"][arm] = (
            _unscored(m, name, B, b)
            or _unscored(m, name, arm, arms.get(arm), ablation=True)
            or {"tokens": _log_ratio(_pairs(arms[B], arms[arm], _tokens), "zero_tokens")}
        )
    c["addressable_share"] = (
        _not_measured("b did not run")
        if b is None
        else _addressable(comp, b, arms, c["attribution"])
    )
    if m.step.kind == "after_cutover":
        if plan.guarded and c["main"]:
            c["held_back"] = held_back_comparison(m, name)
        c["after_cutover"] = _after_cutover(m, name, comp, live)
    if c["gated"]:
        verdicts: dict[str, Any] = {}
        for base in BASELINE_ARMS if plan.guarded else (A0,):
            pair = c["pairs"][base]
            quality = pair.get("quality") or {"verdict": "withheld", "reason": _cell(pair)}
            verdicts[f"quality:{base}"] = {
                "verdict": quality["verdict"],
                "reason": quality["reason"],
            }
        c["verdicts"] = verdicts
        if plan.guarded:
            cost, time = cost_sentence(c), time_sentence(c)
            verdicts["cost"] = {"sentence": cost, "text": COST_SENTENCES[cost - 1]}
            verdicts["time"] = {"sentence": time, "text": TIME_SENTENCES[time - 1]}
    return c


def _arm_figures(arm: _Arm) -> dict[str, Any]:
    """One arm's own figures over its answered questions, for a report that compares
    nothing: each measure's mean per question, and the times' p50 and p95."""
    if not arm.ok:
        return _not_measured("no ok trial")

    def values(of: Callable[[Row], float | None]) -> list[float]:
        return [v for rows in arm.ok.values() if (v := _value(rows, of)) is not None]

    def mean(of: Callable[[Row], float | None]) -> float | None:
        xs = values(of)
        return round(statistics.fmean(xs), 2) if xs else None

    def spread(of: Callable[[Row], float | None]) -> dict[str, float] | None:
        xs = values(of)
        return (
            {f"p{round(q * 100)}": round(_quantile(xs, q), 1) for q in (0.5, 0.95)} if xs else None
        )

    return {
        "n": len(arm.ok),
        "tokens": mean(_tokens),
        "definitions": mean(_definitions_per_call),
        "model_calls": mean(lambda r: r.model_calls),
        "tool_calls": mean(lambda r: r.tool_calls),
        "first_evidence_time": spread(_first_evidence),
        "answer_time": spread(lambda r: r.answer_ms),
        "cost_per_answer": _cost_per_answer(arm),
        "basis": _basis(r.tokens_basis for rows in arm.ok.values() for r in rows),
    }


def _judge_j(m: Manifest) -> tuple[float | None, str]:
    """The label judge's Youden J: the run's calibration, else the plan's."""
    if m.calibration is not None:
        return round(m.calibration.youden, 4), "calibration"
    if m.plan is not None and m.plan.judge_youden_j is not None:
        return m.plan.judge_youden_j, "plan"
    return None, ""


def _deployment(m: Manifest) -> dict[str, Any]:
    """The after-cutover figures read deployment-wide."""
    return {
        "identity_skips": _identity_skips(m.live_legs),
        "stale_hit_rate": _stale_hit_rate(m.stale_hits),
        "loom_cost": _background_cost(m.worker_cost),
        "trend": None if m.rollup is None else _trend(m.rollup.get("rows") or []),
    }


def _identity_skips(legs: LiveLegs | None) -> dict[str, Any]:
    if legs is None:
        return _not_measured("no live_legs file in the manifest")
    total = sum(legs.legs.values())
    if not total:
        return _not_measured("no live leg in the window")
    skipped = sum(legs.legs.get(k, 0) for k in IDENTITY_SKIPS)
    return {
        "share": round(skipped / total, 4),
        "skipped": skipped,
        "legs": total,
        "window": _window(legs),
    }


def _stale_hit_rate(hits: StaleHits | None) -> dict[str, Any]:
    if hits is None:
        return _not_measured("no stale-hit sample in the manifest")
    if not hits.sampled:
        return _not_measured("the sample holds no hit")
    return {
        "rate": round(hits.stale / hits.sampled, 4),
        "stale": hits.stale,
        "sampled": hits.sampled,
        "window": _window(hits),
    }


def _background_cost(worker: WorkerCost | None) -> dict[str, Any]:
    if worker is None or not worker.questions:
        return _not_measured("no worker cost in the manifest")
    return {
        "per_question": round(worker.usd / worker.questions, 6),
        "questions": worker.questions,
        "basis": worker.basis,
        "window": _window(worker),
    }


def _trend(rows: Sequence[Mapping[str, Any]]) -> dict[str, float | None]:
    """The turn roll-up's mean response tokens and time to first evidence: estimates, for
    trend only."""
    out: dict[str, float | None] = {}
    for key in ("response_tokens", "first_evidence_ms"):
        values = [r[key] for r in rows if r.get(key) is not None]
        out[key] = round(statistics.fmean(values), 1) if values else None
    return out


def _modelled(m: Manifest, cohorts: Sequence[Mapping[str, Any]]) -> list[str]:
    """Modelled figures, printed apart from the results."""
    out = []
    w = m.worker_cost
    if w is not None and w.basis == "modelled" and w.questions:
        out.append(
            f"worker cost per question: ${w.usd / w.questions:.4f} over {w.questions} questions"
        )
    for c in cohorts:
        for base, pair in c["pairs"].items():
            for key, cell in pair.items():
                if isinstance(cell, dict) and cell.get("basis") == "modelled":
                    shown = {k: v for k, v in cell.items() if k != "basis"}
                    out.append(f"{NAMES[key]}, {c['cohort']}, B vs {base.upper()}: {_cell(shown)}")
    return out


def compute(m: Manifest) -> dict[str, Any]:
    """The report before the lint: every figure, verdict and trigger, as report.json
    holds it."""
    j, j_source = _judge_j(m)
    rows: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for r in (*m.rows, *m.aa_rows):
        rows[r.cohort, r.arm].append(r)
    plans = {c.cohort: c for c in m.plan.cohorts} if m.plan else {}
    comps = {c.cohort: c for c in m.decomposition}
    main, outside = _main_cohorts(m.decomposition)
    live = _live_legs(m.live_legs, m.decomposition)
    cohorts = [
        _cohort(
            m,
            name,
            plans.get(name),
            comps.get(name),
            "" if name in main else outside,
            rows,
            j,
            live,
        )
        for name in sorted(plans.keys() | comps.keys())
    ]
    report: dict[str, Any] = {
        "step": {"name": m.step.name, "kind": m.step.kind, "started_at": _iso(m.step.started_at)},
        "rules": {
            **{k: v for k, v in dataclasses.asdict(RULES).items() if k != "decomposition_max_age"},
            "decomposition_max_age_days": RULES.decomposition_max_age.days,
        },
        "judge": {"j": j, "source": j_source},
        "cohorts": cohorts,
        "deployment": _deployment(m) if m.step.kind == "after_cutover" else None,
        "modelled": _modelled(m, cohorts),
        "lint": [],
    }
    report["triggers"] = [
        {
            "id": t.id,
            "name": NAMES[t.id],
            "statement": t.statement,
            **dataclasses.asdict(t.evaluate(m, report)),
        }
        for t in TRIGGERS
    ]
    return report


def _live_legs(legs: LiveLegs | None, decomposition: Sequence[CohortComponents]) -> dict[str, Any]:
    """The legs that ran per decomposition question, deployment-wide. A leg count over
    other days than the decomposition's questions would scale the figure by the ratio of
    the two windows, so it is measured only when both cover the same UTC days."""
    if legs is None:
        return _not_measured("no live_legs file in the manifest")
    units = sum(c.units for c in decomposition)
    if not units:
        return _not_measured("the decomposition holds no question")
    window = _days(legs.window_start, legs.window_end)
    questions = _days(
        min(c.window_start for c in decomposition), max(c.window_end for c in decomposition)
    )
    if window != questions:
        return _not_measured(
            f"the live_legs window covers {_days_text(window)}, the decomposition "
            f"{_days_text(questions)}"
        )
    ran = sum(n for key, n in legs.legs.items() if not key.startswith("skipped:"))
    return {"per_question": round(ran / units, 4), "window": _window(legs)}


def _days(start: datetime, end: datetime) -> tuple[date, date]:
    """The first and last UTC day a window covers; an end at midnight closes the day before."""
    return start.date(), max(start, end - timedelta(microseconds=1)).date()


def _days_text(days: tuple[date, date]) -> str:
    return f"{days[0].isoformat()} to {days[1].isoformat()}"


def _window(saved: LiveLegs | StaleHits | WorkerCost) -> list[str]:
    """A saved count's window, printed beside its figure."""
    return [_iso(saved.window_start), _iso(saved.window_end)]


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- triggers


@dataclasses.dataclass(frozen=True, slots=True)
class TriggerState:
    state: Literal["met", "not met", "not measurable"]
    figure: str
    reason: str


@dataclasses.dataclass(frozen=True, slots=True)
class Trigger:
    id: str  # a key of NAMES
    statement: str
    evaluate: Callable[[Manifest, Mapping[str, Any]], TriggerState]


def _unmeasurable(reason: str) -> TriggerState:
    return TriggerState("not measurable", "", reason)


def _state(met: bool, figure: str) -> TriggerState:
    return TriggerState("met" if met else "not met", figure, "")


def _proved_arm(m: Manifest, arm: str, beside: str = B) -> _Arm | None:
    """An arm's rows over every cohort whose proofs of it, of B and of `beside` passed:
    a gate of two arms reads only the cohorts where both ran."""

    def proved(cohort: str, of: str) -> bool:
        return (p := m.proofs.get((cohort, of))) is not None and p.proved

    cohorts = {
        c for c, a in m.proofs if a == arm and proved(c, arm) and proved(c, B) and proved(c, beside)
    }
    rows = [r for r in (*m.rows, *m.aa_rows) if r.arm == arm and r.cohort in cohorts]
    if not rows:
        return None
    return _arm(rows, [m.proofs[c, arm] for c in sorted(cohorts)], pooled=True)


def _dependent_chain(m: Manifest, r: Mapping[str, Any]) -> TriggerState:
    main = {c["cohort"] for c in r["cohorts"] if c["main"]}
    measured = sorted(
        ((c.dependent_chain_turns or 0) / c.live_query_turns, c.cohort)
        for c in m.decomposition
        if c.cohort in main and c.live_query_turns is not None and c.live_query_turns >= CHAIN_TURNS
    )
    if not measured:
        return _unmeasurable(f"no main cohort has {CHAIN_TURNS} live-query turns")
    share, cohort = measured[-1]
    return _state(share >= CHAIN_SHARE, f"{share * 100:.1f}% of live-query turns in {cohort}")


def _failure_share(arm: _Arm, cases: Sequence[str]) -> float:
    labels = _labels(arm)
    return sum(majority_label(labels[c]) != "CORRECT" for c in cases) / len(cases)


def _hops(arm: _Arm) -> dict[str, str]:
    return {case: rows[0].hop for case, rows in arm.ok.items()}


def _selection_failure(m: Manifest, r: Mapping[str, Any]) -> TriggerState:
    b = _proved_arm(m, B)
    if b is None:
        return _unmeasurable("no proved B arm in this report")
    judged = sorted(_labels(b))
    hops = _hops(b)
    multi = [c for c in judged if hops[c] != "single"]
    if len(judged) < JUDGED_MIN:
        return _unmeasurable(f"{len(judged)} judged questions; the floor is {JUDGED_MIN}")
    values = {
        case: v
        for case, rows in b.ok.items()
        if (
            v := _value(
                rows,
                lambda row: None if row.selection_error is None else float(row.selection_error),
            )
        )
        is not None
    }
    figures, met = [], False
    if values:
        share = _share(list(values.values()), [b.clusters[c] for c in values])
        figures.append(
            f"selection errors {share['share'] * 100:.1f}% (lower bound {share['lb'] * 100:.1f}%)"
        )
        met = share["lb"] >= SELECTION_LB
    if len(multi) >= MULTI_HOP_MIN:
        failure = _failure_share(b, multi)
        figures.append(f"multi-hop failure {failure * 100:.1f}% of {len(multi)}")
        met = met or failure >= MULTI_HOP_FAILURE
    else:
        figures.append(
            f"multi-hop not measurable: {len(multi)} questions, the floor is {MULTI_HOP_MIN}"
        )
    return _state(met, "; ".join(figures))


def _linked_failure(m: Manifest, r: Mapping[str, Any]) -> TriggerState:
    b = _proved_arm(m, B)
    if b is None:
        return _unmeasurable("no proved B arm in this report")
    hops = _hops(b)
    judged = sorted(_labels(b))
    linked = [c for c in judged if hops[c] == "linked_multi"]
    single = [c for c in judged if hops[c] == "single"]
    if len(linked) < LINKED_MIN or len(single) < SINGLE_HOP_MIN:
        return _unmeasurable(
            f"{len(linked)} linked multi-hop and {len(single)} single-hop questions; the floors "
            f"are {LINKED_MIN} and {SINGLE_HOP_MIN}"
        )
    failure = _failure_share(b, linked)
    return _state(
        failure >= LINKED_FAILURE,
        f"{failure * 100:.1f}% of {len(linked)} linked multi-hop questions",
    )


def _semantic_recall(m: Manifest, r: Mapping[str, Any]) -> TriggerState:
    classes = m.replay_classes
    if classes is None:
        return _unmeasurable("no per-class recall results in the manifest")
    if m.plan is None:
        return _unmeasurable("no plan states the margin the identifier class must stay within")
    semantic, identifier = classes.get("semantic"), classes.get("identifier")
    if semantic is None or identifier is None or min(semantic.n, identifier.n) < CLASS_MIN:
        sizes = [0 if c is None else c.n for c in (semantic, identifier)]
        return _unmeasurable(
            f"{sizes[0]} semantic and {sizes[1]} identifier queries; the floor is {CLASS_MIN} "
            "per class"
        )
    gain, keeps = semantic.lb_pp >= SEMANTIC_GAIN_PP, identifier.lb_pp > -m.plan.margin_pp
    return _state(
        gain and keeps,
        f"semantic {semantic.delta_pp:+.1f} points (lower bound {semantic.lb_pp:+.1f}); "
        f"identifier {identifier.delta_pp:+.1f} points (lower bound {identifier.lb_pp:+.1f})",
    )


def _batched_saving(m: Manifest, r: Mapping[str, Any]) -> TriggerState:
    tagged = sorted(
        a for a, tags in (m.plan.arm_tags if m.plan else {}).items() if BATCHED_TAG in tags
    )
    if not tagged:
        return _unmeasurable(f"no arm tagged {BATCHED_TAG}: the prototype is not in this run")
    b = _proved_arm(m, B)
    figures, met, measured = [], False, False
    for arm in tagged:
        x = _proved_arm(m, arm)
        if b is None or x is None:
            figures.append(f"{arm}: no proved rows beside B")
            continue
        tokens = _positive(_pairs(b, x, _tokens), "zero_tokens")
        logs = [math.log(v) - math.log(u) for u, v in zip(tokens.a, tokens.b, strict=True)]
        need = (
            math.ceil(RULES.time_z**2 * statistics.variance(logs) / math.log(BATCHED_CUT) ** 2)
            if len(logs) > 1
            else 2
        )
        if len(logs) < need:
            figures.append(
                f"{arm}: {len(logs)} paired questions; a {1 - BATCHED_CUT:.0%} cut at this "
                f"spread needs {need}"
            )
            continue
        measured = True
        cells = {
            "tokens": _mean_log_ratio(tokens),
            "calls": _log_ratio(_pairs(b, x, lambda row: row.tool_calls)),
            "turns": _log_ratio(_pairs(b, x, lambda row: row.model_calls)),
        }
        bounds = {k: cell["ub"] for k, cell in cells.items() if "ub" in cell}
        met = met or any(ub <= BATCHED_CUT for ub in bounds.values())
        figures.append(
            f"{arm}: upper bounds " + ", ".join(f"{k} {ub:.3f}" for k, ub in bounds.items())
        )
    if not measured:
        return _unmeasurable("; ".join(figures))
    return _state(met, "; ".join(figures))


def _table_quality(m: Manifest, r: Mapping[str, Any]) -> TriggerState:
    j, _ = _judge_j(m)
    if m.plan is None or not any(a == TABLE_ARM for _, a in m.proofs):
        return _unmeasurable(f"no {TABLE_ARM} arm in this run")
    if j is None or j < RULES.j_floor or m.plan.margin_pp not in RULES.margins_pp:
        return _unmeasurable("no judge J at the floor, or no margin of the rule")
    if not all(p.proved for (_, a), p in m.proofs.items() if a == TABLE_ARM):
        return _state(False, f"the {TABLE_ARM} proof failed")
    b, table = _proved_arm(m, B, beside=TABLE_ARM), _proved_arm(m, TABLE_ARM)
    if b is None or table is None:
        return _unmeasurable(f"no proved {TABLE_ARM} rows beside B")
    need = judged_set_size(j, m.plan.margin_pp)
    result, _, lt = _quality_gate(
        m, b, table, band_pp=DEFAULT_BAND_PP, min_delta_pp=-m.plan.margin_pp
    )
    if isinstance(result, WithheldResult):
        return _unmeasurable(f"the gate is withheld: {result.reason}")
    trials = sum(len(lt[c]) for c in result.keys)
    if result.n < need or trials < need * RULES.trials:
        return _unmeasurable(
            f"{result.n} judged questions and {trials} trials; the floor is {need} and "
            f"{need * RULES.trials}"
        )
    return _state(
        result.verdict == "pass",
        f"{result.verdict}: {result.delta_pp:+.1f} points (95% CI {result.lb_pp:+.1f} to "
        f"{result.ub_pp:+.1f})",
    )


TRIGGERS: Final = (
    Trigger(
        "dependent_chain_share",
        "Dependent-chain turns are at least 20% of a main cohort's live-query turns.",
        _dependent_chain,
    ),
    Trigger(
        "selection_failure",
        "Selection errors have a lower bound of at least 10%, or multi-hop questions fail at "
        "least 15% of the time.",
        _selection_failure,
    ),
    Trigger(
        "linked_multi_hop_failure",
        "Linked multi-hop questions fail at least 15% of the time.",
        _linked_failure,
    ),
    Trigger(
        "semantic_recall",
        "Semantic-class recall@10 gains at least 3 points while the identifier class stays "
        "non-inferior.",
        _semantic_recall,
    ),
    Trigger(
        "batched_query_saving",
        "An arm that batches its queries cuts calls, turns or tokens per question by at least "
        "10% against B.",
        _batched_saving,
    ),
    Trigger(
        "table_default_quality",
        "B with the table format by default is non-inferior to B in answer quality, with a "
        "passing proof.",
        _table_quality,
    ),
)


# ---------------------------------------------------------------- lint


@dataclasses.dataclass(frozen=True, slots=True)
class Finding:
    code: str
    cohort: str  # "" for every cohort
    arm: str
    message: str
    severity: Literal["error", "notice"] = "error"
    # the verdicts an error withholds: "cost", "time", "quality" or "quality:<arm>";
    # () withholds every verdict of its cohort
    verdicts: tuple[str, ...] = ()


def lint(m: Manifest, r: Mapping[str, Any]) -> list[Finding]:
    """Every break of the decision rule in a report, computed or stored: an error withholds
    the verdicts it names, a notice withholds nothing."""
    plan = m.plan
    j, _ = _judge_j(m)
    out = []
    if plan is not None and m.step.kind != "baseline":
        if plan.margin_pp not in RULES.margins_pp:
            margins = " or ".join(f"{x:g}" for x in RULES.margins_pp)
            out.append(
                Finding(
                    "margin_off_rule",
                    "",
                    "",
                    f"the plan's margin is {plan.margin_pp:g} points; the rule allows {margins}",
                    verdicts=("quality",),
                )
            )
        if plan.trials != RULES.trials:
            out.append(
                Finding(
                    "trials_off_rule",
                    "",
                    "",
                    f"the plan runs {plan.trials} trials per question; the rule needs "
                    f"{RULES.trials}",
                    verdicts=("quality",),
                )
            )
        if j is None or j < RULES.j_floor:
            judge = (
                "no judge J is recorded"
                if j is None
                else f"the judge's J is {j:.2f}, below {RULES.j_floor:g}"
            )
            out.append(
                Finding(
                    "judge_floor",
                    "",
                    "",
                    f"{judge}: no answer-quality gate runs",
                    verdicts=("quality",),
                )
            )
    comps = {c.cohort: c for c in m.decomposition}
    plans = {c.cohort: c for c in plan.cohorts} if plan else {}
    for c in r["cohorts"]:
        out += _cohort_findings(m, c, comps.get(c["cohort"]), plans.get(c["cohort"]), j)
    cohorts = {c["cohort"]: c for c in r["cohorts"]}
    for cohort, at in m.cutovers:
        c = cohorts.get(cohort)
        excepted = any(e.cohort == cohort and e.owner and e.figures for e in m.exceptions)
        if c is not None and guard_failed(c) is True and not excepted:
            out.append(
                Finding(
                    "cutover_without_exception",
                    cohort,
                    "",
                    f"the cohort was cut over on {at.date().isoformat()} with its guard failed "
                    "and no owner exception with figures",
                    verdicts=("cost",),
                )
            )
    return out


def _cohort_findings(
    m: Manifest,
    c: Mapping[str, Any],
    comp: CohortComponents | None,
    plan: CohortPlan | None,
    j: float | None,
) -> list[Finding]:
    name = c["cohort"]
    verdicts = c.get("verdicts") or {}
    pairs = c.get("pairs") or {}
    out = []

    def error(code: str, message: str, *names: str, arm: str = "") -> None:
        out.append(Finding(code, name, arm, message, "error", names))

    for where, basis in _bases(c):
        if basis not in BASES:
            error("basis_missing", f"{where} has no measured, estimated or modelled basis")
    for base, pair in pairs.items():
        for key, cell in pair.items():
            if isinstance(cell, dict) and cell.get("basis") == "modelled":
                error(
                    "modelled_as_result",
                    f"{NAMES[key]} of B against {base} is modelled, and a modelled figure is "
                    "not a result",
                    "cost",
                    arm=base,
                )
        if (pair.get("tokens") or {}).get("basis") == "estimated":
            error(
                "tokens_estimated",
                f"{NAMES['tokens']} of B against {base} is estimated on a side",
                "cost",
                arm=base,
            )
    before_after = (c.get("after_cutover") or {}).get("before_after") or {}
    for side, basis in (before_after.get("basis") or {}).items():
        if basis not in BASES:
            error(
                "basis_missing",
                f"{NAMES['tokens']} {side} the cutover has no measured, estimated or modelled "
                "basis",
                "cost",
            )
    if "estimated" in (before_after.get("basis") or {}).values():
        error(
            "tokens_estimated",
            f"{NAMES['tokens']} before or after the cutover is estimated",
            "cost",
        )

    for slot in [s for s in verdicts if s.startswith("quality:")]:
        base = slot.split(":", 1)[1]
        quality = pairs.get(base, {}).get("quality") or {}
        if quality.get("verdict") in (None, "withheld") or m.plan is None:
            continue
        margin = m.plan.margin_pp
        if quality.get("margin_pp") != margin:
            error(
                "margin_off_rule",
                f"the answer-quality verdict against {base} reads margin "
                f"{quality.get('margin_pp')}, not the plan's {margin:g}",
                slot,
                arm=base,
            )
        if min((quality.get("trials") or {}).values(), default=0) < RULES.trials:
            error(
                "trials_off_rule",
                f"an arm judged a question compared with {base} fewer than {RULES.trials} times",
                slot,
                arm=base,
            )
        try:
            need = judged_set_size(j, margin) if j is not None else None
        except ValueError:
            need = None
        if need is not None and quality.get("n", 0) < need:
            error(
                "judged_set_small",
                f"{quality.get('n', 0)} judged questions against {base}; a gate at {margin:g} "
                f"points under judge J {j:.2f} needs {need}",
                slot,
                arm=base,
            )

    if "time" in verdicts:
        problems = []
        a5 = pairs.get(A5, {})
        first, answer = a5.get("first_evidence_time") or {}, a5.get("answer_time") or {}
        sd = m.plan.time_sd_log_ratio if m.plan else None
        if not c["guarded"]:
            problems.append("the cohort is not guarded")
        if "n" not in first or "n" not in answer:
            problems.append(
                "time to first evidence and time to answer against A5 are not both measured"
            )
        elif "ub" not in (answer.get("p95_ratio") or {}):
            problems.append("the p95 ratio of time to answer against A5 is not measured")
        elif sd is None:
            problems.append("the plan records no spread of time to answer")
        elif (n := min(first["n"], answer["n"])) < (
            need := math.ceil(RULES.time_z**2 * sd**2 / math.log(RULES.p95_guard) ** 2)
        ):
            problems.append(f"{n} paired questions; the spread of time to answer needs {need}")
        if problems:
            error(
                "time_verdict_basis",
                "a time verdict needs a guarded cohort and enough paired timings: "
                + "; ".join(problems),
                "time",
            )
        for base in BASELINE_ARMS:
            sides = (pairs.get(base, {}).get("first_evidence_time") or {}).get("basis") or {}
            a, b = sides.get("a") or [], sides.get("b") or []
            if sides and (a != b or "proxy" in (*a, *b)):
                error(
                    "first_evidence_definitions",
                    f"time to first evidence against {base} compares {'/'.join(a) or 'none'} "
                    f"with {'/'.join(b) or 'none'}; both sides need the gold definition",
                    "time",
                    arm=base,
                )

    if plan is not None and m.step.kind != "baseline":  # a baseline reads no B row
        listing = plan.listing_sha256
        rows = sum(
            r.cohort == name and r.arm in (B, AA) and r.listing_sha256 != listing
            for r in (*m.rows, *m.aa_rows)
        )
        proof = m.proofs.get((name, B))
        proof_off = proof is not None and proof.trials > 0 and proof.listing_sha256 != listing
        if rows or proof_off:
            what = " and ".join(
                x
                for x in (
                    f"{rows} arm B rows" if rows else "",
                    "the arm B proof" if proof_off else "",
                )
                if x
            )
            error(
                "listing_mismatch", f"{what} carry another listing than the plan's {listing[:12]}"
            )
        if {"cost", "time"} & verdicts.keys():
            a5 = plan.a5
            missing = [
                t
                for t, recorded in (
                    ("tool_search", a5.main_tools is not None),
                    ("instruction", a5.instruction_sha256 is not None),
                    ("reduce", a5.reduce_tool_type is not None),
                )
                if not recorded and t not in a5.omitted
            ]
            proof = m.proofs.get((name, A5))
            if missing or proof is None or not proof.proved:
                why = (
                    f"its plan record lacks {', '.join(missing)} without naming it omitted"
                    if missing
                    else "its proof failed"
                )
                error(
                    "a5_incomplete",
                    f"the cost and time verdicts compare with an A5 whose {why}",
                    "cost",
                    "time",
                    arm=A5,
                )

    cost = verdicts.get("cost") or {}
    if "cost" in verdicts and not c["guarded"]:
        error("guard_missing", "a cost verdict for a cohort that is not guarded", "cost")
    if c.get("gated") and c["guarded"] and "cost" not in verdicts:
        error("guard_missing", "a guarded main cohort has no cost verdict", "cost")
    if "cost" in verdicts and (missing := [k for k, ub in guard_bounds(c).items() if ub is None]):
        labels = [
            f"held-back {NAMES[k[10:]]}" if k.startswith("held_back_") else NAMES[k]
            for k in missing
        ]
        error(
            "guard_missing",
            f"the cutover guard lacks the B/A0 upper bound of {', '.join(labels)}",
            "cost",
        )
    if cost.get("sentence") in (3, 4) and guard_failed(c) is True:
        error(
            "claim_after_failed_guard",
            f"cost sentence {cost['sentence']} claims for a cohort whose guard failed",
            "cost",
        )
    if cost.get("sentence") in (3, 4):
        dated = _dated((m.baseline_report or {}).get("step", {}).get("started_at"))
        if m.baseline_report is None or dated is None or dated > m.step.started_at:
            why = (
                "no baseline report is stored"
                if m.baseline_report is None
                else "the stored baseline report is undated or dated after this step"
            )
            error(
                "baseline_missing",
                f"cost sentence {cost['sentence']} needs a baseline from before the step: {why}",
                "cost",
            )
    if cost.get("sentence") == 3:
        share = (c.get("addressable_share") or {}).get("share")
        cut = 1 - pairs[A0]["tokens"]["ratio"]
        if share is None or cut > share:
            addressable = "not measured" if share is None else f"{share * 100:.1f}%"
            error(
                "addressable_exceeded",
                f"a tokens-per-question cut of {cut * 100:.1f}% against an addressable share "
                f"{addressable}",
                "cost",
            )

    for (cohort, arm), proof in sorted(m.proofs.items()):
        if cohort == name and not proof.proved and any(_scored(cell) for cell in _cells_of(c, arm)):
            error("proof_failed", f"a score prints for {arm}, whose proof failed", arm=arm)

    if m.step.kind != "baseline" and verdicts and comp is not None:
        if m.step.started_at - comp.window_end > RULES.decomposition_max_age:
            error(
                "decomposition_stale",
                f"the decomposition window ended {_iso(comp.window_end)}, more than "
                f"{RULES.decomposition_max_age.days} days before the step started "
                f"{_iso(m.step.started_at)}",
            )
    held = c.get("held_back")
    if (
        m.step.kind == "after_cutover"
        and c.get("gated")
        and c["guarded"]
        and c["can_split_traffic"]
    ):
        if held is None:
            error(
                "no_held_back",
                "the cohort can split its traffic and has no held-back window",
                "cost",
            )
        elif "units" in held and min(held["units"].values()) == 0:
            error("no_held_back", "an arm of the held-back window has no unit", "cost")
    if comp is not None and c["main"]:
        problems = [
            f"{len(spans)} {what} ({', '.join(n for n, _, _ in spans)})"
            for what, spans in (("models", comp.models), ("prompt versions", comp.prompt_versions))
            if len(spans) > 1
        ]
        if not comp.models or not comp.prompt_versions:
            problems.append("no model or no prompt version recorded")
        if problems:
            error("window_change", "the decomposition window holds " + "; ".join(problems))

    if c["main"] and c["guarded"] and c["units"] < RULES.min_units:
        out.append(
            Finding(
                "cohort_small",
                name,
                "",
                f"{c['units']} units, below {RULES.min_units}: reported, not gated",
                "notice",
            )
        )
    for arm, n in sorted(((held or {}).get("units") or {}).items()):
        if 0 < n < RULES.min_units:
            out.append(
                Finding(
                    "cohort_small",
                    name,
                    arm,
                    f"the held-back {arm} arm has {n} units, below {RULES.min_units}: reported, "
                    "not gated, and the guard reads the replay's bounds",
                    "notice",
                )
            )
    return out


def _bases(value: Any, where: str = "") -> Iterable[tuple[str, Any]]:
    """Every figure's basis in a cohort section, with its path."""
    if isinstance(value, dict):
        for key, inner in value.items():
            path = f"{where}.{key}" if where else key
            if key == "basis" and not isinstance(inner, dict):
                yield where, inner
            else:
                yield from _bases(inner, path)


def _cells_of(c: Mapping[str, Any], arm: str) -> list[Any]:
    """The report cells that score `arm`: B's are every comparison, another arm's are its
    comparison with B and its own figures."""
    pairs, attribution = c.get("pairs") or {}, c.get("attribution") or {}
    if arm == B:
        return [*pairs.values(), *attribution.values()]
    figures = (c.get("arm_figures") or {}).get(arm)
    return [cell for cell in (pairs.get(arm), attribution.get(arm), figures) if cell is not None]


def _scored(cell: Any) -> bool:
    return (
        isinstance(cell, dict)
        and not {"no_score", "not_measured", "not_interpretable"} & cell.keys()
    )


def _dated(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else None


def withhold(r: Mapping[str, Any], findings: Sequence[Finding]) -> dict[str, Any]:
    """The report with each error's verdicts withheld under its code, first error first,
    and the findings recorded. A withheld answer-quality verdict takes its comparison's
    answer-quality cell with it."""
    out = copy.deepcopy(dict(r))
    for f in findings:
        if f.severity != "error":
            continue
        for c in out["cohorts"]:
            if f.cohort and f.cohort != c["cohort"]:
                continue
            for slot, verdict in c["verdicts"].items():
                if "withheld_by" not in verdict and _withholds(f, slot):
                    c["verdicts"][slot] = {
                        "verdict": "withheld",
                        "withheld_by": f.code,
                        "text": f"No verdict: {f.message}",
                    }
            for base, pair in c["pairs"].items():
                quality = pair.get("quality")
                if quality and "withheld_by" not in quality and _withholds(f, f"quality:{base}"):
                    withheld = {"verdict": "withheld", "withheld_by": f.code, "reason": f.message}
                    pair["quality"] = withheld
    out["lint"] = [dataclasses.asdict(f) for f in findings]
    return out


def _withholds(f: Finding, slot: str) -> bool:
    if not f.verdicts:
        return True
    # The cost verdict reads both answer-quality verdicts, so it goes with either.
    return any(
        slot == name
        or slot.startswith(f"{name}:")
        or (slot == "cost" and name.startswith("quality"))
        for name in f.verdicts
    )


def build(m: Manifest) -> tuple[dict[str, Any], list[Finding]]:
    report = compute(m)
    findings = lint(m, report)
    return withhold(report, findings), findings


# ---------------------------------------------------------------- rendering


def _pct(share: float | None) -> str:
    return "—" if share is None else f"{share * 100:.1f}%"


def _left_out(cell: Mapping[str, Any]) -> str:
    dropped = cell.get("dropped") or {}
    return f"; left out: {', '.join(f'{k} {v}' for k, v in dropped.items())}" if dropped else ""


def _cell(cell: Mapping[str, Any] | None, unit: str = "", digits: int = 2) -> str:
    """One report cell as text: a ratio, a difference, or why it has no number."""
    if cell is None:
        return "—"
    if "no_score" in cell:
        return f"no score: {cell['no_score']}"
    if "not_measured" in cell:
        return f"not measured: {cell['not_measured']}{_left_out(cell)}"
    if "not_interpretable" in cell:
        return f"not interpretable (guard refused {_pct(cell['not_interpretable'])})"
    if "cannot_split" in cell:
        return f"cannot split: {cell['cannot_split']}"
    if "reported" in cell:
        means = cell["reported"]
        return (
            f"reported, not gated: mean B {means['b']:,.{digits}f}{unit}, "
            f"A0 {means['a0']:,.{digits}f}{unit}"
        )
    if cell.get("basis") == "modelled":
        return "modelled, not a result: see Modelled, not results"
    n = f", n {cell['n']}" if "n" in cell else ""
    if "ratio" in cell:
        return (
            f"{cell['delta_pct']:+.1f}% (ratio {cell['ratio']:.3f}, 95% CI {cell['lb']:.3f} to "
            f"{cell['ub']:.3f}{n}){_left_out(cell)}"
        )
    if "diff" in cell:
        f = f",.{digits}f"
        return (
            f"{cell['diff']:+{f}}{unit} (A {cell['a']:{f}}{unit}, B {cell['b']:{f}}{unit}; 95% CI "
            f"{cell['lb']:+{f}} to {cell['ub']:+{f}}{n}){_left_out(cell)}"
        )
    return "—"


def _timing_text(cell: Mapping[str, Any]) -> str:
    text = _cell(cell)
    if "p50" not in cell:
        return text
    p50, p95, ratio = cell["p50"], cell["p95"], cell["p95_ratio"]
    p95_ratio = (
        f"{ratio['ratio']:.3f} (95% CI {ratio['lb']:.3f} to {ratio['ub']:.3f})"
        if "ratio" in ratio
        else _cell(ratio)
    )
    return (
        f"{text}; p50 A {p50['a']:,.0f} ms, B {p50['b']:,.0f} ms; p95 A {p95['a']:,.0f} ms, "
        f"B {p95['b']:,.0f} ms; p95 ratio {p95_ratio}"
    )


def _quality_text(cell: Mapping[str, Any]) -> str:
    if "verdict" not in cell:
        return _cell(cell)
    if "withheld_by" in cell:
        return f"withheld ({cell['withheld_by']}): {cell['reason']}"
    if "delta_pp" not in cell:
        return f"{cell['verdict']}: {cell['reason']}"
    calibrated = cell.get("calibrated")
    judged = (
        f"; judge-calibrated {calibrated['delta_pp']:+.1f} points (95% CI "
        f"{calibrated['lb_pp']:+.1f} to {calibrated['ub_pp']:+.1f})"
        if calibrated
        else ""
    )
    return (
        f"{cell['verdict']}: {cell['delta_pp']:+.1f} points (95% CI {cell['lb_pp']:+.1f} to "
        f"{cell['ub_pp']:+.1f}; margin −{cell['margin_pp']:g} points, band ±{cell['band_pp']:.1f}, "
        f"n {cell['n']}){judged}"
    )


def _measure_rows(pair: Mapping[str, Any]) -> dict[str, str]:
    """The text of each measure of one comparison."""
    if "tokens" not in pair:
        return dict.fromkeys(
            (
                "tokens",
                "definitions",
                "calls_turns",
                "first_evidence_time",
                "answer_time",
                "quality",
                "cost_of_pass",
                "upstream_calls",
                "selection_errors",
                "loom_cost",
            ),
            _cell(pair),
        )
    definitions = pair["definitions"]
    defs = _cell(definitions)
    if "p50" in definitions:
        defs += (
            f"; p50 A {definitions['p50']['a']:,.0f}, B {definitions['p50']['b']:,.0f}; "
            f"p95 A {definitions['p95']['a']:,.0f}, B {definitions['p95']['b']:,.0f} tokens "
            "per call"
        )
    count = definitions["count"]
    if count["a"] is not None and count["b"] is not None:
        defs += f"; tools offered A {count['a']:.1f}, B {count['b']:.1f}"
    calls = pair["calls_turns"]
    selection = pair["selection_errors"]
    shares = "; ".join(
        f"{side.upper()} {_pct(selection[side]['share'])}"
        for side in ("a", "b")
        if "share" in selection[side]
    )
    return {
        "tokens": _cell(pair["tokens"]),
        "definitions": defs,
        "calls_turns": "; ".join(
            f"{label} {_cell(calls[key])}"
            for key, label in (
                ("tool_calls", "tool calls"),
                ("model_calls", "model calls"),
                ("calls_per_turn", "tool calls per turn"),
            )
        ),
        "first_evidence_time": _timing_text(pair["first_evidence_time"]),
        "answer_time": _timing_text(pair["answer_time"]),
        "quality": _quality_text(pair["quality"]),
        "cost_of_pass": _cell(pair["cost_of_pass"]),
        "upstream_calls": _cell(pair["upstream_calls"]),
        "selection_errors": f"{shares}; B − A {_cell(selection['diff'])}"
        if shares
        else _cell(selection["diff"]),
        "loom_cost": _cell(pair["loom_cost"], digits=6),
    }


def _table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def _verdict_text(verdict: Mapping[str, Any]) -> str:
    if "withheld_by" in verdict:
        return f"withheld ({verdict['withheld_by']}). {verdict['text']}"
    if "text" in verdict:
        return str(verdict["text"])
    return f"{verdict['verdict']}: {verdict['reason']}"


def _cohort_lines(c: Mapping[str, Any], kind: str) -> list[str]:
    lines = [f"## {c['cohort']}", ""]
    status = "gated" if c["gated"] else f"reported, not gated ({c['not_gated']})"
    role = "guarded" if c["guarded"] else "answer app" if c["answer_app"] else "not in the plan"
    lines += [f"Status: {status}; {role}.", ""]
    for arm, figures in c["arm_figures"].items():
        lines += _arm_lines(arm, figures)
    if kind == "after_cutover" and c["guarded"] and c["main"]:  # the cutover's headline
        lines += _held_back_lines(c["held_back"])
    if not c["pairs"]:
        return lines
    if c["answer_app"]:
        pair = c["pairs"][A0]
        lines += _answer_app_lines(pair)
    else:
        a0, a5 = (_measure_rows(c["pairs"][arm]) for arm in BASELINE_ARMS)
        lines += _table(("Measure", "B vs A0", "B vs A5"), ((NAMES[k], a0[k], a5[k]) for k in a0))
    lines.append("")
    if c["attribution"]:
        lines += ["### Attribution", ""]
        lines += _table(
            ("Arm", f"{NAMES['tokens']} against B"),
            ((arm, _cell(cell.get("tokens", cell))) for arm, cell in c["attribution"].items()),
        )
        lines.append("")
    share = c["addressable_share"] or {}
    lines += [
        f"Addressable share: {_pct(share['share']) if 'share' in share else _cell(share)}.",
        "",
    ]
    if kind == "after_cutover":
        lines += _after_cutover_lines(c["after_cutover"])
    if c["verdicts"]:
        lines += ["### Verdicts", ""]
        for slot, verdict in c["verdicts"].items():
            label = (
                f"{NAMES['quality']}, B vs {slot.split(':')[1].upper()}"
                if slot.startswith("quality:")
                else slot.capitalize()
            )
            lines.append(f"- {label}: {_verdict_text(verdict)}")
        lines.append("")
    return lines


def _answer_app_lines(pair: Mapping[str, Any]) -> list[str]:
    if "tokens" not in pair:
        return _table(("Measure", "Figure"), ((NAMES["quality"], _cell(pair)),))
    answer = pair["answer_time"]
    costs = pair["cost_per_answer"]
    latency = (
        f"A0 p50 {answer['p50']['a']:,.0f} ms, p95 {answer['p95']['a']:,.0f} ms; "
        f"B p50 {answer['p50']['b']:,.0f} ms, p95 {answer['p95']['b']:,.0f} ms"
        if "p50" in answer
        else _cell(answer)
    )
    return _table(
        ("Measure", "Figure"),
        (
            (NAMES["quality"], _quality_text(pair["quality"])),
            (NAMES["cost_per_answer"], f"A0 {_usd(costs['a'])}, B {_usd(costs['b'])}"),
            (NAMES["answer_latency"], latency),
            (f"{NAMES['answer_time']}, B vs A0", _cell(answer)),
        ),
    )


def _usd(value: float | None) -> str:
    return "—" if value is None else f"${value:.4f}"


def _arm_lines(arm: str, figures: Mapping[str, Any]) -> list[str]:
    """One arm's own figures, with no comparison."""
    lines = [f"### {arm.upper()}", ""]
    if "n" not in figures:
        return [*lines, f"{_cell(figures)}.", ""]

    def spread(cell: Mapping[str, float] | None) -> str:
        return "—" if cell is None else f"p50 {cell['p50']:,.0f} ms, p95 {cell['p95']:,.0f} ms"

    rows = (
        (NAMES["tokens"], _number(figures["tokens"])),
        (f"{NAMES['definitions']} (tokens per call)", _number(figures["definitions"])),
        (
            NAMES["calls_turns"],
            f"{_number(figures['model_calls'], 2)} model calls, "
            f"{_number(figures['tool_calls'], 2)} tool calls",
        ),
        (NAMES["first_evidence_time"], spread(figures["first_evidence_time"])),
        (NAMES["answer_time"], spread(figures["answer_time"])),
        (NAMES["cost_per_answer"], _usd(figures["cost_per_answer"])),
    )
    return [
        *lines,
        *_table(("Measure", f"{arm.upper()}, {figures['n']} questions"), rows),
        "",
        f"Token basis: {figures['basis']}.",
        "",
    ]


def _held_back_lines(held: Mapping[str, Any] | None) -> list[str]:
    lines = ["### Held-back comparison", ""]
    if held is None:
        return [*lines, "No held-back window.", ""]
    if "cannot_split" in held:
        return [*lines, f"{_cell(held)}.", ""]
    units = f"{held['units']['b']}, {held['units']['a0']}"
    lines += _table(
        ("Measure", "B vs held-back A0", "Units (B, A0)"),
        (
            (NAMES["tokens"] + " (cost-weighted)", _cell(held["tokens"], digits=6), units),
            (NAMES["answer_time"], _cell(held["answer_time"], " ms", 0), units),
        ),
    )
    return [*lines, ""]


def _after_cutover_lines(after: Mapping[str, Any]) -> list[str]:
    lines = ["### After the cutover", ""]
    fallback = after["fallback_rate"]
    rows = [
        (
            f"{NAMES['fallback_rate']}, {w['integration']}, week of {w['week']}",
            f"{_pct(w['rate'])} ({w['fallback']} of {w['in_scope']}; read-before-write "
            f"lookups {w['lookups']}, counted apart)",
        )
        for w in fallback.get("weeks", ())
    ] or [(NAMES["fallback_rate"], _cell(fallback))]
    upstream = after["upstream_calls"]
    if "per_system" in upstream:
        live = upstream["live_legs"]
        legs = (
            f"{live['per_question']:.2f} live legs per question (deployment-wide, "
            f"{_window_text(live['window'])})"
            if "per_question" in live
            else f"live legs {_cell(live)}"
        )
        rows.append(
            (
                NAMES["upstream_calls"],
                f"{upstream['per_system']:.2f} per-system calls per question; {legs}",
            )
        )
    else:
        rows.append((NAMES["upstream_calls"], _cell(upstream)))
    lines += [*_table(("Measure", "Figure"), rows), ""]
    lines += [f"- {notice}" for notice in after["notices"]]
    if after["notices"]:
        lines.append("")
    before_after = after["before_after"]
    lines += ["### Before and after the cutover", ""]
    if "figures" not in before_after:
        return [*lines, f"{_cell(before_after)}.", ""]
    labels = {
        "tokens": NAMES["tokens"],
        "definitions": f"{NAMES['definitions']} (tokens per call)",
        "calls": "model calls per question",
        "turns": "turns per question",
        "tool_calls": "tool calls per question",
        "first_evidence_ms": f"{NAMES['first_evidence_time']} (ms)",
        "answer_ms": f"{NAMES['answer_time']} (ms)",
    }
    changes = [
        (
            labels[key],
            "—" if f["before"] is None else f"{f['before']:,.2f}",
            "—" if f["after"] is None else f"{f['after']:,.2f}",
            "—" if f["delta_pct"] is None else f"{f['delta_pct']:+.1f}%",
        )
        for key, f in before_after["figures"].items()
    ]
    basis = before_after["basis"]
    return [
        *lines,
        *_table(("Measure", "Before", "After", "Change"), changes),
        "",
        f"Token basis: before {basis['before']}, after {basis['after']}.",
        "",
    ]


def _deployment_lines(d: Mapping[str, Any]) -> list[str]:
    identity, stale, loom = d["identity_skips"], d["stale_hit_rate"], d["loom_cost"]
    rows = [
        (
            NAMES["identity_skips"],
            f"{_pct(identity['share'])} ({identity['skipped']} of {identity['legs']} live legs, "
            f"{_window_text(identity['window'])}; deployment-wide)"
            if "share" in identity
            else _cell(identity),
        ),
        (
            NAMES["stale_hit_rate"],
            f"{_pct(stale['rate'])} ({stale['stale']} of {stale['sampled']} sampled hits, "
            f"{_window_text(stale['window'])})"
            if "rate" in stale
            else _cell(stale),
        ),
        (
            NAMES["loom_cost"],
            f"${loom['per_question']:.6f} per question of background work over "
            f"{loom['questions']} questions, {_window_text(loom['window'])} ({loom['basis']})"
            if "per_question" in loom
            else _cell(loom),
        ),
    ]
    if (trend := d["trend"]) is not None:
        figures = ", ".join(
            f"{label} {'—' if trend[key] is None else f'{trend[key]:,.1f}'}"
            for key, label in (
                ("response_tokens", "response tokens per turn"),
                ("first_evidence_ms", f"{NAMES['first_evidence_time']} (ms)"),
            )
        )
        rows.append(("turn roll-up (estimated, for trend only)", figures))
    return ["## After the cutover, deployment-wide", "", *_table(("Measure", "Figure"), rows), ""]


def render_markdown(r: Mapping[str, Any]) -> str:
    step, judge, rules = r["step"], r["judge"], r["rules"]
    margins = " or ".join(f"{x:g}" for x in rules["margins_pp"])
    lines = [
        "# Measured-goal report",
        "",
        f"- Step: {step['name']} ({step['kind'].replace('_', ' ')}), started {step['started_at']}",
        f"- Judge J: {judge['j']:.3f} ({judge['source']})"
        if judge["j"] is not None
        else "- Judge J: not recorded",
        f"- Decision rule: margin {margins} points; {rules['trials']} judged trials per question; "
        f"judge J at least {rules['j_floor']:g}; at least {rules['min_units']} units to gate; the "
        f"main cohorts carry {rules['main_spend'] * 100:.0f}% of spend; a decomposition at most "
        f"{rules['decomposition_max_age_days']} days old; {rules['resamples']:,} bootstrap "
        f"resamples, seed {rules['seed']}",
        "",
        "## Cohorts",
        "",
    ]
    cohorts = r["cohorts"]
    lines += _table(
        ("Cohort", "Spend share", "Traffic share", "Units", "Guarded", "Main", "Status"),
        (
            (
                c["cohort"],
                _pct(c["spend_share"]),
                _pct(c["traffic_share"]),
                str(c["units"]),
                "yes" if c["guarded"] else "no",
                "yes" if c["main"] else "no",
                "gated" if c["gated"] else f"reported, not gated ({c['not_gated']})",
            )
            for c in cohorts
        ),
    )
    decomposed = [c for c in cohorts if c["decomposition"]]
    lines += ["", "## Decomposition", ""]
    lines += _table(
        (
            "Cohort",
            "Window",
            NAMES["tokens"],
            f"{NAMES['definitions']} (per call)",
            NAMES["calls_turns"],
            NAMES["first_evidence_time"],
            NAMES["answer_time"],
            "Basis",
        ),
        (
            (
                c["cohort"],
                f"{d['window_start'][:10]} to {d['window_end'][:10]}",
                _number(q["tokens"]),
                _number(q["definitions"]),
                f"{_number(q['calls'], 2)} calls, {_number(q['turns'], 2)} turns",
                _number(q["first_evidence_ms"], unit=" ms"),
                _number(q["answer_ms"], unit=" ms"),
                d["basis"],
            )
            for c in decomposed
            for d in (c["decomposition"],)
            for q in (d["per_question"],)
        ),
    )
    lines += ["", "## Lever caps", ""]
    lines += _table(
        ("Cohort", NAMES["definitions"], "tool results", "history", "output", "tool time"),
        ((c["cohort"], *(_pct(v) for v in c["lever_caps"].values())) for c in decomposed),
    )
    lines.append("")
    for c in cohorts:
        lines += _cohort_lines(c, step["kind"])
    if r["deployment"] is not None:
        lines += _deployment_lines(r["deployment"])
    lines += ["## Modelled, not results", "", *([f"- {x}" for x in r["modelled"]] or ["None."]), ""]
    lines += ["## Triggers", ""]
    lines += _table(
        ("Trigger", "State", "Figure", "Reason"),
        ((t["name"], t["state"], t["figure"] or "—", t["reason"] or "—") for t in r["triggers"]),
    )
    lines += ["", "## Lint", ""]
    lint = r["lint"]
    lines += (
        _table(
            ("Code", "Severity", "Cohort", "Arm", "Finding"),
            (
                (f["code"], f["severity"], f["cohort"] or "all", f["arm"] or "—", f["message"])
                for f in lint
            ),
        )
        if lint
        else ["No findings."]
    )
    return "\n".join(lines) + "\n"


def _window_text(window: Sequence[str]) -> str:
    """A saved count's window as the UTC days it covers."""
    start, end = (datetime.fromisoformat(w) for w in window)
    return _days_text(_days(start, end))


def _number(value: float | None, digits: int = 0, unit: str = "") -> str:
    return "—" if value is None else f"{value:,.{digits}f}{unit}"


def render_json(r: Mapping[str, Any]) -> str:
    return json.dumps(r, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------- command line

REPORT_FILES: Final = ("report.md", "report.json")


def _finding_line(f: Finding, prefix: str = "") -> str:
    where = "/".join(x for x in (f.cohort, f.arm) if x) or "all"
    return f"{prefix}{f.severity} {f.code} [{where}]: {f.message}"


def _differences(out: Path, rendered: Mapping[str, str]) -> list[str]:
    """A unified diff of each stored file that differs, byte for byte, from the regenerated
    one."""
    lines = []
    for name, text in rendered.items():
        path = out / name
        try:
            stored = path.read_bytes()
        except OSError:
            lines.append(f"{path}: not found")
            continue
        if stored != text.encode("utf-8"):
            lines += difflib.unified_diff(
                stored.decode("utf-8", "replace").splitlines(),
                text.splitlines(),
                f"stored {name}",
                f"regenerated {name}",
                lineterm="",
            )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write the measured-goal report from the stored records a manifest names."
    )
    parser.add_argument("--from", dest="manifest", type=Path, required=True, help="manifest.json")
    parser.add_argument(
        "--out",
        type=Path,
        help="where report.md and report.json go (default: the manifest's folder)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="write nothing; fail on any byte that differs from the stored report",
    )
    args = parser.parse_args(argv)
    try:
        m = load_manifest(args.manifest)
    except ValueError as e:
        print(f"goal_report: refused: {e}", file=sys.stderr)
        return 2
    report, findings = build(m)
    rendered = {"report.md": render_markdown(report), "report.json": render_json(report)}
    out = args.out or args.manifest.parent
    for f in findings:
        print(_finding_line(f), file=sys.stderr)
    failed = any(f.severity == "error" for f in findings)
    if args.check:
        with_stored = _stored_findings(m, out / "report.json", findings)
        for f in with_stored:
            print(_finding_line(f, "stored report.json: "), file=sys.stderr)
        diff = _differences(out, rendered)
        if diff:
            print("\n".join(diff[:40]))
        return 1 if diff or failed or with_stored else 0
    out.mkdir(parents=True, exist_ok=True)
    for name, text in rendered.items():
        (out / name).write_text(text, encoding="utf-8")
    return 1 if failed else 0


def _stored_findings(m: Manifest, path: Path, regenerated: Sequence[Finding]) -> list[Finding]:
    """The lint of a stored report.json beyond the regenerated report's own findings: a
    hand edit is named by the rule it breaks."""
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        findings = lint(m, stored)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []  # the byte comparison reports a missing or unreadable file
    return [f for f in findings if f.severity == "error" and f not in regenerated]


if __name__ == "__main__":
    sys.exit(main())
