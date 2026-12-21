"""The accuracy gate every judged bench reads its verdict from.

A judged accuracy is two random draws on top of the thing measured: the
reader re-rolls at temperature 0 (8.5% of LoCoMo labels flipped between two
identical runs with identical top-10 keys; the judge flipped 0 of 39
byte-identical answers), and the retrieval inside synthesis re-decomposes
(43% of top-key lists differed). Two identical single-trial runs of 164
questions differed by ±3–4 points, so single-trial deltas of that size
(−0.31, −0.40, −1.18 pp) are inside the band, not results. Hosted judges
show the same instability (about 13.6% mean flip; 11 trials recover the
50-trial majority at 95%), and a judge's TPR/FPR measured on a labelled set
can correct the test threshold.

This module is the one place the rule lives, so `locomo_qa`, `longmemeval`,
`membench`, `pi_llm`, `route_replay` and `relied_on_sweep` all read the same
verdict:

* `--repeats N` — each item is asked N times on the same retrieval; the item
  keeps the MAJORITY of its judged labels (tie = WRONG, the conservative
  side; judged runs outvote errors). `flip_rate` is the share of items whose
  N labels disagreed — the bench's own noise reading, printed beside the
  delta it qualifies.
* `paired_gate` — run health first, then the paired, cluster-resampled
  bootstrap (`bench.bootstrap`) over the majority labels of two arms. Four
  verdicts, the `Verdict` every judged gate gives:
    withheld    an arm has an item with no result, or its share of broken
                runs is above `failure_limit`: a `WithheldResult`, with the
                health counts and no accuracy, delta or bound
    pass        the 95% lower bound clears `min_delta_pp`
    fail        the 95% upper bound is below `min_delta_pp`
    unresolved  the interval straddles the threshold. Inside a measured null
                band (`|delta - threshold| < band_pp`) it is the noise floor,
                not a null result; outside it the run is under-powered (more
                n). Under `DEFAULT_BAND_PP` the reason says the band was not
                measured for the run and sorts the distance as neither.
  A verdict of several parts is the worst of theirs (`worst`): withheld, then
  fail, unresolved and pass.
  An item unusable in either arm leaves both denominators, and the excluded
  count prints with every result (`printed_lines`).
* Few clusters — the percentile bootstrap undercovers with a handful of
  clusters. A gate called with `confirm_few_clusters=FEW_CLUSTERS` keeps a pass
  or fail over fewer clusters only when a paired sign-flip test over the
  cluster means agrees (one-sided p < 0.025), and records the t(G − 1)
  interval beside the bootstrap one (`small_sample`). The default, 0, leaves
  the verdict and the record as they were.
* `paired_score_gate` — the same gate over fractional item scores (a rubric
  mean, or `mean_labels` over repeats): the item value is the mean of its
  scores, a None score is a judge error, and there is no calibration.
* `JudgeCalibration` — the judge's TPR/FPR measured once on known-correct and
  known-wrong answers (`bench/judge_calibration.py`). Observed accuracy is
  `TPR·p + FPR·(1−p)`, so a paired delta is attenuated by Youden's
  `J = TPR − FPR`; the corrected delta is `Δ/J` and its interval carries the
  calibration set's own sampling variance (delta method), so the gate uses a
  variance-corrected threshold.
* `parity_thresholds` — the parity replay's coverage and retrieval thresholds,
  which live in the SDK package (`loom.parity.thresholds`), for a bench that
  gates on them itself; `baseline_replay` gates through `loom.parity.report`,
  which reads the same module.
* `judged_set_size` — the questions a gate at a margin needs under a judge of
  Youden's J, `ceil(12250 / (margin_pp² · J²))`: 250 at a 7-point margin and
  490 at 5 with a perfect judge. No gate runs under a judge below
  `JUDGE_J_FLOOR` (`JudgeFloorError`).

Pure Python, deterministic under `seed`, no numpy; safe to import from a
bench run as a script (`python bench/x.py`) or as a module.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, Final, Literal, get_args

try:
    from bench.bootstrap import (
        BootResult,
        cluster_means,
        paired_bootstrap,
        paired_sign_flip,
        t_interval,
    )
except ModuleNotFoundError:  # `python bench/<runner>.py` puts bench/ on sys.path
    from bootstrap import (  # type: ignore[no-redef]
        BootResult,
        cluster_means,
        paired_bootstrap,
        paired_sign_flip,
        t_interval,
    )

JUDGED = ("CORRECT", "WRONG")

# The measured null band: two identical single-trial runs of the ask reader
# differed by up to 4.9 points at n=164 (±3–4 typical).
# `--gate-band` overrides it with a band measured on the fixture at hand.
DEFAULT_BAND_PP = 4.0
DEFAULT_FAILURE_LIMIT = 0.05
GATE_REPEATS = 3

# Below this many clusters a percentile bootstrap interval is too narrow to
# carry a verdict alone; a clustered gate passes it as `confirm_few_clusters`.
FEW_CLUSTERS = 50
# The one-sided sign-flip p-value below which it confirms a pass or fail: the
# one-sided half of the two-sided 95% interval the verdict reads.
SIGN_FLIP_ALPHA = 0.025

# The verdicts a judged gate gives. Records store them as plain strings.
Verdict = Literal["pass", "fail", "unresolved", "withheld"]
VERDICTS: Final[tuple[Verdict, ...]] = get_args(Verdict)
# A verdict of several parts is the worst of theirs, in this order (`worst`).
WORST_FIRST: Final[tuple[Verdict, ...]] = ("withheld", "fail", "unresolved", "pass")
# No gate runs under a judge whose measured Youden J is below this.
JUDGE_J_FLOOR: Final = 0.6
# n · margin² · J² for a paired binary non-inferiority test at a discordance
# near 0.2: 250 questions at a 7-point margin under a perfect judge, 250 · 7².
_JUDGED_SET_BASE: Final = Fraction(12250)


class JudgeFloorError(ValueError):
    """A judge below JUDGE_J_FLOOR: no gate runs."""


def judged_set_size(j: float, margin_pp: float) -> int:
    """Questions a gate at `margin_pp` points needs under a judge of Youden `j`:
    ceil(12250 / (margin_pp² · j²)), 250 at 7 points and 490 at 5 with a perfect
    judge. Exact over the decimal values, so 2 points at j = 0.7 is 6250, not 6251."""
    if not margin_pp > 0:
        raise ValueError(f"margin {margin_pp} points: give the positive margin the plan states")
    if not j <= 1:
        raise ValueError(f"judge J {j} is above 1")
    if not j >= JUDGE_J_FLOOR:
        raise JudgeFloorError(
            f"judge J {j:.2f} is below the {JUDGE_J_FLOOR} floor: no gate runs below it"
        )
    jj, mm = Fraction(str(j)), Fraction(str(margin_pp))
    return math.ceil(_JUDGED_SET_BASE / (mm * mm * jj * jj))


# ---------------------------------------------------------------- labels


def normalize_label(label: Any) -> str:
    """Any bench's per-run verdict as CORRECT / WRONG / ERROR: booleans,
    `correct`/`wrong`/`abstained` (route_replay), `CORRECT`/`WRONG`."""
    if isinstance(label, bool):
        return "CORRECT" if label else "WRONG"
    s = str(label or "").strip().upper()
    if s in JUDGED:
        return s
    if s in ("TRUE", "1", "YES"):
        return "CORRECT"
    if s in ("FALSE", "0", "NO", "ABSTAINED", "ABSTAIN"):
        return "WRONG"
    return "ERROR"


def majority_label(labels: Sequence[str]) -> str:
    """The label an item keeps after N repeats: CORRECT only when more than
    half the judged runs said so (a tie is WRONG — the conservative side);
    ERROR only when every run errored. Judged runs outvote errors."""
    judged = [normalize_label(lb) for lb in labels]
    judged = [lb for lb in judged if lb in JUDGED]
    if not judged:
        return "ERROR" if labels else "WRONG"
    correct = sum(lb == "CORRECT" for lb in judged)
    return "CORRECT" if 2 * correct > len(judged) else "WRONG"


def is_unstable(labels: Sequence[str]) -> bool:
    """True when the item's repeated runs disagreed (both judged labels seen)."""
    seen = {normalize_label(lb) for lb in labels} & set(JUDGED)
    return len(seen) > 1


