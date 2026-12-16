"""The release replay's labels: which marks a person labels, and what the labels decide.

The history replay (`living_docs_replay.py`) writes every mark part it saw open to
`marks.jsonl` and every change a quiet rule let through to `suppressed.jsonl`, in its
output directory. This script draws from those files, writes the files a person fills
in, and scores them against the release gate:

    sample             --n opened marks drawn uniformly (the overall figure), then each
                       marginal (channel, change kind, and each channel's marks other than
                       body, its figure when body fails) topped up to FLOOR labels drawn
                       within it (`top_up` names the marginals that drew a row: it counts
                       for those only); a marginal with fewer than FLOOR marks in the
                       replay is labelled whole and scored as `small`. Writes labels.jsonl.
    sample-suppressed  --n suppressed changes drawn uniformly. Writes suppressed_labels.jsonl.
    score              precision = real_drift / labelled, overall and per marginal, each with
                       its Wilson 90 % interval; the suppressed-real share; the decision rule
                       below. Writes score.json and prints the Markdown that goes in
                       docs/benchmarks/results.md.

A person sets each labels.jsonl row's `label` to `real_drift` or `noise` and its `reason`
to one of the reasons of its label (REAL_REASONS, NOISE_REASONS), and each
suppressed_labels.jsonl row's `label` to `would_have_been_real_drift` or `not_drift`.

The decision rule (`decide`), in order:
  1. Body first. When the `body` marginal fails, BODY_MARKS_DEFAULT becomes `label` and the
     release notes say so; the channels (as `channel=<c>,without_body`, topped up to FLOOR
     on their own) and the overall figure are then scored without labelled body marks,
     which no longer demote, so one noisy kind is not counted twice.
  2. The overall figure and every other marginal. The release needs the overall point
     estimate at 70 % or more, at any count. The overall figure, a channel or a change
     kind that fails is listed with its top noise reasons, which name the rule to fix,
     and the replay is run again before the release.
A marginal fails when its point estimate is under 70 % with at least FLOOR labels, or its
Wilson upper bound is under 70 % at any count: a small marginal never fails on its point
estimate alone. Definition kind and the crossed channel x change kind cells are printed as
diagnostics, never decided on.

Run, on the replay's output directory (the same seed draws the same rows):

    export PYTHONPATH=$PWD
    .venv/bin/python bench/living_docs_label.py sample --replay out --n 100 --seed 7
    .venv/bin/python bench/living_docs_label.py sample-suppressed --replay out --n 50 --seed 7
    .venv/bin/python bench/living_docs_label.py score --replay out
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import NormalDist
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.tracker.domain.test_signal import wilson_interval  # noqa: E402

BAR = 0.70  # the release gate: at least 70 % of marks are real drift
FLOOR = 30  # labels a marginal needs before its point estimate decides
Z90 = NormalDist().inv_cdf(0.95)  # a two-sided 90 % interval
P95_UNIT_MARKS_MAX = 1.0  # marks per merged pull request at p95 past which a repository is named
MERGED = frozenset({"merge", "squash", "rebase"})  # the per_unit.csv kinds of a merged pull request

CHANNELS = ("frontmatter", "inline", "automatic")
CHANGE_KINDS = ("signature", "body", "moved", "missing")

LABELS = ("real_drift", "noise")
REAL_REASONS = frozenset({"real_api_change", "real_behaviour_change", "other"})
NOISE_REASONS = frozenset(
    {"renamed_only", "docstring", "member_only", "formatting", "unrelated_body", "other"}
)
REASONS = {"real_drift": REAL_REASONS, "noise": NOISE_REASONS}
SUPPRESSED_LABELS = ("would_have_been_real_drift", "not_drift")
# What a labels.jsonl row copies from its marks.jsonl row.
LABEL_FIELDS = (
    "mark_id",
    "repository",
    "unit",
    "document",
    "section",
    "anchor",
    "channel",
    "change_kind",
    "def_kind",
    "diff_url",
    "revs",
)
# What a suppressed_labels.jsonl row copies from its suppressed.jsonl row.
SUPPRESSED_FIELDS = (
    "change_id",
    "repository",
    "unit",
    "namespace",
    "document",
    "section",
    "section_key",
    "commit",
    "anchor",
    "path",
    "name",
    "rule",
    "diff_url",
    "revs",
)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]], *, append: bool = False) -> None:
    with path.open("a" if append else "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, sort_keys=True) + "\n")


def percentile(values: Sequence[float], q: float) -> float:
    """The nearest-rank `q` quantile of `values` (0 when there are none)."""
    ordered = sorted(values)
    if not ordered:
        return 0.0
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


@dataclass(frozen=True)
class Marginal:
    """The opened marks of one channel or one change kind; `without_body`, a channel's
    marks other than body, which its figure reads once `body` fails."""

    field: str
    value: str
    without_body: bool = False

    @property
    def key(self) -> str:
        """Its name in `top_up`, `small` and the score."""
        return f"{self.field}={self.value}" + (",without_body" if self.without_body else "")

    def holds(self, mark: Mapping[str, Any]) -> bool:
        value: str = mark[self.field]
        return value == self.value and not (self.without_body and mark["change_kind"] == "body")


BY_CHANNEL = tuple(Marginal("channel", c) for c in CHANNELS)
BY_KIND = tuple(Marginal("change_kind", k) for k in CHANGE_KINDS)
WITHOUT_BODY = tuple(Marginal("channel", c, without_body=True) for c in CHANNELS)
MARGINALS = (*BY_CHANNEL, *BY_KIND, *WITHOUT_BODY)  # what `sample` tops up
BODY = Marginal("change_kind", "body")


@dataclass(frozen=True)
class Rate:
    """`k` of `n`, with the Wilson 90 % interval; no point and no interval at n = 0."""

    k: int
    n: int

    @property
    def point(self) -> float | None:
        return self.k / self.n if self.n else None

    @property
    def interval(self) -> tuple[float, float] | None:
        return wilson_interval(self.k, self.n, Z90)

    def as_dict(self) -> dict[str, Any]:
        return {"k": self.k, "n": self.n, "point": self.point, "interval": self.interval}


def fails(rate: Rate) -> bool:
    """The release gate's test: the point estimate under BAR with at least FLOOR labels, or
    the Wilson upper bound under BAR at any count. Nothing labelled fails nothing."""
    interval = rate.interval
    if interval is None:
        return False
    return (rate.n >= FLOOR and rate.k / rate.n < BAR) or interval[1] < BAR


def opened(marks: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The opened mark parts of a replay, in mark id order (what a seed draws from)."""
    return sorted((m for m in marks if m["event"] == "opened"), key=lambda m: m["mark_id"])


