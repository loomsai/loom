"""The timeline benchmark's task list is the one its pre-registration states, no sealed file changes,
and the committed rows reproduce the run's result and hold the counts stated here."""

import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

BENCH = Path(__file__).resolve().parents[2] / "bench"
HERE = BENCH / "issue_fix_timeline"
ROWS = BENCH / "results" / "issue_fix_timeline_sessions.tsv"
RUN_OUTPUT = BENCH / "results" / "issue_fix_timeline.txt"
THIRDS = ("first", "middle", "last")
TASKS = json.loads((HERE / "tasks.json").read_text(encoding="utf-8"))
TEXT = " ".join((HERE / "preregistration.txt").read_text(encoding="utf-8").split())  # no layout
BY_REPO = {r: [t for t in TASKS if t["repository"] == r] for r in {t["repository"] for t in TASKS}}

# A pre-registration is corrected by an errata file beside it, never by an edit.
SEALED = {
    "preregistration.txt": "489014dd21dc3fa83d24547b924c9b8029d729b700ec2eea4109699b8a74de4a",
    "tasks.json": "ee3e5c5f0b9795cc5eb4b5b1ef7baa0e52a37f2d7a0d26c386e0b1433879e6d5",
    "preregistration-errata.txt": "d4bb1eddf54981eb2b8ceffd2029f621d545f6ce8d372622f08fd6bdd44da2e4",
    "read.py": "f0e9d30195711c07150f80904390ff1fff98f88d350c3bbe099dbdeb58d9c67e",
}


def test_the_files_are_the_sealed_ones() -> None:
    for name, digest in SEALED.items():
        assert hashlib.sha256((HERE / name).read_bytes()).hexdigest() == digest, name


def test_the_errata_cites_lines_that_hold_what_it_quotes() -> None:
    lines = (HERE / "preregistration.txt").read_text(encoding="utf-8").splitlines()
    errata = " ".join((HERE / "preregistration-errata.txt").read_text(encoding="utf-8").split())
    assert errata.startswith("Errata to preregistration.txt, written before any session ran")
    for number, words in (
        (49, "chat turns"),
        (50, "only the note stores anything"),
        (64, "there is no"),
        (65, "warm-up: the first session"),
        (66, "Rows a hook can hand to a later"),
        (69, "one row for each tool call"),
        (70, "the turns the session sent"),
        (80, "The two caches"),
        (81, "the server is started again between the"),
        (82, "repetitions."),
        (87, "A dollar no"),
        (89, "all tasks, and to no subset"),
        (95, "the server has stored what those"),
        (96, "sessions handed over"),
        (114, "the spend stops is not valid"),
        (115, "is started again"),
        (116, "is never run again"),
        (118, "is left out of every figure"),
        (122, "a read of the code host's history"),
        (138, "started anew for each reading"),
        (160, "from the same draws"),
        (167, "the rows a namespace held at the start"),
        (169, "the sessions' own records"),
        (170, "handed a row"),
        (189, "The dollars counted"),
        (191, "A run is stopped when"),
        (192, "with the spend of each arm"),
        (193, "no verdict word is given"),
        (208, "the summary"),
        (209, "Of the rows a hook hands on"),
        (210, "gathers along a timeline here is the fix records"),
    ):
        assert words in lines[number - 1], number
        # Cited as a line of the sealed text, not a number that only happens to be in a sentence.
        assert re.search(rf"[Ll]ines? (\d+(, | to | and ))*{number}\b", errata), number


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


def _read(*args: str) -> bytes:
    cmd = [sys.executable, str(HERE / "read.py"), *args]
    return subprocess.run(cmd, capture_output=True, check=True).stdout


def _table(file: Path) -> list[dict[str, str]]:
    head, *rows = (x.split("\t") for x in file.read_text(encoding="utf-8").splitlines())
    return [dict(zip(head, r, strict=True)) for r in rows]


def test_the_reader_is_the_one_the_errata_names_and_passes_its_selftest() -> None:
    assert SEALED["read.py"] in (HERE / "preregistration-errata.txt").read_text(encoding="utf-8")
    _read("--selftest")