def agreement(labels: Sequence[str]) -> float:
    """Share of runs that agree with the majority (1.0 for a single run)."""
    if not labels:
        return 1.0
    maj = majority_label(labels)
    return round(sum(normalize_label(lb) == maj for lb in labels) / len(labels), 3)


def flip_rate(label_lists: Iterable[Sequence[str]]) -> float | None:
    """Share of repeated items (≥ 2 judged labels) whose labels disagreed;
    None when nothing was repeated. This is the per-item flip rate the gate
    prints beside the delta: 8.5% single-trial on LoCoMo's ask reader."""
    repeated = 0
    flipped = 0
    for labels in label_lists:
        judged = [lb for lb in (normalize_label(x) for x in labels) if lb in JUDGED]
        if len(judged) < 2:
            continue
        repeated += 1
        flipped += is_unstable(judged)
    return round(flipped / repeated, 4) if repeated else None


def identical_share(values: Sequence[Any]) -> float:
    """Share of repeats whose value equals the first run's (1.0 for one run):
    the retrieval-pin check — with `top_keys` it says whether N repeats saw
    the same window, so a flip is the reader's and not the retrieval's."""
    if not values:
        return 1.0
    first = values[0]
    return round(sum(v == first for v in values) / len(values), 3)


def split_labels(cell: str, sep: str = "|") -> list[str]:
    """`repeat_labels` CSV cell (`CORRECT|WRONG|CORRECT`) back to a list;
    an empty cell is no repeats."""
    return [p for p in (cell or "").split(sep) if p]


def mean_labels(labels: Sequence[str]) -> float | None:
    """Share of CORRECT among an item's judged labels, errors left out; None
    when no run was judged. The item's score for the mean over repeats that
    `paired_score_gate` reads beside the majority gate."""
    judged = [lb for lb in (normalize_label(x) for x in labels) if lb in JUDGED]
    if not judged:
        return None
    return sum(lb == "CORRECT" for lb in judged) / len(judged)


# ---------------------------------------------------------------- calibration


@dataclass(frozen=True)
class JudgeCalibration:
    """Judge TPR / FPR on known-correct / known-wrong answers (n_pos / n_neg
    items), from `bench/judge_calibration.py`."""

    tpr: float
    fpr: float
    n_pos: int
    n_neg: int
    judge_model: str = ""

    @property
    def youden(self) -> float:
        return self.tpr - self.fpr

    @property
    def variance_tpr(self) -> float:
        return self.tpr * (1.0 - self.tpr) / self.n_pos if self.n_pos else 0.0

    @property
    def variance_fpr(self) -> float:
        return self.fpr * (1.0 - self.fpr) / self.n_neg if self.n_neg else 0.0

    def correct_accuracy(self, observed: float) -> float:
        """True accuracy behind an observed judged accuracy (0–1):
        `(p_obs − FPR) / (TPR − FPR)`, clipped to [0, 1]."""
        j = self.youden
        if j <= 0:
            return observed
        return max(0.0, min(1.0, (observed - self.fpr) / j))

    def correct_delta(
        self, delta: float, lb: float, ub: float, *, z: float = 1.959964
    ) -> tuple[float, float, float]:
        """A paired delta and its 95% interval (same unit in and out), de-
        attenuated by Youden's J and widened by the calibration set's own
        sampling variance (delta method on Δ/J):
            Var(Δ/J) ≈ Var(Δ)/J² + Δ²·(Var(TPR) + Var(FPR))/J⁴
        Var(Δ) is read back from the bootstrap interval's half-width. A
        judge with J ≤ 0 carries no information; the inputs come back as is."""
        j = self.youden
        if j <= 0:
            return delta, lb, ub
        half = (ub - lb) / 2.0
        var_obs = (half / z) ** 2
        var_c = var_obs / (j * j) + (delta * delta) * (self.variance_tpr + self.variance_fpr) / (
            j**4
        )
        d = delta / j
        w = z * math.sqrt(max(0.0, var_c))
        return d, d - w, d + w

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "youden": round(self.youden, 4)}