def label_row(mark: Mapping[str, Any], top_up: list[str]) -> dict[str, Any]:
    return {**{f: mark[f] for f in LABEL_FIELDS}, "top_up": top_up, "label": "", "reason": ""}


def draw(marks: Iterable[Mapping[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    """`n` opened marks drawn uniformly (`top_up` empty), then for each marginal the marks
    that bring it to FLOOR, drawn uniformly among its marks outside the uniform draw. A
    mark two marginals drew is labelled once; its `top_up` names both."""
    rng = random.Random(seed)
    pool = opened(marks)
    uniform = rng.sample(pool, min(n, len(pool)))
    taken = {m["mark_id"] for m in uniform}
    tops: dict[str, list[str]] = defaultdict(list)
    for marginal in MARGINALS:
        have = sum(1 for m in uniform if marginal.holds(m))
        rest = [m for m in pool if marginal.holds(m) and m["mark_id"] not in taken]
        for m in rng.sample(rest, min(max(0, FLOOR - have), len(rest))):
            tops[m["mark_id"]].append(marginal.key)
    extra = [label_row(m, tops[m["mark_id"]]) for m in pool if m["mark_id"] in tops]
    return [label_row(m, []) for m in uniform] + extra


def draw_suppressed(
    suppressed: Iterable[Mapping[str, Any]], n: int, seed: int
) -> list[dict[str, Any]]:
    pool = sorted(suppressed, key=lambda s: s["change_id"])
    picked = random.Random(seed).sample(pool, min(n, len(pool)))
    return [{**{f: s[f] for f in SUPPRESSED_FIELDS}, "label": ""} for s in picked]


def label_problems(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """Why each malformed labels.jsonl row is not one `score` reads."""
    problems = []
    for i, row in enumerate(rows, 1):
        if missing := [f for f in (*LABEL_FIELDS, "top_up", "label", "reason") if f not in row]:
            problems.append(f"row {i}: no {', '.join(missing)}")
        elif row["label"] and row["label"] not in LABELS:
            problems.append(f"row {i}: label {row['label']!r} is not one of {LABELS}")
        elif row["label"] and row["reason"] not in REASONS[row["label"]]:
            reasons = sorted(REASONS[row["label"]])
            problems.append(f"row {i}: a {row['label']} reason is one of {reasons}")
        elif not row["label"] and row["reason"]:
            problems.append(f"row {i}: a reason with no label")
    return problems


def suppressed_problems(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    return [
        f"row {i}: label {row.get('label')!r} is not one of {SUPPRESSED_LABELS}"
        for i, row in enumerate(rows, 1)
        if row.get("label", "") not in ("", *SUPPRESSED_LABELS)
    ]


def rate_of(rows: Iterable[Mapping[str, Any]], real: str = "real_drift") -> Rate:
    labelled = [r["label"] for r in rows if r["label"]]
    return Rate(labelled.count(real), len(labelled))


def marginal_rows(rows: Iterable[Mapping[str, Any]], marginal: Marginal) -> list[Mapping[str, Any]]:
    """The rows a marginal's estimate reads: its uniform rows and its own top-ups, which
    for a small marginal are every row in it (`draw` labels it whole)."""
    key = marginal.key
    return [r for r in rows if marginal.holds(r) and (not r["top_up"] or key in r["top_up"])]


def top_reasons(rows: Iterable[Mapping[str, Any]], k: int = 3) -> list[str]:
    counts = Counter(r["reason"] for r in rows if r["label"] == "noise")
    return [reason for reason, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:k]]


def small_marginals(marks: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """The keys of the marginals with fewer than FLOOR opened marks in the whole replay."""
    pool = opened(marks)
    return frozenset(mg.key for mg in MARGINALS if sum(1 for m in pool if mg.holds(m)) < FLOOR)


def decide(labels: Sequence[Mapping[str, Any]], small: frozenset[str]) -> dict[str, Any]:
    """The release decision on labelled marks, body first (module docstring). `small`
    names the small marginals, as the score reports them."""
    body_fails = fails(rate_of(marginal_rows(labels, BODY)))
    # labelled body marks no longer demote, so they no longer count against a channel or
    # the overall figure
    channels = WITHOUT_BODY if body_fails else BY_CHANNEL
    scored = {mg.key: marginal_rows(labels, mg) for mg in (*channels, *BY_KIND)}
    marginals = {key: rate_of(rows) for key, rows in scored.items()}
    uniform = [r for r in labels if not r["top_up"] and not (body_fails and BODY.holds(r))]
    overall = rate_of(uniform)
    # the release needs the overall point estimate at BAR, whatever the count
    overall_fails = overall.point is None or overall.point < BAR
    # what to fix is read on the labels the failing figure was scored on
    fix = {"overall": top_reasons(uniform)} if overall_fails else {}
    fix |= {
        key: top_reasons(scored[key])
        for key, rate in marginals.items()
        if key != BODY.key and fails(rate)
    }
    complete = all(r["label"] for r in labels)
    return {
        "complete": complete,
        "overall": overall.as_dict() | {"fails": overall_fails},
        "marginals": {
            key: rate.as_dict() | {"fails": fails(rate), "small": key in small}
            for key, rate in marginals.items()
        },
        "body_marks_default": "label" if body_fails else "demote",
        "fix_before_release": fix,
        "release": complete and not fix,
    }


def diagnostics(labels: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Precision by definition kind and by channel x change kind, over every labelled row:
    printed, never decided on. About 20 cells of about 10 labels each would put some cell
    under BAR by chance in almost every replay."""
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in labels:
        groups[f"def_kind={r['def_kind'] or '-'}"].append(r)
        groups[f"{r['channel']} x {r['change_kind']}"].append(r)
    return {key: rate_of(rows).as_dict() for key, rows in sorted(groups.items())}


def spread(values: Sequence[float]) -> dict[str, float]:
    """Mean, p50 and p95 of `values` (0 for none)."""
    mean = sum(values) / len(values) if values else 0.0
    return {"mean": mean, "p50": percentile(values, 0.5), "p95": percentile(values, 0.95)}


def unit_summary(units: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, dict[str, float]]]:
    """repository -> marks per merged pull request (all, and each channel) -> mean, p50,
    p95, over its merge, squash and rebase units: a pushed series is no pull request."""
    by_repo: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for u in units:
        if u["kind"] in MERGED:
            by_repo[str(u["repository"])].append(u)
    return {
        repo: {col: spread([float(u[col]) for u in rows]) for col in ("marks", *CHANNELS)}
        for repo, rows in sorted(by_repo.items())
    }


def score(replay: Path) -> dict[str, Any]:
    labels = read_jsonl(replay / "labels.jsonl")
    if problems := label_problems(labels):
        raise SystemExit("labels.jsonl:\n  " + "\n  ".join(problems))
    report = decide(labels, small_marginals(read_jsonl(replay / "marks.jsonl")))
    report["diagnostics"] = diagnostics([r for r in labels if r["label"]])
    report["unlabelled"] = sum(1 for r in labels if not r["label"])
    units = unit_summary(_read_csv(replay / "per_unit.csv"))
    report["marks_per_pull_request"] = units
    report["busy_repositories"] = {
        repo: top_reasons(r for r in labels if r["repository"] == repo)
        for repo, cols in units.items()
        if cols["marks"]["p95"] > P95_UNIT_MARKS_MAX
    }
    sup_path = replay / "suppressed_labels.jsonl"
    if sup_path.exists():
        suppressed = read_jsonl(sup_path)
        if problems := suppressed_problems(suppressed):
            raise SystemExit("suppressed_labels.jsonl:\n  " + "\n  ".join(problems))
        rules: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for s in suppressed:
            rules[s["rule"]].append(s)
        report["suppressed"] = {
            "all": rate_of(suppressed, real=SUPPRESSED_LABELS[0]).as_dict(),
            **{
                rule: rate_of(rows, real=SUPPRESSED_LABELS[0]).as_dict()
                for rule, rows in sorted(rules.items())
            },
        }
    return report


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def share_text(rate: Mapping[str, Any]) -> str:
    """A rate's dict as `k/n = point (low–high)`, or `—` with nothing labelled."""
    if rate["point"] is None:
        return "—"
    low, high = rate["interval"]
    return f"{rate['k']}/{rate['n']} = {rate['point']:.1%} ({low:.1%}–{high:.1%})"


def _table(head: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |"]
    return lines + ["| " + " | ".join(row) + " |" for row in rows]


def render(report: Mapping[str, Any]) -> str:
    """The Markdown of a score, as docs/benchmarks/results.md takes it: the decided figures,
    the decision, the diagnostics and the suppressed-real shares."""
    figures = [("overall", report["overall"])] + [
        (name + (" (small)" if rate["small"] else ""), rate)
        for name, rate in report["marginals"].items()
    ]
    lines = _table(
        ("Figure", "Real drift of labelled, 90 % interval", "Fails"),
        ((name, share_text(rate), "yes" if rate["fails"] else "no") for name, rate in figures),
    )
    fix = report["fix_before_release"]
    lines += [
        "",
        f"- Body marks default: `{report['body_marks_default']}`.",
        "- Fix before the release, then replay again:"
        if fix
        else "- Fix before the release: none.",
        *(
            f"  - `{key}`: top noise reasons {', '.join(reasons) or 'none labelled'}."
            for key, reasons in fix.items()
        ),
        f"- Release: {'yes' if report['release'] else 'no'}"
        + ("." if report["complete"] else f" ({report['unlabelled']} rows unlabelled)."),
    ]
    for repo, reasons in report["busy_repositories"].items():
        p95 = report["marks_per_pull_request"][repo]["marks"]["p95"]
        noise = ", ".join(reasons) or "none labelled"
        lines.append(f"- {repo}: {p95:.1f} marks per merged pull request at p95; noise {noise}.")
    lines += [
        "",
        "Diagnostics, never decided on:",
        "",
        *_table(
            ("Cell", "Real drift of labelled, 90 % interval"),
            ((cell, share_text(rate)) for cell, rate in report["diagnostics"].items()),
        ),
    ]
    if "suppressed" in report:
        lines += [
            "",
            *_table(
                ("Quiet rule", "Suppressed changes that were real drift, 90 % interval"),
                ((rule, share_text(rate)) for rule, rate in report["suppressed"].items()),
            ),
        ]
    return "\n".join(lines)


def write_new(path: Path, rows: list[dict[str, Any]], force: bool) -> None:
    if path.exists() and not force:
        raise SystemExit(f"{path} exists (a person's labels?): pass --force to draw again")
    write_jsonl(path, rows)
    print(f"wrote {len(rows)} rows to {path}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="command", required=True)
    for name, n in (("sample", 100), ("sample-suppressed", 50)):
        p = sub.add_parser(name)
        p.add_argument("--replay", type=Path, required=True, help="the replay's output directory")
        p.add_argument("--n", type=int, default=n)
        p.add_argument("--seed", type=int, required=True)
        p.add_argument("--force", action="store_true", help="overwrite an existing label file")
    p = sub.add_parser("score")
    p.add_argument("--replay", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.command == "sample":
        rows = draw(read_jsonl(args.replay / "marks.jsonl"), args.n, args.seed)
        write_new(args.replay / "labels.jsonl", rows, args.force)
    elif args.command == "sample-suppressed":
        rows = draw_suppressed(read_jsonl(args.replay / "suppressed.jsonl"), args.n, args.seed)
        write_new(args.replay / "suppressed_labels.jsonl", rows, args.force)
    else:
        report = score(args.replay)
        (args.replay / "score.json").write_text(json.dumps(report, indent=2, sort_keys=True))
        print(render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