def test_the_rows_reproduce_the_runs_output_byte_for_byte() -> None:
    run = RUN_OUTPUT.read_bytes()
    assert _read(str(ROWS), str(HERE / "tasks.json")) == run
    assert (
        hashlib.sha256(run).hexdigest()
        == "f923a25dce4d0db0bf1ba579233e727805c03635651fe26a1d4cec1742ce2dc5"
    )


def test_the_rows_hold_the_counts_beside_the_readers_figures() -> None:
    rows = _table(ROWS)
    valid = [r for r in rows if r["state"] == "valid"]
    assert (len(rows), len(valid)) == (4 * len(TASKS), 610)
    assert round(sum(float(r["dollars"]) for r in rows), 2) == 71.04
    assert round(sum(float(r["dollars"]) for r in valid), 2) == 69.54
    assert Counter(r["arm"] for r in rows if r["set_aside"]) == {"N": 6, "L": 3}
    pairs: dict[tuple[str, str], list[dict[str, str]]] = {}
    for r in rows:
        pairs.setdefault((r["task"], r["repetition"]), []).append(r)
    aside = [k for k, two in pairs.items() if any(r["set_aside"] for r in two)]
    assert (len(aside), sum(k[0].startswith("pylint-dev") for k in aside)) == (8, 7)
    counted = [r for r in valid if (r["task"], r["repetition"]) not in aside]
    assert len(counted) == 2 * 297
    last = {t["id"] for ts in BY_REPO.values() for t in ts[len(ts) - len(ts) // 3 :]}
    left_out = {k for k, two in pairs.items() if any(r["state"] != "valid" for r in two)}
    assert len(left_out) == 1 and all(k[0] in last for k in [*aside, *left_out])
    for arm, a_request in (("L", 0.0159), ("N", 0.0134)):
        mine = [r for r in counted if r["arm"] == arm]
        dollars = sum(float(r["dollars"]) for r in mine)
        assert round(dollars / sum(int(r["answered_requests"]) for r in mine), 4) == a_request


def test_hook_text_file_holds_the_quoted_counts() -> None:
    loom = _table(BENCH / "results" / "issue_fix_timeline_hook_text.tsv")
    valid = [r for r in _table(ROWS) if r["arm"] == "L" and r["state"] == "valid"]
    assert sorted((r["task"], r["repetition"]) for r in loom) == sorted(
        (r["task"], r["repetition"]) for r in valid
    )

    def sessions(column: str) -> list[int]:
        got = [sum(int(r[column]) > 0 for r in loom if r["third"] == t) for t in THIRDS]
        return [sum(got), *got]

    assert [len(loom), *(sum(r["third"] == t for r in loom) for t in THIRDS)] == [305, 100, 106, 99]
    assert sum(r["counts"] == "yes" for r in loom) == 297
    assert Counter(r["handover"] for r in loom) == {
        "before_next_started": 289,
        "last_of_repository": 16,
    }
    assert sessions("conflicts_line_at_start") == [62, 0, 26, 36]
    for never in (
        "mentor_hints_at_start",
        "health_block_at_start",
        "health_line_at_stop",
        "mentor_hint_after_loom_tool",
        "turn_excerpts",
    ):
        assert sessions(never)[0] == 0, never
    assert (sessions("index_pointers")[0], sessions("prompt_recall")[0]) == (297, 283)
    assert sessions("memories_block") == [271, 66, 106, 99]
    assert sessions("passage_citations") == [83, 63, 15, 5]
    assert sessions("file_memories") == [49, 4, 14, 31]


def test_the_printed_settings_list_is_published() -> None:
    settings = (BENCH / "results" / "issue_fix_timeline_settings.txt").read_text(encoding="utf-8")
    assert settings.startswith("The server's settings that differ from the product's defaults")
    for stated in ("LOOM_EMBEDDING_MODEL=local:bge-small", "LOOM_BOOT_MIGRATE=false"):
        assert stated in settings, stated