def parse_calibration(spec: str) -> JudgeCalibration | None:
    """`--judge-calibration`: '' = off; a JSON file written by
    `bench/judge_calibration.py` ({tpr, fpr, n_pos, n_neg, judge_model});
    or an inline `tpr,fpr,n_pos,n_neg`."""
    s = (spec or "").strip()
    if not s:
        return None
    p = Path(s)
    if p.exists():
        obj = json.loads(p.read_text())
        return JudgeCalibration(
            tpr=float(obj["tpr"]),
            fpr=float(obj["fpr"]),
            n_pos=int(obj["n_pos"]),
            n_neg=int(obj["n_neg"]),
            judge_model=str(obj.get("judge_model", "")),
        )
    parts = [x.strip() for x in s.split(",")]
    if len(parts) != 4:
        raise ValueError("--judge-calibration wants a JSON path or tpr,fpr,n_pos,n_neg")
    return JudgeCalibration(float(parts[0]), float(parts[1]), int(parts[2]), int(parts[3]))


# ---------------------------------------------------------------- the gate

# A pair of arms is in one of three states, and a harness prints by the state:
#   not judged  judging is off, or the item has no reference to judge against.
#               No accuracy comparison and no gate; the harness leaves such
#               items out of `expected` and prints how many there are.
#   withheld    `WithheldResult`: the run-health lines and the reason. The
#               comparison's table and record hold no accuracy of either arm,
#               delta, bound, win/tie/loss count or band.
#   published   `GateResult`: the harness's own report computed over `keys`,
#               the items left after exclusion, beside the run-health lines
#               with the excluded count. `--gate` adds the statistical verdict
#               block (`printed_lines`).
# An item that was to be judged and whose judge call failed is a broken run of
# its arm: the harness passes a receipt for it.
# The states are the comparison's. A table a harness prints of one run, with
# or without a second arm, prints in every state: the rows of `pi_llm` per
# depth and kind, over the questions that were answered, and the tables of
# `longmemeval` around its arm table, which count an item that raised or a
# failed judge call as WRONG.


@dataclass(frozen=True)
class RunHealth:
    expected: int
    unfinished: int
    broken: int
    reasons: dict[str, int]

    @property
    def broken_share(self) -> float:
        return self.broken / self.expected if self.expected else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "broken_share": self.broken_share}


def _run_health(
    labels: Mapping[Any, Sequence[str]], keys: Sequence[Any], broken: Mapping[Any, str]
) -> tuple[RunHealth, set[Any]]:
    """One arm's health over the inventory, and the items it cannot pair. An
    item with a failure receipt is broken, with or without labels: the receipt
    says the item ran and why it has no usable result. An item with neither
    labels nor a receipt is unfinished: nothing says it ran. It is excluded
    under the reason `no_output` and is not a broken run, so the broken share
    counts only the items the failure limit applies to."""
    reasons: Counter[str] = Counter()
    excluded: set[Any] = set()
    unfinished = 0
    for key in keys:
        if broken.get(key):
            reason = broken[key]
        elif key not in labels or not any(str(x).strip() for x in labels[key]):
            unfinished += 1
            reason = "no_output"
        elif majority_label(labels[key]) == "ERROR":
            reason = "all_repeats_errored"
        else:
            continue
        reasons[reason] += 1
        excluded.add(key)
    return RunHealth(len(keys), unfinished, len(excluded) - unfinished, dict(reasons)), excluded


def _health_lines(excluded: int, a: RunHealth, b: RunHealth, failure_limit: float) -> list[str]:
    return [
        f"run health: excluded={excluded} failure_limit={failure_limit}",
        *[
            f"  {name}: expected={h.expected} unfinished={h.unfinished} "
            f"broken={h.broken} share={h.broken_share:.4f} reasons={h.reasons}"
            for name, h in (("A", a), ("B", b))
        ],
    ]


@dataclass(frozen=True)
class WithheldResult:
    excluded: int
    health_a: RunHealth
    health_b: RunHealth
    failure_limit: float
    reason: str
    verdict: Verdict = "withheld"

    def as_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "health_a": self.health_a.as_dict(),
            "health_b": self.health_b.as_dict(),
        }

    def lines(self) -> list[str]:
        return [
            *_health_lines(self.excluded, self.health_a, self.health_b, self.failure_limit),
            f"  VERDICT WITHHELD — {self.reason}",
        ]


