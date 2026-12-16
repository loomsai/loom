"""The timeline benchmark's task list is the one its pre-registration states, and neither file changes."""

import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

BENCH = Path(__file__).resolve().parents[2] / "bench"
HERE = BENCH / "issue_fix_timeline"
TASKS = json.loads((HERE / "tasks.json").read_text(encoding="utf-8"))
TEXT = " ".join((HERE / "preregistration.txt").read_text(encoding="utf-8").split())  # no layout
BY_REPO = {r: [t for t in TASKS if t["repository"] == r] for r in {t["repository"] for t in TASKS}}

# A pre-registration is corrected by an errata file beside it, never by an edit.
SEALED = {
    "preregistration.txt": "489014dd21dc3fa83d24547b924c9b8029d729b700ec2eea4109699b8a74de4a",
    "tasks.json": "ee3e5c5f0b9795cc5eb4b5b1ef7baa0e52a37f2d7a0d26c386e0b1433879e6d5",
}


def test_the_files_are_the_sealed_ones() -> None:
    for name, digest in SEALED.items():
        assert hashlib.sha256((HERE / name).read_bytes()).hexdigest() == digest, name


def test_counts_are_the_stated_ones() -> None:
    stated = "pylint-dev/pylint 30, sympy/sympy 27, pydata/xarray 21, django/django 19, pytest-dev/pytest 18, "
    stated += "python/mypy 16, psf/black 13, astropy/astropy 9"
    assert stated in TEXT
    assert {r: len(ts) for r, ts in BY_REPO.items()} == {
        r: int(n) for r, n in (part.rsplit(" ", 1) for part in stated.split(", "))
    }
    assert len(TASKS) == len({t["id"] for t in TASKS}) == 153 and "153 single-prompt" in TEXT
    graded = sum(t["graded"] for t in TASKS)
    assert graded == 149 and "Graded: 149" in TEXT
    assert f"Two repetitions: {4 * len(TASKS)} sessions" in TEXT
    assert f"{2 * graded} graded task-repetitions" in TEXT
    assert sum(t["multi_file"] for t in TASKS) == 90 and "the 90 multi_file tasks" in TEXT
    assert all(t["id"] in TEXT for t in TASKS if not t["graded"])
    left_out = ("pydata__xarray-11466", "pylint-dev__pylint-8147", "sympy__sympy-28838")
    assert all(i in TEXT for i in left_out) and not {t["id"] for t in TASKS} & set(left_out)
    assert sum("-pr" in t["id"] for t in TASKS) == 12 and "the twelve tasks whose id holds" in TEXT
    assert {t["fix_merged_at"][:4] for t in TASKS} == {"2026"} and "merged in 2026" in TEXT


def test_long_and_ungraded_are_the_long_task_benchmarks() -> None:
    long_tasks = json.loads((BENCH / "issue_fix_long" / "tasks.json").read_text(encoding="utf-8"))
    assert {t["id"] for t in TASKS if t["long"]} == {t["id"] for t in long_tasks}
    assert {t["id"] for t in TASKS if not t["graded"]} == {
        t["id"] for t in long_tasks if not t["graded"]
    }
    assert len(long_tasks) == 23 and "the 23 long tasks" in TEXT


def test_each_repository_is_one_unbroken_order_of_its_history() -> None:
    def at(stamp: str) -> datetime:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))

    for repo, tasks in BY_REPO.items():
        assert [t["position"] for t in tasks] == list(range(1, len(tasks) + 1))
        assert all(t["id"].rsplit("-", 1)[0].replace("__", "/") == repo for t in tasks)
        for before, after in zip(tasks, tasks[1:], strict=False):
            assert at(before["base_committed_at"]) <= at(after["base_committed_at"])
            assert at(before["fix_merged_at"]) <= at(after["base_committed_at"])
            if before["fix_merged_at"] == after["base_committed_at"]:
                assert before["fix_commit"] == after["base_commit"]
    assert len({t["base_commit"] for t in TASKS}) == len(TASKS)
    assert f"all {len(TASKS) - len(BY_REPO)} pairs of neighbouring tasks" in TEXT
    same = sum(
        a["fix_commit"] == b["base_commit"]
        for tasks in BY_REPO.values()
        for a, b in zip(tasks, tasks[1:], strict=False)
    )
    assert same == 17 and "(17 pairs)" in TEXT
    assert max(t["position"] for t in TASKS) == 30 and "30 steps, 8 tasks in the first" in TEXT
    thirds = Counter()
    for tasks in BY_REPO.values():
        cut = len(tasks) // 3
        thirds.update(first=cut, middle=len(tasks) - 2 * cut, last=cut)
    assert f"{thirds['first']}, {thirds['middle']} and {thirds['last']} tasks" in TEXT
