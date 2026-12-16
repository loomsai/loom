#!/usr/bin/env python3
"""Regression record grade: does a merged PR's review brief, its history read as it stood
before the PR merged, flag the PRs a client graded as bugs? It reads one brief per labelled
PR with `code.review_brief` (`history_at_merge: true`) and scores the history section
against the labels; the method is in docs/benchmarks/results.md (regression record against
confirmed bugs).

  python bench/regression_record_grade.py --dry
  python bench/regression_record_grade.py --base-url <server> --token <viewer token> \\
      --org <org> --namespace <code namespace> --labels <file> \\
      --out bench/results/regression_record_grade
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

# A brief, or why there is none to score
Fetch = Callable[[int], Awaitable[dict[str, Any] | str]]
CONSUMER = "eval-regression-grade"  # a measurement label: the read stores nothing


def labels_from_runs(pages: list[dict[str, Any]]) -> tuple[dict[int, str], int]:
    """(labels, conflicts): the labels in `run.list` pages of label runs, the PR read from
    the run's `metadata.pr_number` and the label from its `grade`. A PR one run grades
    `fail` and another `pass` is `fail`: cleared of one bug, it can still have shipped
    another. `conflicts` counts those PRs."""
    grades: dict[int, set[str]] = {}
    for page in pages:
        for run in page.get("runs") or []:
            run_id, label = run.get("run_id"), run.get("grade")
            n = (run.get("metadata") or {}).get("pr_number")
            if not isinstance(n, int) or n <= 0:
                raise SystemExit(f"run {run_id!r} has no metadata.pr_number")
            if label not in ("fail", "pass"):
                raise SystemExit(f"a label is fail or pass; run {run_id!r} is {label!r}")
            grades.setdefault(n, set()).add(label)
    labels = {n: "fail" if "fail" in g else "pass" for n, g in grades.items()}
    return labels, sum(len(g) == 2 for g in grades.values())


def read_labels(path: str) -> tuple[dict[int, str], int]:
    """A client's labels: {"<pr>": "fail" | "pass"}, or the `run.list` pages of its label
    runs, one page or a list of them; with the count of PRs the runs grade both ways."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and "runs" in data:
        data = [data]
    if isinstance(data, list):
        labels, conflicts = labels_from_runs(data)
    else:
        labels, conflicts = {int(k): v for k, v in data.items()}, 0
    wrong = sorted(n for n, grade in labels.items() if grade not in ("fail", "pass"))
    if wrong:
        raise SystemExit(f"a label is fail or pass; PRs {wrong[:5]} are not")
    return labels, conflicts


def flags_of(brief: dict[str, Any]) -> dict[str, bool] | str:
    """Every flag rule the harness scores, or why the brief cannot be scored. A PR that
    touches no function the index holds has an empty record (`no_symbols`), which flags
    nothing; a brief whose touched functions were not read has a failed history, or a
    `diff_empty` paths cause when git read the merge diff as empty."""
    sections = brief.get("sections") or {}
    paths = sections.get("paths") or {}
    if "diff_empty" in (paths.get("causes") or []):
        # git read the merge diff as empty: the touched functions are unknown, not absent
        return "diff_empty"
    history = sections.get("history") or {}
    no_symbols = history.get("status") == "empty" and history.get("verdict") == "no_symbols"
    if history.get("status") != "served" and not no_symbols:
        return "history_not_served"
    if not history.get("before"):
        # a server that does not know `history_at_merge` serves the history up to its head
        return "history_not_at_merge"
    if history.get("failed"):
        # a record read failed: the flags it would add are missing
        return "history_partial"
    return {
        "regressions": history.get("verdict") == "regressions",
        "five_files_or_more": int(paths.get("rows_total") or 0) >= 5,
    }


RULES = ("regressions", "five_files_or_more")


@dataclass
class Kept:
    pr: int
    bug: bool
    verdict: str  # the history section's
    flags: dict[str, bool]  # by rule
    regression_prs: list[int]  # every PR the rows list: the evidence behind `regressions`


async def grade(labels: dict[int, str], fetch: Fetch) -> tuple[list[Kept], dict[str, int]]:
    """The scored PRs, and the labelled PRs left out, by label and reason."""
    kept: list[Kept] = []
    not_kept: Counter[str] = Counter()
    for n in sorted(labels):
        brief = await fetch(n)
        if isinstance(brief, str):
            not_kept[f"{labels[n]}/{brief}"] += 1
            continue
        got = flags_of(brief)
        if isinstance(got, str):
            not_kept[f"{labels[n]}/{got}"] += 1
            continue
        history = brief["sections"]["history"]
        listed = [
            int(e["pr_number"])
            for r in history.get("rows") or []
            for e in r.get("regression_prs") or []
        ]
        kept.append(Kept(n, labels[n] == "fail", str(history.get("verdict")), got, listed))
    return kept, dict(sorted(not_kept.items()))


def ratio(k: int, n: int) -> float | None:
    """`k` in `n`, or None when `n` is 0: a share of nothing is not a measurement."""
    return round(k / n, 3) if n else None


def wilson(k: int, n: int, z: float = 1.96) -> list[float]:
    """The 95% Wilson interval of `k` in `n`; [0, 1] for 0 in 0."""
    if not n:
        return [0.0, 1.0]
    p = k / n
    d = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(mid - half, 3), round(mid + half, 3)]


