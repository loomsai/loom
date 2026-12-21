"""The committed long-task rows reproduce what the results page quotes, and the sealed texts are intact."""

import hashlib
import json
import re
import runpy
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "bench" / "issue_fix_long"
RUN_OUTPUT = ROOT / "bench" / "results" / "issue_fix_long.txt"

# Lines the page's table, verdicts and bullets quote: in the reader's output and in the run's own.
QUOTED = (
    "THE OLDER GROUP (fixes merged before 2026-07-01), read alone: 5 distinct tasks (5 graded), "
    "23 sessions a side, resolved No Loom 16 / Loom 15 of 23 graded sessions a side",
    "   dollars per resolved issue +10.9% [-20.7, +55.9]; "
    "seconds per resolved issue -6.5% [-27.8, +24.7]",
    "   dollars a session +4.0% [-4.2, +13.9]; seconds a session -12.4% [-23.8, +0.8]; "
    "requests a session -2.2% [-7.7, +7.0]",
    "THE DECISION RULE, the older group: dollars per resolved issue: NOT SHOWN; "
    "seconds per resolved issue: NOT SHOWN; arm L's dollars a session are lower in 2 of 5 tasks",
    "THE NEWER GROUP (fixes merged on or after 2026-07-01), read alone: 18 distinct tasks "
    "(14 graded), 88 sessions a side, resolved No Loom 18 / Loom 18 of 68 graded sessions a side",
    "   dollars per resolved issue -7.1% [-34.7, +24.0]; "
    "seconds per resolved issue -14.9% [-42.1, +16.2]",
    "   dollars a session -6.9% [-18.3, +5.5]; seconds a session -18.1% [-28.8, -4.0]; "
    "requests a session -13.1% [-24.7, -1.1]",
    "THE DECISION RULE, the newer group: seconds a session: SHOWN; dollars a session: LEVEL",
    "      dollars a session +9.2% [+0.3, +21.6]; seconds a session -0.7% [-15.6, +14.6]; "
    "requests a session +2.7% [-4.9, +13.6]",
    "      dollars a session -2.3% [-15.1, +12.0]; seconds a session -7.6% [-27.4, +9.0]; "
    "requests a session -8.4% [-22.1, +5.5]",
    "      dollars a session +9.2% [-2.2, +22.1]; seconds a session +26.8% [+1.1, +48.4]; "
    "requests a session +5.3% [-5.3, +16.3]",
)
# The sign-flip test is the reader's addition: the run's own output does not hold it.
SIGN_FLIP = (
    "dollars per resolved issue: p = 0.6250 over 4 tasks",
    "seconds a session: p = 0.0157 over 18 tasks",
    "dollars a session: p = 0.2220 over 18 tasks",
)