@dataclass(frozen=True)
class GateResult:
    # What each item enters the comparison as, named in the printed header.
    item_values: ClassVar[str] = "majority labels"

    n: int
    clusters: int
    repeats_a: int
    repeats_b: int
    accuracy_a: float  # 0–1, majority labels
    accuracy_b: float
    delta_pp: float  # B − A, percentage points
    lb_pp: float
    ub_pp: float
    wins: int
    ties: int
    losses: int
    flip_rate_a: float | None  # share of repeated items whose labels disagreed
    flip_rate_b: float | None
    band_pp: float
    min_delta_pp: float
    verdict: Verdict  # pass | fail | unresolved; a withheld pair is a `WithheldResult`
    reason: str
    excluded: int
    health_a: RunHealth
    health_b: RunHealth
    failure_limit: float
    # The items of the validated pair, in arm A's order: the `n` items neither
    # arm left unusable. A harness computes its own report over them, so the
    # report and the verdict read the same rows. Left out of `as_dict`.
    keys: tuple[Any, ...]
    calibration: dict[str, Any] | None = None
    # Items unstable WITHIN either arm's repeats (their labels disagreed), and
    # the same pair over the remaining stable items. Half of the
    # discordance left under a 3-trial majority sat on items whose six
    # labels split near 50/50 — a vote cannot settle a fair coin; flagging
    # them takes a same-config pair from 3.0% to 1.4% discordance.
    n_unstable: int = 0
    stable: dict[str, Any] | None = None
    # Provenance: the resampling that produced the interval.
    resamples: int = 0
    seed: int = 0
    # Set only when the few-cluster rule applied (0 < clusters <
    # confirm_few_clusters): {"clusters", "side", "p", "confirms", "t_lb",
    # "t_ub"}. `side` is "greater" for a pass and "less" for a fail, and with
    # `p` and `confirms` is None when the bootstrap verdict was unresolved.
    # `t_lb`/`t_ub` are the t(G − 1) interval of the observed cluster means in
    # pp, None with one cluster.
    small_sample: dict[str, Any] | None = None

    @property
    def straddles(self) -> bool:
        return self.lb_pp <= self.min_delta_pp <= self.ub_pp

    @property
    def discordance(self) -> float | None:
        """Share of paired items whose (majority) labels differ between the
        arms — on a same-config null pair this is the label's run-to-run flip
        probability: 8.5% single-trial on LoCoMo's ask reader, the number a
        3-trial majority is meant to take to ~2%. `flip_rate_*` is the other
        reading — disagreement WITHIN an arm's repeats (≈ 3p for small p)."""
        return round((self.wins + self.losses) / self.n, 4) if self.n else None

    def as_dict(self) -> dict[str, Any]:
        record = asdict(self)
        del record["keys"]
        if self.small_sample is None:
            # Absent rather than null: a gate the few-cluster rule did not
            # apply to writes the record every harness wrote before the rule.
            del record["small_sample"]
        return {
            **record,
            "discordance": self.discordance,
            "health_a": self.health_a.as_dict(),
            "health_b": self.health_b.as_dict(),
        }

    def health_lines(self) -> list[str]:
        return _health_lines(self.excluded, self.health_a, self.health_b, self.failure_limit)

    def lines(self) -> list[str]:
        fr_a = "-" if self.flip_rate_a is None else f"{100 * self.flip_rate_a:.1f}%"
        fr_b = "-" if self.flip_rate_b is None else f"{100 * self.flip_rate_b:.1f}%"
        out = [
            *self.health_lines(),
            f"gate: n={self.n} clusters={self.clusters} repeats A={self.repeats_a} "
            f"B={self.repeats_b} ({self.item_values})",
            f"  accuracy A {100 * self.accuracy_a:.2f}  B {100 * self.accuracy_b:.2f}  "
            f"delta {self.delta_pp:+.2f} pp  95% CI [{self.lb_pp:+.2f}, {self.ub_pp:+.2f}]  "
            f"W/T/L {self.wins}/{self.ties}/{self.losses}",
            f"  within-run flip rate A {fr_a}  B {fr_b}   between-arm discordance "
            f"{'-' if self.discordance is None else f'{100 * self.discordance:.1f}%'}   "
            f"band ±{self.band_pp:.1f} pp   threshold {self.min_delta_pp:+.2f} pp",
        ]
        if self.calibration:
            c = self.calibration
            out.append(
                f"  judge-calibrated (TPR {c['tpr']:.3f} FPR {c['fpr']:.3f} J {c['youden']:.3f}): "
                f"delta {c['delta_pp']:+.2f} pp  CI [{c['lb_pp']:+.2f}, {c['ub_pp']:+.2f}]"
            )
        if self.stable and self.stable["verdict"] != "withheld":
            st = self.stable
            disc = st.get("discordance")
            out.append(
                f"  stable items only (excl. {self.n_unstable} unstable within-run): n={st['n']} "
                f"delta {st['delta_pp']:+.2f} pp  CI [{st['lb_pp']:+.2f}, {st['ub_pp']:+.2f}]  "
                f"discordance {'-' if disc is None else f'{100 * disc:.1f}%'}  {st['verdict']}"
            )
        if self.small_sample:
            out.append(_small_sample_line(self.small_sample))
        out.append(f"  VERDICT {self.verdict.upper()} — {self.reason}")
        return out


@dataclass(frozen=True)
class ScoreGateResult(GateResult):
    """A `GateResult` over fractional item scores: `accuracy_a`/`accuracy_b`
    hold mean scores, and there are no flip rates, calibration or stable block."""

    item_values: ClassVar[str] = "mean scores"

    @property
    def discordance(self) -> float | None:
        """None: two fractional scores of an item almost always differ, so the
        share that differ says nothing about label flips."""
        return None


def _small_sample_line(small: Mapping[str, Any]) -> str:
    g = small["clusters"]
    if small["p"] is None:
        test = "no pass or fail for a sign-flip test to confirm"
    else:
        outcome = "confirms" if small["confirms"] else "does not confirm"
        verdict = "pass" if small["side"] == "greater" else "fail"
        test = f"sign-flip p={small['p']:.3g} {outcome} the {verdict}"
    if small["t_lb"] is None:
        t = "no t interval from one cluster"
    else:
        t = f"t({g - 1}) 95% CI [{small['t_lb']:+.2f}, {small['t_ub']:+.2f}]"
    return f"  few clusters (G={g}): {test} | {t}"


def worst(verdicts: Iterable[str]) -> Verdict:
    """The worst of `verdicts` (`WORST_FIRST`); `pass` of none. A string outside
    `VERDICTS` raises."""
    given = set(verdicts)
    unknown = given - set(VERDICTS)
    if unknown:
        raise ValueError(f"not a verdict: {sorted(unknown)}")
    return next((v for v in WORST_FIRST if v in given), "pass")