def score(kept: list[Kept]) -> dict[str, Any]:
    """Each rule over the scored PRs, against their base rate."""
    bugs = [k for k in kept if k.bug]
    others = [k for k in kept if not k.bug]
    base = ratio(len(bugs), len(kept))
    rules: dict[str, Any] = {}
    for rule in RULES:
        tp = sum(k.flags[rule] for k in bugs)
        fp = sum(k.flags[rule] for k in others)
        precision = ratio(tp, tp + fp)
        rules[rule] = {
            "bugs_flagged": tp,
            "others_flagged": fp,
            "recall": ratio(tp, len(bugs)),
            "recall_ci95": wilson(tp, len(bugs)),
            "others_rate": ratio(fp, len(others)),
            "precision": precision,
            "lift": round(precision / base, 2) if precision is not None and base else None,
        }
    return {"prs": len(kept), "bugs": len(bugs), "base_rate": base, "rules": rules}


# A 503 or a missing brief is read at most READS times, waiting between reads the 503's
# Retry-After (capped at RETRY_MAX_S) or RETRY_WAIT_S
READS = 4
RETRY_WAIT_S = 5.0
RETRY_MAX_S = 60.0


def retry_wait(headers: Any) -> float:
    """The wait a 503's Retry-After asks for, at most `RETRY_MAX_S`; `RETRY_WAIT_S` when it
    is absent or a date."""
    try:
        return min(float(headers.get("retry-after") or RETRY_WAIT_S), RETRY_MAX_S)
    except ValueError:
        return RETRY_WAIT_S


def http_fetch(
    client: Any, org: str, ns: str, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
) -> Fetch:
    """`code.review_brief` with the history as at the merge; a PR the ledger does not hold is
    `not_in_ledger`. A 503 (the server's bulk share full) and a brief the server could not
    build (`source: missing`) are read at most `READS` times in all; then they stop the run,
    as any other error does, so that a failure partway does not shrink the set."""

    async def fetch(pr: int) -> dict[str, Any] | str:
        body = {
            "org": org,
            "namespace": ns,
            "pr_number": pr,
            "history_at_merge": True,
            "store": False,
            "sections": ["paths", "history"],
            "consumer": CONSUMER,
        }
        for left in range(READS - 1, -1, -1):
            r = await client.post("/v1/code.review_brief", json=body)
            if r.status_code == 422 and "NOT_IN_LEDGER" in r.text:
                return "not_in_ledger"
            if r.status_code == 503 and left:
                await sleep(retry_wait(r.headers))
                continue
            r.raise_for_status()
            out: dict[str, Any] = r.json()
            if out.get("source") != "missing":
                return out
            if left:
                await sleep(RETRY_WAIT_S)
        raise SystemExit(f"PR {pr}: the server built no brief in {READS} reads (source: missing)")

    return fetch


async def run(
    args: argparse.Namespace, labels: dict[int, str]
) -> tuple[list[Kept], dict[str, int]]:
    import httpx

    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    # a brief is built on each read: 3 s at the median and at most 12 s on ClickHouse/ClickHouse
    async with httpx.AsyncClient(base_url=args.base_url, timeout=300.0, headers=headers) as c:
        return await grade(labels, http_fetch(c, args.org, args.namespace))


def _dry() -> int:
    def brief(verdict: str, listed: list[int], files: int) -> dict[str, Any]:
        rows = [{"qualified_name": "parse", "regression_prs": [{"pr_number": n} for n in listed]}]
        history = {"status": "served", "verdict": verdict, "rows": rows, "before": "2026-01-01"}
        return {"sections": {"paths": {"rows_total": files}, "history": history}}

    briefs: dict[int, dict[str, Any] | str] = {
        1: brief("regressions", [7], 6),
        2: brief("clean", [], 1),
        3: "not_in_ledger",
    }

    async def fetch(pr: int) -> dict[str, Any] | str:
        return briefs[pr]

    kept, not_kept = asyncio.run(grade({1: "fail", 2: "pass", 3: "pass"}, fetch))
    s = score(kept)
    assert s["rules"]["regressions"]["recall"] == 1.0 and not_kept == {"pass/not_in_ledger": 1}, s
    print(json.dumps({**s, "not_kept": not_kept}, indent=2))
    print("--dry self-check passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--base-url", default="http://localhost:7777")
    ap.add_argument("--token", default="")
    ap.add_argument("--org", default="dev")
    ap.add_argument("--namespace", default="code-clickhouse")
    ap.add_argument(
        "--labels", default="", help='JSON {"<pr>": "fail" | "pass"}, or run.list pages'
    )
    ap.add_argument("--out", default="", help="write <out>.json (summary) and <out>.jsonl (PRs)")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args(argv)
    if args.dry:
        return _dry()
    if not args.labels:
        ap.error("--labels is required")
    labels, conflicts = read_labels(args.labels)
    kept, not_kept = asyncio.run(run(args, labels))
    summary = {**score(kept), "not_kept": not_kept, "label_conflicts": conflicts}
    print(json.dumps(summary, indent=2))
    if args.out:
        with open(f"{args.out}.json", "w", encoding="utf-8") as f:
            f.write(json.dumps(summary, indent=2) + "\n")
        with open(f"{args.out}.jsonl", "w", encoding="utf-8") as f:
            f.writelines(json.dumps(asdict(k), sort_keys=True) + "\n" for k in kept)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
