"""The committed long-task rows reproduce what the results page quotes, and the sealed texts are intact."""

import hashlib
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