def verdict_for(
    delta_pp: float,
    lb_pp: float,
    ub_pp: float,
    *,
    band_pp: float,
    min_delta_pp: float = 0.0,
) -> tuple[Verdict, str]:
    """pass / fail / unresolved with the reason the record quotes. Pass and
    fail read the interval alone. An unresolved reason states the delta and
    the distance the band is compared with, `|delta - threshold|`."""
    if lb_pp > min_delta_pp:
        return "pass", f"lower bound {lb_pp:+.2f} clears {min_delta_pp:+.2f}"
    if ub_pp < min_delta_pp:
        return "fail", f"upper bound {ub_pp:+.2f} is below {min_delta_pp:+.2f}"
    distance = abs(delta_pp - min_delta_pp)
    stated = (
        f"interval straddles {min_delta_pp:+.2f}; delta {delta_pp:+.2f} is {distance:.2f} pp "
        "from it"
    )
    if band_pp == DEFAULT_BAND_PP:
        # The default is one harness's band at one n: it cannot say whether
        # another run's distance is noise.
        return (
            "unresolved",
            f"{stated}, and the null band was not measured for this run "
            f"(default ±{band_pp:.1f} pp) — raise n, or measure the band",
        )
    if distance < band_pp:
        return (
            "unresolved",
            f"{stated}, inside the measured ±{band_pp:.1f} pp null band — the noise floor, "
            "not a null result",
        )
    return (
        "unresolved",
        f"{stated}, outside the measured ±{band_pp:.1f} pp null band — under-powered; raise n",
    )


def parity_thresholds() -> ModuleType:
    """The parity replay's coverage and retrieval thresholds, which live in the SDK package
    (`loom.parity.thresholds`), for a bench that gates on them itself: the replay harness
    gates through `loom.parity.report`, which reads the same module, so every gate on a
    replay uses one copy. Imported on first use, so a bench that never asks imports no
    SDK."""
    try:
        from loom.parity import thresholds
    except ModuleNotFoundError:  # `python bench/<runner>.py` without the SDK installed
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
        from loom.parity import thresholds
    return thresholds


def paired_gate(
    a: Mapping[Any, Sequence[str]],
    b: Mapping[Any, Sequence[str]],
    *,
    clusters: Mapping[Any, str] | None = None,
    band_pp: float = DEFAULT_BAND_PP,
    min_delta_pp: float = 0.0,
    calibration: JudgeCalibration | None = None,
    resamples: int = 10_000,
    seed: int = 7,
    expected: Iterable[Any] | None = None,
    broken_a: Mapping[Any, str] | None = None,
    broken_b: Mapping[Any, str] | None = None,
    failure_limit: float = DEFAULT_FAILURE_LIMIT,
    confirm_few_clusters: int = 0,
    _stable_only: bool = False,
) -> GateResult | WithheldResult:
    """Validate run health before comparing arm B against arm A.

    `a[key]` / `b[key]` are the item's per-run labels (one entry for a
    single-trial run); the item enters as the MAJORITY of its judged labels.
    `expected` names the planned items, including any absent from both arms.
    Without it, completeness can only be checked against the union of keys.
    `broken_a` / `broken_b` carry item-level reasons from harness receipts,
    not correctness labels or recall scores. An item with a receipt is broken
    in that arm, with or without labels; an item with neither is unfinished.
    Unusable items leave both denominators, and the result's `keys` name the
    items that stay. Judged repeats still outvote errors. `clusters[key]` groups
    correlated items for resampling. `failure_limit` is the largest share of
    broken runs an arm may have: a policy value, 0.05 by default, that stored
    outputs bracket and do not fix (the methodology's run-health section).
    `confirm_few_clusters` turns on the few-cluster rule (`_confirm_few_clusters`)
    for a gate over fewer clusters than it; 0, the default, leaves it off."""
    health = _paired_health(
        a, b, expected=expected, broken_a=broken_a, broken_b=broken_b, failure_limit=failure_limit
    )
    if isinstance(health, WithheldResult):
        return health
    health_a, health_b, excluded = health
    keys = [k for k in a if k not in excluded]
    cl = _cluster_keys(keys, clusters)
    deltas: list[float] = []
    ca_total = 0.0
    cb_total = 0.0
    for k in keys:
        ca = float(majority_label(list(a[k])) == "CORRECT")
        cb = float(majority_label(list(b[k])) == "CORRECT")
        ca_total += ca
        cb_total += cb
        deltas.append(cb - ca)
    n = len(deltas)
    boot: BootResult = (
        paired_bootstrap(deltas, cl, resamples=resamples, seed=seed)
        if deltas
        else BootResult(0, 0, 0.0, 0.0, 0.0, 0, 0, 0, 0)
    )
    # The verdict reads the unrounded interval; rounding is for the record only.
    raw = (100.0 * boot.mean, 100.0 * boot.lb, 100.0 * boot.ub)
    cal_block: dict[str, Any] | None = None
    v_delta, v_lb, v_ub = raw
    if calibration is not None:
        v_delta, v_lb, v_ub = calibration.correct_delta(*raw)
        cal_block = {
            **calibration.as_dict(),
            "delta_pp": round(v_delta, 2),
            "lb_pp": round(v_lb, 2),
            "ub_pp": round(v_ub, 2),
        }
    verdict, reason = verdict_for(v_delta, v_lb, v_ub, band_pp=band_pp, min_delta_pp=min_delta_pp)
    if calibration is not None:
        reason = "judge-calibrated: " + reason
    shift = min_delta_pp / 100
    if calibration is not None and calibration.youden > 0:
        # The verdict reads the calibrated delta, observed / J, so the observed
        # cluster means are tested against the threshold times J.
        shift *= calibration.youden
    verdict, reason, small_sample = _confirm_few_clusters(
        verdict,
        reason,
        deltas,
        cl,
        n_clusters=boot.clusters,
        confirm_few_clusters=confirm_few_clusters,
        shift=shift,
    )
    unstable = [k for k in keys if is_unstable(list(a[k])) or is_unstable(list(b[k]))]
    stable_block: dict[str, Any] | None = None
    if unstable and not _stable_only:
        drop = set(unstable)
        stable_block = paired_gate(
            {k: a[k] for k in keys if k not in drop},
            {k: b[k] for k in keys if k not in drop},
            clusters=clusters,
            band_pp=band_pp,
            min_delta_pp=min_delta_pp,
            calibration=calibration,
            resamples=resamples,
            seed=seed,
            failure_limit=failure_limit,
            confirm_few_clusters=confirm_few_clusters,
            _stable_only=True,
        ).as_dict()
    return GateResult(
        excluded=len(excluded),
        health_a=health_a,
        health_b=health_b,
        failure_limit=failure_limit,
        keys=tuple(keys),
        n=n,
        clusters=boot.clusters,
        repeats_a=max((len(v) for v in a.values()), default=0),
        repeats_b=max((len(v) for v in b.values()), default=0),
        accuracy_a=round(ca_total / n, 4) if n else 0.0,
        accuracy_b=round(cb_total / n, 4) if n else 0.0,
        delta_pp=round(raw[0], 2),
        lb_pp=round(raw[1], 2),
        ub_pp=round(raw[2], 2),
        wins=boot.wins,
        ties=boot.ties,
        losses=boot.losses,
        flip_rate_a=flip_rate(a[k] for k in keys),
        flip_rate_b=flip_rate(b[k] for k in keys),
        band_pp=float(band_pp),
        min_delta_pp=float(min_delta_pp),
        verdict=verdict,
        reason=reason,
        calibration=cal_block,
        n_unstable=len(unstable),
        stable=stable_block,
        resamples=boot.resamples,
        seed=seed,
        small_sample=small_sample,
    )


