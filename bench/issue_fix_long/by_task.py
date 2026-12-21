#!/usr/bin/env python3
"""Prints the long tasks one by one from a rows file: a session's dollars and seconds, by arm.

    python3 bench/issue_fix_long/by_task.py bench/results/issue_fix_long_sessions.tsv
    python3 bench/issue_fix_long/by_task.py bench/results/issue_fix_timeline_sessions.tsv
    python3 bench/issue_fix_long/by_task.py bench/results/issue_fix_long_sessions.tsv requests

The tasks are the 23 of tasks.json beside this file, each linked to its bug report. A repetition
of a task counts when both arms hold a session of it that is valid and not set aside (a rows file
without those columns holds counted sessions only). Dollars and seconds are means over the task's
counted repetitions; with one to five repetitions a task they are noisy, and the benchmark's own
reader gives the totals' intervals. With "requests" after the file the script prints instead how
many counted repetitions the session with Loom made fewer, as many and more model requests in, and
how many of each cost more with Loom.
"""

import csv
import json
import sys
from pathlib import Path
from typing import Any

Task = dict[str, Any]  # a task of tasks.json
Pair = tuple[dict[str, str], dict[str, str]]  # a repetition's sessions: without Loom, with Loom


def line(name: str, pairs: list[Pair]) -> str:
    cells = [name, str(len(pairs))]
    for column, digits in (("dollars", 3), ("wall_seconds", 0)):
        without, loom = (sum(float(p[arm][column]) for p in pairs) / len(pairs) for arm in (0, 1))
        cells.append(f"{without:.{digits}f} → {loom:.{digits}f}")
        cells.append(f"{100 * (loom / without - 1):+.0f}%".replace("-", "−"))
    return "| " + " | ".join(cells) + " |"


def repetitions(rows_file: str) -> list[tuple[Task, list[Pair]]]:
    """Each task of tasks.json that the rows hold, with its counted repetitions."""
    tasks = json.loads(Path(__file__).with_name("tasks.json").read_text(encoding="utf-8"))
    with open(rows_file, encoding="utf-8", newline="") as f:
        rows = [
            r
            for r in csv.DictReader(f, delimiter="\t")
            if r.get("state", "valid") == "valid" and not r.get("set_aside")
        ]
    by_arm = {(r["task"], r["repetition"], r["arm"]): r for r in rows}
    out = []
    for t in tasks:
        reps = sorted({k[1] for k in by_arm if k[0] == t["id"]})
        counted = [
            (by_arm[t["id"], rep, "N"], by_arm[t["id"], rep, "L"])
            for rep in reps
            if (t["id"], rep, "N") in by_arm and (t["id"], rep, "L") in by_arm
        ]
        if counted:
            out.append((t, counted))
    return out


def report(task: Task) -> str:
    """A long task's bug report: the issue its id numbers, or the pull request after "pr"."""
    number = task["id"].rsplit("-", 1)[1]
    kind = f"pull/{number[2:]}" if number.startswith("pr") else f"issues/{number}"
    return f"https://github.com/{task['repository']}/{kind}"


def table(rows_file: str) -> list[str]:
    by_task = repetitions(rows_file)
    out = [line(f"[`{t['id']}`]({report(t)})", pairs) for t, pairs in by_task]
    return [*out, line("All long tasks", [p for _, pairs in by_task for p in pairs])]


def by_requests(rows_file: str) -> list[str]:
    """Counted repetitions by the requests the session with Loom made against the one without."""
    split = {"fewer": [0, 0], "as many": [0, 0], "more": [0, 0]}
    for _, pairs in repetitions(rows_file):
        for without, loom in pairs:
            saved = int(without["answered_requests"]) - int(loom["answered_requests"])
            kind = split["fewer" if saved > 0 else "more" if saved < 0 else "as many"]
            kind[0] += 1
            kind[1] += float(loom["dollars"]) > float(without["dollars"])
    return [
        f"{k} requests with Loom: {n} repetitions, {d} cost more" for k, (n, d) in split.items()
    ]


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3) or sys.argv[2:] not in ([], ["requests"]):
        sys.exit(__doc__)
    print("\n".join((by_requests if sys.argv[2:] else table)(sys.argv[1])))