def _read(*args: str) -> str:
    cmd = [sys.executable, str(BENCH / "read.py"), *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def test_reader_selftest() -> None:
    _read("--selftest")


def test_rows_reproduce_what_the_page_quotes() -> None:
    out = _read(str(ROOT / "bench/results/issue_fix_long_sessions.tsv"), str(BENCH / "tasks.json"))
    run = RUN_OUTPUT.read_text(encoding="utf-8").splitlines()
    for line in QUOTED:
        assert line in out.splitlines(), line
        assert line in run, line
    for line in SIGN_FLIP:
        assert line in out, line


def test_run_output_holds_the_other_quoted_readings() -> None:
    # Quoted from the run's output alone: the reader's seconds differ in the last printed digit.
    run = RUN_OUTPUT.read_text(encoding="utf-8")
    for part in (
        "dollars a session -12.9% [-29.1, +3.9]; seconds a session -26.4% [-35.1, -12.3]",
        "dollars per resolved issue +44.7% [-2.1, +227.9]",
        "N 73, L 70 of the counted repetitions",
    ):
        assert part in run, part


def test_hook_text_file_holds_the_quoted_counts() -> None:
    lines = (ROOT / "bench/results/issue_fix_long_hook_text.tsv").read_text(encoding="utf-8")
    head, *rows = (x.split("\t") for x in lines.splitlines())
    loom = [dict(zip(head, r, strict=True)) for r in rows if r[head.index("arm")] == "L"]
    none = [dict(zip(head, r, strict=True)) for r in rows if r[head.index("arm")] == "N"]

    def total(of: list[dict[str, str]], column: str) -> int:
        return sum(int(r[column]) for r in of)

    assert (len(loom), len(none)) == (115, 111)
    assert total(loom, "SessionStart_context_chars") == 132981
    assert total(loom, "UserPromptSubmit_context_chars") == 117560
    assert total(loom, "PostToolUse_context_chars") == 69359
    assert sum(int(r["PostToolUse_context_chars"]) > 0 for r in loom) == 74
    assert all(int(r["SessionStart_context_chars"]) > 0 for r in loom)
    assert all(int(r["UserPromptSubmit_context_chars"]) > 0 for r in loom)
    assert round(total(loom, "first_request_prompt_tokens") / 115) == 21087
    assert round(total(none, "first_request_prompt_tokens") / 111) == 19016
    assert total(loom, "PreToolUse_hook_runs") == 4465
    assert total(loom, "PreToolUse_context_chars") == 0
    assert total(loom, "PreToolUse_answers") == 0
    assert total(loom, "PreToolUse_rewritten_inputs") == 1
    assert total(loom, "loom_tool_calls") == 0
    counts = head[head.index("first_request_prompt_tokens") + 1 :]
    assert all(int(r[k]) == 0 for r in none for k in counts)
    rows_file = (ROOT / "bench/results/issue_fix_long_sessions.tsv").read_text(encoding="utf-8")
    sessions = [x.split("\t")[:4] for x in rows_file.splitlines()[1:]]
    assert sessions == [r[:4] for r in rows]  # the same 226 sessions, in the same order
    assert round(sum(float(x.split("\t")[4]) for x in rows_file.splitlines()[1:]), 2) == 49.22


def test_reader_refuses_a_row_that_is_not_nine_cells(tmp_path: Path) -> None:
    rows = (ROOT / "bench/results/issue_fix_long_sessions.tsv").read_text(encoding="utf-8")
    head, first, *_ = rows.splitlines()
    for bad in (first + "\tyes", first.rsplit("\t", 2)[0]):  # ten cells, eight cells
        (tmp_path / "rows.tsv").write_text(f"{head}\n{bad}\n", encoding="utf-8")
        cmd = [sys.executable, str(BENCH / "read.py"), str(tmp_path / "rows.tsv")]
        got = subprocess.run([*cmd, str(BENCH / "tasks.json")], capture_output=True, text=True)
        assert got.returncode != 0 and "nine tab-separated cells" in got.stderr, bad


def test_sealed_texts_are_byte_for_byte() -> None:
    full = hashlib.sha256((BENCH / "preregistration-full.txt").read_bytes()).hexdigest()
    sealed = (BENCH / "preregistration.txt").read_bytes()
    assert sealed.decode("utf-8").rstrip().endswith(full)
    assert (
        hashlib.sha256(sealed).hexdigest()
        == "ac08ee5e25c837972e3e1e567941cc663d3d9bfacd75a4bebb9ae1add23d48e3"
    )
    assert (
        hashlib.sha256(RUN_OUTPUT.read_bytes()).hexdigest()
        == "9b4df08687e71f4cb6b8688f9d4170d6e0b7fdd77a945fd389428a199857af3f"
    )


def test_the_task_by_task_tables_on_the_page_are_what_the_rows_give() -> None:
    def cells(line: str) -> list[str]:
        return [c.strip() for c in line.strip().strip("|").split("|")]

    page = (ROOT / "docs/benchmarks/results.md").read_text(encoding="utf-8")
    for lead_in, rows in (
        ("**In the [issue-fix timeline]", "issue_fix_timeline_sessions.tsv"),
        ("**In the [long-task benchmark]", "issue_fix_long_sessions.tsv"),
    ):
        block = page.split(lead_in)[1].split("\n\n")[1].splitlines()[2:]  # under the header rows
        cmd = [sys.executable, str(BENCH / "by_task.py"), str(ROOT / "bench/results" / rows)]
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.splitlines()
        assert len(out) == 24 and [cells(x) for x in block] == [cells(x) for x in out]


def test_the_tasks_table_links_each_report_and_both_commits() -> None:
    report = runpy.run_path(str(BENCH / "by_task.py"))["report"]
    page = (ROOT / "docs/benchmarks/issue-fix-long.md").read_text(encoding="utf-8")
    commits = json.loads((ROOT / "bench/issue_fix_timeline/tasks.json").read_text(encoding="utf-8"))
    commits = {t["id"]: t for t in commits}
    tasks = json.loads((BENCH / "tasks.json").read_text(encoding="utf-8"))
    for t in tasks:
        (row,) = [x for x in page.splitlines() if x.startswith(f"| `{t['id']}`")]
        repo = f"https://github.com/{t['repository']}"
        assert f"({report(t)})" in row, t["id"]
        for commit in ("base_commit", "fix_commit"):
            assert f"({repo}/commit/{commits[t['id']][commit]})" in row, (t["id"], commit)
    assert len(tasks) == 23


def test_the_page_counts_the_repetitions_where_loom_saved_no_request() -> None:
    page = " ".join((ROOT / "docs/benchmarks/results.md").read_text(encoding="utf-8").split())
    for rows, repetitions in (
        ("issue_fix_timeline_sessions.tsv", 44),
        ("issue_fix_long_sessions.tsv", 111),
    ):
        cmd = [sys.executable, str(BENCH / "by_task.py"), str(ROOT / "bench/results" / rows)]
        out = subprocess.run([*cmd, "requests"], capture_output=True, text=True, check=True).stdout
        fewer, fewer_dearer, same, same_dearer, more, more_dearer = map(
            int, re.findall(r"\d+", out)
        )
        assert fewer + same + more == repetitions
        assert (
            f"made fewer requests in {fewer} of the {repetitions} counted repetitions and cost more "
            f"in {fewer_dearer} of those; as many in {same} and cost more in {same_dearer}; more in "
            f"{more} and cost more in {more_dearer}." in page
        ), rows


def test_the_runner_covers_every_long_task_and_reads_a_stream(tmp_path: Path) -> None:
    run = runpy.run_path(str(BENCH / "run.py"))
    tasks = run["tasks"]()
    assert len(tasks) == 23 and {t["repository"] for t in tasks} == set(run["INSTALL"])
    listed = json.loads((BENCH / "tasks.json").read_text(encoding="utf-8"))
    assert {t["id"] for t in tasks} == {t["id"] for t in listed}  # the list by_task.py reads
    assert all(len(t["base_commit"]) == 40 for t in tasks)

    env = dict(line.split("=", 1) for line in run["settings"]().splitlines())
    entries = json.loads(env.pop("LOOM_CODE_REPOS_JSON"))
    assert len({e["namespace"] for e in entries}) == len({e["git_dir"] for e in entries}) == 23
    assert len({e["org"] for e in entries}) == 23  # an org a task: each index is its org's trunk
    assert env["LOOM_AUTH_REQUIRED"] == "true" and env["LOOM_CODE_INGEST_ENABLED"] == "false"
    assert env["LOOM_CODE_TRACE_LOG_ENABLED"] == env["LOOM_CODE_SEARCH_MEMO_ENABLED"] == "false"
    reference = (ROOT / "docs/reference/configuration.md").read_text(encoding="utf-8")
    assert [name for name in env if name not in reference] == []  # each is a setting of the server

    rows_file = ROOT / "bench/results/issue_fix_long_sessions.tsv"
    with rows_file.open(encoding="utf-8") as f:
        assert f.readline().split() == run["COLUMNS"]  # a row of the runner is a committed row

    said = run["prompt"](tasks[0], "A title\n\nA body")
    assert said.startswith("Fix this bug") and tasks[0]["base_commit"] in said and "A body" in said

    stream = tmp_path / "stream.jsonl"
    rows = [
        {"type": "system", "subtype": "init", "plugins": [{"name": "clickhouse-loom"}]}
        | {"mcp_servers": [{"name": "plugin:clickhouse-loom:loom", "status": "connected"}]},
        {"type": "assistant", "message": {"id": "a"}},
        {"type": "assistant", "message": {"id": "a"}},  # one request, two content rows
        {"type": "assistant", "message": {"id": "b"}},
        {"type": "result", "subtype": "success", "total_cost_usd": 0.25},
    ]
    stream.write_text("\n".join(map(json.dumps, rows)) + '\n{"cut', encoding="utf-8")
    assert run["measures"](stream) == (0.25, 2, True)
    stream.write_text(json.dumps(rows[-1]), encoding="utf-8")
    assert run["measures"](stream) == (0.25, 0, False)
    # A session the agent ended on an error has a bill and no row: its dollars read as 0.
    for failed in ({"subtype": "error_during_execution"}, {"subtype": "success", "is_error": True}):
        stream.write_text(json.dumps(rows[-1] | failed), encoding="utf-8")
        assert run["measures"](stream) == (0.0, 0, False)