def paired_score_gate(
    a: Mapping[Any, Sequence[float | None]],
    b: Mapping[Any, Sequence[float | None]],
    *,
    clusters: Mapping[Any, str] | None = None,
    band_pp: float = DEFAULT_BAND_PP,
    min_delta_pp: float = 0.0,
    resamples: int = 10_000,
    seed: int = 7,
    expected: Iterable[Any] | None = None,
    broken_a: Mapping[Any, str] | None = None,
    broken_b: Mapping[Any, str] | None = None,
    failure_limit: float = DEFAULT_FAILURE_LIMIT,
    confirm_few_clusters: int = 0,
) -> GateResult | WithheldResult:
    """`paired_gate` over fractional item scores (0–1), arm B against arm A.

    `a[key]` / `b[key]` are the item's per-run scores, None for a run whose
    judge call failed. Run health is `paired_gate`'s, read off the scores as
    labels (a score is a judged run, None an errored one), so the broken,
    unfinished and failure-limit rules are the same. The item enters as the
    mean of its scores, and the interval is the paired bootstrap of B − A.
    There is no judge calibration: its TPR/FPR correction is defined for
    binary labels only."""
    health = _paired_health(
        _scores_as_labels(a),
        _scores_as_labels(b),
        expected=expected,
        broken_a=broken_a,
        broken_b=broken_b,
        failure_limit=failure_limit,
    )
    if isinstance(health, WithheldResult):
        return health
    health_a, health_b, excluded = health
    # Run health withholds a pair with no usable item, so `keys` is not empty.
    keys = [k for k in a if k not in excluded]
    cl = _cluster_keys(keys, clusters)
    scores_a = [_mean_score(a[k]) for k in keys]
    scores_b = [_mean_score(b[k]) for k in keys]
    deltas = [sb - sa for sa, sb in zip(scores_a, scores_b, strict=True)]
    boot = paired_bootstrap(deltas, cl, resamples=resamples, seed=seed)
    raw = (100.0 * boot.mean, 100.0 * boot.lb, 100.0 * boot.ub)
    verdict, reason = verdict_for(*raw, band_pp=band_pp, min_delta_pp=min_delta_pp)
    verdict, reason, small_sample = _confirm_few_clusters(
        verdict,
        reason,
        deltas,
        cl,
        n_clusters=boot.clusters,
        confirm_few_clusters=confirm_few_clusters,
        shift=min_delta_pp / 100,
    )
    n = len(keys)
    return ScoreGateResult(
        excluded=len(excluded),
        health_a=health_a,
        health_b=health_b,
        failure_limit=failure_limit,
        keys=tuple(keys),
        n=n,
        clusters=boot.clusters,
        repeats_a=max((len(v) for v in a.values()), default=0),
        repeats_b=max((len(v) for v in b.values()), default=0),
        accuracy_a=round(sum(scores_a) / n, 4),
        accuracy_b=round(sum(scores_b) / n, 4),
        delta_pp=round(raw[0], 2),
        lb_pp=round(raw[1], 2),
        ub_pp=round(raw[2], 2),
        wins=boot.wins,
        ties=boot.ties,
        losses=boot.losses,
        flip_rate_a=None,
        flip_rate_b=None,
        band_pp=float(band_pp),
        min_delta_pp=float(min_delta_pp),
        verdict=verdict,
        reason=reason,
        resamples=boot.resamples,
        seed=seed,
        small_sample=small_sample,
    )


def _paired_health(
    a: Mapping[Any, Sequence[str]],
    b: Mapping[Any, Sequence[str]],
    *,
    expected: Iterable[Any] | None,
    broken_a: Mapping[Any, str] | None,
    broken_b: Mapping[Any, str] | None,
    failure_limit: float,
) -> WithheldResult | tuple[RunHealth, RunHealth, set[Any]]:
    """Both arms' run health over the inventory: a `WithheldResult` when the
    pair cannot be compared, else each arm's health and the items either arm
    left unusable."""
    if not 0 <= failure_limit <= 1:
        raise ValueError("failure_limit must be a finite share between 0 and 1")
    inventory = list(
        dict.fromkeys([*(expected or ()), *a, *b, *(broken_a or {}), *(broken_b or {})])
    )
    health_a, drop_a = _run_health(a, inventory, broken_a or {})
    health_b, drop_b = _run_health(b, inventory, broken_b or {})
    excluded = drop_a | drop_b
    reason = ""
    if health_a.unfinished or health_b.unfinished:
        reason = "an arm has unfinished items"
    elif not inventory or len(excluded) == len(inventory):
        reason = "no usable paired items"
    elif any(h.broken_share > failure_limit for h in (health_a, health_b)):
        reason = "an arm's broken-run share exceeds the failure limit"
    if reason:
        return WithheldResult(len(excluded), health_a, health_b, failure_limit, reason)
    return health_a, health_b, excluded


def _cluster_keys(keys: Sequence[Any], clusters: Mapping[Any, str] | None) -> list[str]:
    """Each item's cluster for resampling; without `clusters` an item is its own."""
    if clusters is None:
        return [str(k) for k in keys]
    return [str(clusters.get(k, k)) for k in keys]


def _confirm_few_clusters(
    verdict: Verdict,
    reason: str,
    deltas: Sequence[float],
    cl: Sequence[str],
    *,
    n_clusters: int,
    confirm_few_clusters: int,
    shift: float,
) -> tuple[Verdict, str, dict[str, Any] | None]:
    """The few-cluster rule, read after `verdict_for`. Over 0 < n_clusters <
    `confirm_few_clusters` clusters, a pass stands only when the paired
    sign-flip test says the cluster means are above `shift` (a fail: below it)
    with p < SIGN_FLIP_ALPHA; otherwise the verdict turns unresolved. Returns
    the verdict, its reason and the `small_sample` block, None when the rule
    does not apply."""
    if not 0 < n_clusters < confirm_few_clusters:
        return verdict, reason, None
    means = cluster_means(deltas, cl)
    side: Literal["greater", "less"] | None = None
    if verdict == "pass":
        side = "greater"
    elif verdict == "fail":
        side = "less"
    p = None if side is None else paired_sign_flip(means, shift=shift, side=side)
    confirms = None if p is None else p < SIGN_FLIP_ALPHA
    t_lb = t_ub = None
    if n_clusters > 1:
        lo, hi = t_interval(means)
        t_lb, t_ub = round(100 * lo, 2), round(100 * hi, 2)
    small_sample = {
        "clusters": n_clusters,
        "side": side,
        "p": p,
        "confirms": confirms,
        "t_lb": t_lb,
        "t_ub": t_ub,
    }
    if confirms is False:
        reason = (
            f"few clusters (G={n_clusters}): sign-flip p={p:.3g} does not confirm the {verdict}"
        )
        verdict = "unresolved"
    return verdict, reason, small_sample


def _scores_as_labels(scores: Mapping[Any, Sequence[float | None]]) -> dict[Any, list[str]]:
    """Per-run scores as the labels run health reads: a score is a judged run
    (any judged label will do), None an errored one."""
    return {k: ["ERROR" if s is None else "CORRECT" for s in v] for k, v in scores.items()}


def _mean_score(scores: Sequence[float | None]) -> float:
    """The mean of an item's judged scores; run health has left out an item
    with none."""
    judged = [float(s) for s in scores if s is not None]
    return sum(judged) / len(judged)


def band_from_null(result: GateResult | WithheldResult) -> float:
    """The null band a same-config pair measured: the wider side of its
    interval, in pp — what `--gate-band` takes on the next real arm."""
    if isinstance(result, WithheldResult):
        raise ValueError("a withheld comparison cannot calibrate a null band")
    return round(max(abs(result.lb_pp), abs(result.ub_pp)), 2)


# ---------------------------------------------------------------- measurement reads

# A benchmark read is an EVALUATION read. A crediting read resolves a memory key
# to all of its rows (one bench search of 25 hits can write ~550 recall events),
# and each judged pass would reinforce the fact plane the next pass ranks
# against, moving results between passes with no code change. So every bench
# body carries these unless the run opts back in with `--credit`.
SEARCH_MEASUREMENT_FIELDS: dict[str, Any] = {"auto_touch": False}
ASK_MEASUREMENT_FIELDS: dict[str, Any] = {"reinforce": False}


def measurement_fields(op: str, *, credit: bool = False) -> dict[str, Any]:
    """The evaluation-read fields for a `memory.search` / `memory.ask` body:
    `{"auto_touch": False}` / `{"reinforce": False}`; empty when the run
    opted in to crediting (`--credit`). Merge them FIRST so an arm's own
    `--ask-json` / `--search-json` still wins."""
    if credit:
        return {}
    if op in ("search", "memory.search"):
        return dict(SEARCH_MEASUREMENT_FIELDS)
    if op in ("ask", "memory.ask"):
        return dict(ASK_MEASUREMENT_FIELDS)
    return {}


# ---------------------------------------------------------------- CLI glue


def add_gate_arguments(
    p: argparse.ArgumentParser, *, repeats: bool = True, credit: bool = True, prefix: str = "gate"
) -> None:
    """The shared flags. `repeats=False` for a bench that already has
    `--repeats` with its own help text, or a command that asks nothing again;
    `credit=False` for a command that reads no memory."""
    p.add_argument(
        f"--{prefix}-failure-limit",
        type=float,
        default=DEFAULT_FAILURE_LIMIT,
        help=f"maximum broken-item share of an arm (0–1; default {DEFAULT_FAILURE_LIMIT}). "
        "A share above the limit, or an unfinished item at any limit, withholds the comparison",
    )
    if repeats:
        p.add_argument(
            "--repeats",
            type=int,
            default=1,
            help="ask+judge each item N times on the same retrieval and keep the per-item "
            "MAJORITY label (tie = WRONG); reports the per-item flip rate beside the "
            f"delta. Gate runs use {GATE_REPEATS}; default 1.",
        )
    p.add_argument(
        f"--{prefix}",
        action="store_true",
        help="print the statistical verdict block of a published comparison: delta, 95%% "
        "paired clustered bootstrap CI over majority labels, per-item flip rate and a "
        "verdict pass|fail|unresolved (unresolved = the CI straddles the threshold; inside "
        "a measured null band it is the noise floor, not a null). Run health is checked on every "
        "comparison, with or without this flag, and a withheld comparison has no block",
    )
    p.add_argument(
        f"--{prefix}-band",
        type=float,
        default=DEFAULT_BAND_PP,
        help=f"the measured null band in pp (default {DEFAULT_BAND_PP}: two identical "
        "single-trial LoCoMo ask runs at n=164); pass the band a null pair measured. An "
        "unresolved reason under the default says the band was not measured for the run, "
        "and a passed band equal to the default reads as the default",
    )
    p.add_argument(
        f"--{prefix}-min-delta",
        type=float,
        default=0.0,
        help="pp threshold the lower bound must clear (0 = any gain; a non-inferiority gate "
        "passes -0.5 and reads pass when the arm is not worse than that)",
    )
    if credit:
        p.add_argument(
            "--credit",
            action="store_true",
            help="opt back in to usage crediting: send the server's defaults (memory.search "
            "auto_touch=true, memory.ask reinforce=true) instead of the evaluation-read "
            "fields; off = every bench read leaves the reinforcement counts alone",
        )
    p.add_argument(
        "--judge-calibration",
        default="",
        help="judge TPR/FPR from bench/judge_calibration.py: a JSON path or "
        "'tpr,fpr,n_pos,n_neg'; the gate's delta and interval are de-attenuated by "
        "Youden's J and widened by the calibration variance. '' = off",
    )


def gate_from_args(
    args: argparse.Namespace,
    a: Mapping[Any, Sequence[str]],
    b: Mapping[Any, Sequence[str]],
    *,
    clusters: Mapping[Any, str] | None = None,
    prefix: str = "gate",
    seed: int = 7,
    expected: Iterable[Any] | None = None,
    broken_a: Mapping[Any, str] | None = None,
    broken_b: Mapping[Any, str] | None = None,
    confirm_few_clusters: int = 0,
) -> GateResult | WithheldResult:
    """`paired_gate` with the shared flags read off the parsed namespace."""
    band = float(getattr(args, f"{prefix}_band", DEFAULT_BAND_PP) or DEFAULT_BAND_PP)
    min_delta = float(getattr(args, f"{prefix}_min_delta", 0.0) or 0.0)
    cal = parse_calibration(str(getattr(args, "judge_calibration", "") or ""))
    return paired_gate(
        a,
        b,
        clusters=clusters,
        band_pp=band,
        min_delta_pp=min_delta,
        calibration=cal,
        seed=seed,
        expected=expected,
        broken_a=broken_a,
        broken_b=broken_b,
        failure_limit=getattr(args, f"{prefix}_failure_limit", DEFAULT_FAILURE_LIMIT),
        confirm_few_clusters=confirm_few_clusters,
    )


def printed_lines(
    result: GateResult | WithheldResult, args: argparse.Namespace | None, *, prefix: str = "gate"
) -> list[str]:
    """The lines a harness prints for a pair the gate read. Run health prints
    whatever the flags, so the excluded count stands beside every report, and
    so does the reason a pair is withheld. `--gate` adds the statistical
    verdict block of a published pair."""
    if isinstance(result, WithheldResult) or getattr(args, prefix, False):
        return result.lines()
    return result.health_lines()


def _row_key(r: Mapping[str, Any], keys: Sequence[str]) -> Any:
    if len(keys) == 1:
        return str(r.get(keys[0], ""))
    return tuple(str(r.get(x, "")) for x in keys)


def labels_by_key(
    rows: Iterable[Mapping[str, Any]],
    *,
    key: str | Sequence[str],
    label: str = "label",
    repeat_labels: str = "repeat_labels",
) -> dict[Any, list[str]]:
    """CSV/JSON rows → {item key: per-run labels}: the `repeat_labels` cell
    when the row has one, else the single `label`."""
    keys = [key] if isinstance(key, str) else list(key)
    out: dict[Any, list[str]] = {}
    for r in rows:
        k: Any = _row_key(r, keys)
        reps = split_labels(str(r.get(repeat_labels, "") or ""))
        out[k] = reps if reps else [normalize_label(r.get(label, ""))]
    return out


def group_by(
    rows: Iterable[Mapping[str, Any]], *, key: str | Sequence[str], field: str
) -> dict[Any, str]:
    """{item key: cluster label} from a row field (conversation, question type)."""
    keys = [key] if isinstance(key, str) else list(key)
    out: dict[Any, str] = {}
    for r in rows:
        k: Any = _row_key(r, keys)
        out[k] = str(r.get(field, "") or "")
    return out


__all__ = [
    "ASK_MEASUREMENT_FIELDS",
    "DEFAULT_BAND_PP",
    "DEFAULT_FAILURE_LIMIT",
    "FEW_CLUSTERS",
    "GATE_REPEATS",
    "GateResult",
    "JUDGE_J_FLOOR",
    "JudgeCalibration",
    "JudgeFloorError",
    "RunHealth",
    "SEARCH_MEASUREMENT_FIELDS",
    "SIGN_FLIP_ALPHA",
    "ScoreGateResult",
    "VERDICTS",
    "Verdict",
    "WORST_FIRST",
    "WithheldResult",
    "add_gate_arguments",
    "agreement",
    "band_from_null",
    "flip_rate",
    "gate_from_args",
    "group_by",
    "identical_share",
    "is_unstable",
    "judged_set_size",
    "labels_by_key",
    "majority_label",
    "mean_labels",
    "measurement_fields",
    "normalize_label",
    "paired_gate",
    "paired_score_gate",
    "parity_thresholds",
    "parse_calibration",
    "printed_lines",
    "split_labels",
    "verdict_for",
    "worst",
]
