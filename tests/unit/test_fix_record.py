"""A coding session that changed code and saw its tests pass leaves one fix record:
what its tool observations must show, what the extractor is asked for, and what the
record is checked against before it is written."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_bulk import MemoryBulkSetInput, MemorySetFromMessagesInput
from server.memory.api.models_observe import ObserveRecordInput
from server.memory.app import extraction_queue, fix_records, observe, pipeline, pipeline_state
from server.memory.app.extract.prompts import _extraction_base_prompt
from server.memory.app.extract.sweep import slim_sweep_system_prompt
from server.memory.app.trajectory_notes import TRAJECTORY_EXTRACTION_INSTRUCTIONS
from server.memory.domain import durable_facts, fact_quality, fix_record
from server.memory.domain.extraction_prompts import (
    _CODING_SESSION_SYSTEM_PROMPT,
    _FIX_RECORD_RULES,
)
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.llm_fake import ScriptedLLM

# The read itself: the unit suite replaces it with a session that made no tool call.
_SESSION_STEPS = fix_records.session_steps
_FILE = "/work/repo/http/parse.py"
_RUN = "pytest tests/test_parse.py -q 2>&1 | tail -5"
_WRONG = (
    "`Request.__init__` in http/request.py indexed the result of `parse_header` in "
    "http/parse.py without a None check, so a None from `parse_header` crashed request "
    "construction."
)
_CAUSE = f"{_WRONG} Fixed in `parse_header` in http/parse.py and `test_empty_header`."


def _edit(path: str = _FILE) -> dict[str, Any]:
    asked = json.dumps({"file_path": path, "old_string": "return None", "new_string": "return ()"})
    return {
        "kind": "file_edit",
        "tool_name": "Edit",
        "narrative": f"[file_edit] tool=Edit\ninput: {asked}\noutput: updated",
        "file_paths": [path],
    }


def _write(path: str, *, created: bool = True) -> dict[str, Any]:
    """A `Write` step as `observe.record` stores it: the tool's result opens with
    whether the call created the file or replaced one that was there."""
    text = "import json\n"
    asked = json.dumps({"file_path": path, "content": text}, separators=(",", ":"))
    answered = {
        "type": "create" if created else "update",
        "filePath": path,
        "content": text,
        "structuredPatch": [],
        "originalFile": None if created else text,
    }
    shown = json.dumps(answered, separators=(",", ":"))
    return {
        "kind": "file_edit",
        "tool_name": "Write",
        "narrative": f"[file_edit] tool=Write\ninput: {asked}\noutput: {shown}",
        "file_paths": [path],
    }


def _run(stdout: str, command: str = _RUN, *, failed: bool = False) -> dict[str, Any]:
    """A command step as `observe.record` stores it: the plugin sends the tool's input
    and response as JSON, cut at 800 characters."""
    asked = json.dumps({"command": command, "description": "Run the tests"})
    shown = json.dumps({"stdout": stdout, "stderr": "", "interrupted": False})
    if len(shown) > 800:
        shown = shown[:786].rstrip() + "\n…[truncated]"
    if failed:
        narrative = f"[error] tool=Bash\ninput: {asked}\nerror: {stdout}"
        return {"kind": "error", "tool_name": "Bash", "narrative": narrative, "error": stdout}
    narrative = f"[command_run] tool=Bash\ninput: {asked}\noutput: {shown}"
    return {"kind": "command_run", "tool_name": "Bash", "narrative": narrative, "file_paths": []}


def _shell(command: list[str], output: str, *, key: str = "command") -> dict[str, Any]:
    """A command step of a shell tool whose input names the command as an argv array."""
    asked = json.dumps({key: command, "workdir": "/work/repo"})
    narrative = (
        f"[command_run] tool=shell\ninput: {asked}\noutput: {json.dumps({'output': output})}"
    )
    return {"kind": "command_run", "tool_name": "shell", "narrative": narrative}


def _ended(stdout: str, command: str = _RUN, *, room: int = 690) -> dict[str, Any]:
    """A command step as the plugin sends a long output: the JSON the tool answered
    with, whose stream keeps its last whole lines after the mark of the cut."""
    kept = stdout[-room:]
    kept = kept[kept.index("\n") :] if len(kept) < len(stdout) else kept
    mark = f"…[{len(stdout) - len(kept)} chars elided]" if len(kept) < len(stdout) else ""
    asked = json.dumps({"command": command, "description": "Run the tests"})
    shown = json.dumps({"stdout": mark + kept, "stderr": "", "interrupted": False})
    assert len(shown) <= 800
    narrative = f"[command_run] tool=Bash\ninput: {asked}\noutput: {shown}"
    return {"kind": "command_run", "tool_name": "Bash", "narrative": narrative, "file_paths": []}


_PASS = "..\n2 passed in 0.03s"
_FAIL = "F.\n1 failed, 1 passed in 0.04s"
# Two runs of one command: the first one's failure is further from the end than the
# client keeps, and the end shows the pass of the second.
_SECOND_PASSED = (
    "F\n1 failed in 0.10s\n" + "tests/b.py::test_x PASSED\n" * 40 + "40 passed in 0.31s"
)
# A poll of a background command's output: its input names no command.
_POLL = {
    "kind": "command_run",
    "tool_name": "BashOutput",
    "narrative": '[command_run] tool=BashOutput\ninput: {"bash_id": "bash_1"}\noutput: '
    + json.dumps({"stdout": _PASS, "stderr": "", "status": "completed"}),
}
_KEY = fix_record.record_key(_CAUSE)
_ACTIVITY = fix_record.Activity(edited=(_FILE,), commands=(_RUN,))


def _record(value: str = _CAUSE, **more: Any) -> dict[str, Any]:
    return {"key": "fix_record", "value": value, "tags": ["fix-record", "code"], **more}


def test_an_edit_followed_by_a_passing_test_run_is_the_activity_of_a_fix() -> None:
    steps = [
        _run("F.\n1 failed, 1 passed in 0.04s"),
        _edit(),
        _run("Ran 46 tests in 0.066s\n\nOK", "python tests/runtests.py http.test_parse"),
        _run("ls output", "ls tests"),
        _run(_PASS),
    ]
    assert fix_record.session_activity(steps) == fix_record.Activity(
        edited=(_FILE,), commands=("python tests/runtests.py http.test_parse", _RUN)
    )


def test_a_command_line_input_and_a_summary_on_stderr_are_read() -> None:
    shown = json.dumps({"stdout": "", "stderr": "Ran 3 tests in 0.01s\n\nOK"})
    command = "python -m unittest tests.test_parse"
    run = {
        "kind": "command_run",
        "narrative": f"[command_run] tool=shell\ninput: {command}\noutput: {shown}",
    }
    assert fix_record.session_activity([_edit(), run]) == fix_record.Activity(
        edited=(_FILE,), commands=(command,)
    )
    # A brace group that opens a command line is a command, not JSON that names none.
    group = "{ ./run_tests.sh; } 2>&1 | tail -5"
    grouped = {**run, "narrative": run["narrative"].replace(command, group)}
    assert fix_record.session_activity([_edit(), grouped]) == fix_record.Activity(
        edited=(_FILE,), commands=(group,)
    )


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [_run(_PASS)],  # tests ran, nothing was edited
        [_edit()],  # an edit nobody tested
        [_edit(), _run(_PASS), _edit()],  # the last edit was not tested
        [_edit(), _run(_PASS), _run("F.\n1 failed, 1 passed in 0.04s")],  # the last run failed
        [_edit(), _run("FAILED (failures=2)", "python tests/runtests.py http")],
        [_edit(), _run("exit code 1", failed=True)],  # the tool call itself failed
        [_edit(), _run("No module named pytest", "python -m pytest tests -q")],
        # 900 passing tests, and the summary line is past the cut
        [_edit(), _run("collected 900 items\n" + "." * 900 + "\n900 passed in 4.1s")],
        # A line for one test, package or file is no summary of the run, whatever hides
        # the exit status and the failure.
        [
            _edit(),
            _run(
                "TAP version 13\nok 1 - adds\nnot ok 2 - subtracts", "node --test 2>&1 | head -40"
            ),
        ],
        [_edit(), _run("ok 1 - adds\nok 2 - subtracts", "node --test 2>&1 | head -2")],
        [_edit(), _run("ok  \tpkg/a\t0.2s\n--- FAIL: TestB (0.00s)", "go test ./... || true")],
        [_edit(), _run("ok  \tpkg/a\t0.2s\n" * 60 + "FAIL\tpkg/b", "go test ./... || true")],
        [
            _edit(),
            _run(
                "PASS src/a.test.js\n" + "  ✓ adds\n" * 90 + "FAIL src/b.test.js",
                "npx jest; echo done",
            ),
        ],
        # One test binary passed, and the output is cut before the next one's result.
        [
            _edit(),
            _run(
                "test result: ok. 3 passed; 0 failed\n" + "." * 900 + "\ntest result: FAILED",
                "cargo test || true",
            ),
        ],
        # The first command's summary is ahead of the cut, the second one's result past it.
        [
            _edit(),
            _run(
                "..\n2 passed in 0.03s\nF\n=== FAILURES ===\n"
                + "E   assert 1 == 2\n" * 60
                + "1 failed in 0.10s",
                "pytest tests/a.py -q && pytest tests/b.py -q",
            ),
        ],
        [
            _edit(),
            _run(
                "Ran 3 tests in 0.01s\n\nOK\n" + "." * 900 + "\nFAILED (failures=1)",
                "python -m unittest tests.a; python -m unittest tests.b",
            ),
        ],
        # a step kept without its content names no file
        [{"kind": "file_edit", "narrative": "[file_edit] tool=x", "file_paths": []}, _run(_PASS)],
        # The last run failed, and its runner is the first word of a quoted script or of
        # an argv array's.
        [_edit(), _run(_PASS), _run(_FAIL, 'bash -lc "pytest -q"')],
        [_edit(), _run(_PASS), _run(_FAIL, "sh -c 'pytest tests'")],
        [_edit(), _run(_PASS), _shell(["bash", "-lc", "pytest -q"], _FAIL)],
        [_edit(), _run(_PASS), _shell(["pytest", "-q"], _FAIL, key="cmd")],
        # The only passing command writes its test file and names no runner outside it.
        [_edit(), _run(_PASS, "python - <<'PY'\nimport pytest\npytest.main(['-q'])\nPY")],
        # A command that only shows text ran nothing after the edit: the log of a run made
        # before it, a file that holds a summary line, the output of a background command.
        [_run("", "pytest -q > /tmp/t.log 2>&1"), _edit(), _run(_PASS, "tail -3 /tmp/t.log")],
        [
            _edit(),
            _run(_PASS, "cd /work/repo && sleep 5; cat /tmp/t.log | grep -E '(passed|failed)'"),
        ],
        [_edit(), _run("+    2 passed in 0.03s", "git diff tests/unit/test_parse.py")],
        [_run("", "pytest -q"), _edit(), _POLL],
        # Nor did a loop or a condition that waits for a background run to end and then
        # shows its output.
        *(
            [_run("", "pytest -q"), _edit(), _run(_PASS, waits)]
            for waits in (
                'until grep -q "passed\\|failed" /tmp/t.out; do sleep 5; done; tail -8 /tmp/t.out',
                "while ! grep -q passed /tmp/t.out; do sleep 5; done; tail -8 /tmp/t.out",
                "while kill -0 $PID 2>/dev/null; do sleep 5; done; tail -5 /tmp/t.out",
                "while [ ! -f /tmp/done ]; do sleep 2; done; tail -5 /tmp/t.out",
                "while true; do grep -q passed /tmp/t.out && break; sleep 5; done; tail /tmp/t.out",
                "for i in $(seq 1 30); do test -f /tmp/done && break; sleep 9; done; cat /tmp/t.out",
                "if pgrep -f runner >/dev/null; then wait; else ps; fi; : ; tail /tmp/t.out",
                "timeout 110 bash -c 'until grep -q passed /tmp/t.out; do sleep 3; done'; tail -4 /tmp/t.out",
                'timeout 110 bash -c "until grep -q \\"passed\\|failed\\" /tmp/t.out; do sleep 3; done"; cat /tmp/t.out',
                "if pgrep -f a >/dev/null; then wait; elif pgrep -f b; then wait; fi; tail /tmp/t.out",
                # with a redirection after the word that ends the loop or the condition
                "until grep -q passed /tmp/t.out; do sleep 5; done 2>/dev/null; tail /tmp/t.out",
                "if pgrep -f runner >/dev/null; then wait; fi 2>/dev/null; tail /tmp/t.out",
                # the shell named by its path
                "timeout 110 /bin/bash -c 'until grep -q passed /tmp/t.out; do sleep 3; done'; tail -4 /tmp/t.out",
                "/bin/sh -c 'until grep -q passed /tmp/t.out; do sleep 3; done'; tail -4 /tmp/t.out",
                "$HOME/bin/sh -c 'until grep -q passed /tmp/t.out; do sleep 3; done'; tail -4 /tmp/t.out",
                "${HOME}/bin/sh -c 'until grep -q passed /tmp/t.out; do sleep 3; done'; tail -4 /tmp/t.out",
                # written over several lines
                "until grep -q passed /tmp/t.out; do\n  sleep 5\ndone\ntail -8 /tmp/t.out",
                "if pgrep -f runner >/dev/null; then\n  wait\nelse\n  ps\nfi\ntail /tmp/t.out",
                # in a group whose braces stand on lines of their own
                "{\n  until grep -q passed /tmp/t.out; do sleep 5; done\n  tail -8 /tmp/t.out\n} 2>&1",
                # a line a backslash continues, and a comment line
                "while kill -0 $PID 2>/dev/null; do sleep 5; done && \\\n  tail -5 /tmp/t.out",
                "# wait for the run\nuntil grep -q passed /tmp/t.out; do sleep 5; done\ntail /tmp/t.out",
                "# wait for pytest\nuntil grep -q passed /tmp/t.out; do sleep 5; done\ntail /tmp/t.out",
                # a comment line inside the loop, after blanks
                "until grep -q passed /tmp/t.out; do\n  # still running\n  sleep 5\ndone\ntail /tmp/t.out",
                # a handed script that starts on the line after the call
                "timeout 120 bash -c '\nuntil grep -q passed /tmp/t.out; do sleep 3; done\n'; tail -4 /tmp/t.out",
                'timeout 120 bash -c "\nuntil grep -q passed /tmp/t.out; do sleep 3; done\n"; cat /tmp/t.out',
            )
        ),
        # A background run started after the change is a run with no verdict, and the loop
        # that waits for it is none: the pass the loop shows bears no record out, with a
        # pass of a run before the background one or without.
        *(
            [
                _edit(),
                *before,
                _run("", "pytest -q > /tmp/t.out 2>&1 &"),
                _run(
                    _PASS, "until grep -q passed /tmp/t.out; do sleep 5; done; tail -8 /tmp/t.out"
                ),
            ]
            for before in ([], [_run(_PASS)])
        ),
        # A part that does more than show text, after the stash is brought back, may be a
        # run on the change that names no runner: the command has no verdict, and its
        # failing summary takes the earlier pass away.
        *(
            [_edit(), _run(_PASS), _run(_FAIL, command)]
            for command in (
                "git stash -q; pytest -q tests; git stash pop -q; bin/test core",
                'bash -lc "git stash -q; pytest -q tests; git stash pop -q; bin/test core"',
            )
        ),
        # Nor did a command that shows a file it wrote from a here-document: that text is
        # no part of the command.
        [
            _run("", "pytest -q"),
            _edit(),
            _run(_PASS, "cat > notes.md <<'EOF'\n2 passed in 0.03s\nEOF\ncat notes.md"),
        ],
        # A run made with the change stashed is not listed: named, known by its summary
        # (no verdict: it may have run after either stash command), in a script a shell
        # is handed, with options of `git` before the word, and stashed on a line before.
        *(
            [_edit(), _run(_PASS, stashed)]
            for stashed in (
                "git stash -q; pytest -q tests | tail -2; git stash pop",
                "git stash -u && bin/test sympy/core; git stash pop",
                'bash -lc "git stash push -q; pytest -q tests | tail -2; git stash pop"',
                "git -C /work/repo stash; pytest -q tests; git -C /work/repo stash pop",
                "git -c core.hooksPath=/dev/null stash; pytest -q tests; git stash pop",
                # an option whose value ends in the word `git` does not hide the stash
                "git --git-dir .git stash -q; pytest -q tests; git stash pop",
                # the stash that was dropped or listed brought nothing back
                "git stash; git stash list; pytest -q tests; git stash pop",
                "git stash; git stash drop; pytest -q tests",
                # the run and its stash stand in quoted text
                'echo "$(git stash -q; pytest -q tests 2>&1 | tail -3; git stash pop -q)"',
                # a word on the next line is no word of the stash command
                "git stash\nclear\npytest -q tests\ngit stash pop",
                # a stash of a part of the change
                "git stash --keep-index -q; pytest -q tests; git stash pop",
                "git stash push -q -- src/a.py; pytest -q tests; git stash pop",
                # a comment line names no stash command
                "git stash -q\n# git stash pop comes after the run\npytest -q tests | tail -2\ngit stash pop -q",
            )
        ),
        # A command that names no runner and puts the change away has no verdict, and
        # takes the pass before it away: its run may stand on either side of the stash.
        *(
            [_edit(), _run(_PASS), _run(said, unnamed)]
            for said, unnamed in (
                (_PASS, "git stash -u && bin/test sympy/core; git stash pop"),
                (_PASS, "git stash; bin/test core"),
                (_FAIL, "bin/test core; git stash"),
                (_PASS, "bin/test core; git stash"),
                # the stash command stands only in quoted text
                (_PASS, 'echo "git stash"; bin/test core'),
                # a `#` in quoted text opens no comment, so the stash after it is read
                (_PASS, 'echo "run #1"; git stash; bin/test core; git stash pop'),
                # the runner stands only in a here-document, between the stash and its pop
                (
                    _PASS,
                    "git stash -q; python - <<'PY'\nimport pytest\npytest.main()\nPY\ngit stash pop",
                ),
            )
        ),
        # A script in a here-document is not read for a stash: one that names the runner
        # and fails takes the pass before it away.
        [
            _edit(),
            _run(_PASS),
            _run(
                _FAIL,
                "python - <<'PY'\nimport os, pytest\nos.system('git stash')\npytest.main()\nPY",
            ),
        ],
        # A command with a run on each side of the stash has no verdict, and takes the
        # pass before it away.
        *(
            [_edit(), _run(_PASS), _run(_PASS, sides)]
            for sides in (
                "git stash -q; pytest -q a.py | tail -1; git stash pop -q; pytest -q a.py",
                "pytest -q a.py | tail -1; git stash -q; pytest -q a.py",
                # one run in a script a shell is handed, the other after it
                'bash -lc "git stash -q; pytest -q a.py; git stash pop -q"; pytest -q a.py',
                # a quote in a comment pairs with no later one, so the run after it is read
                "git stash -q; pytest -q a.py; git stash pop -q  # that's all\npytest -q -k 'a'",
            )
        ),
        # The command goes on after a run that failed and runs the tests again: the end
        # of its output is the verdict of the last run alone.
        *(
            [_edit(), _ended(_SECOND_PASSED, command)]
            for command in (
                "pytest tests/a.py -q; pytest tests/b.py -q",
                "pytest tests/a.py -q\npytest tests/b.py -q",
                "pytest tests/a.py 2>&1 | tail -20; pytest tests/b.py 2>&1 | tail -20",
                "pytest tests/a.py -q || true; pytest tests/b.py -q",
                "pytest tests/a.py -q ||\npytest tests/b.py -q",
                # the pipe hands the first run's status to `tail`, so `&&` stops nothing
                "pytest tests/a.py 2>&1 | tail -20 && pytest tests/b.py -q",
                "for t in tests/a.py tests/b.py; do pytest $t -q; done",
                "{ for t in tests/a.py tests/b.py; do pytest $t -q; done; } 2>&1 | tail -5",
                "(for t in tests/a.py tests/b.py; do pytest $t -q; done) | tail -5",
                # a loop under a condition word, and one in a script handed to a shell
                # under a time limit
                "if [ -d tests ]; then for t in a.py b.py; do pytest $t -q; done; fi",
                "timeout 900 bash -c 'for t in a.py b.py; do pytest $t -q; done'",
                # two runs in a script handed to a shell, one named from the home folder
                'bash -lc "pytest tests/a.py -q; pytest tests/b.py -q"',
                "~/bin/sh -c 'pytest tests/a.py -q; pytest tests/b.py -q'",
                # and in a script that a handed script hands to a shell in turn, two and
                # three deep
                'bash -lc "docker exec app sh -c \\"pytest tests/a.py -q; pytest tests/b.py -q\\""',
                "bash -lc 'docker exec app sh -c \"pytest tests/a.py -q; pytest tests/b.py -q\"'",
                r'''bash -lc "ssh box sh -c \"docker exec app sh -c \\\"pytest a.py -q; pytest b.py -q\\\"\""''',
                # no runner is named: either part may be the run
                "bin/test sympy/core; bin/test sympy/solvers",
                "{ bin/test sympy/core; bin/test sympy/solvers; } 2>&1 | tail -5",
                # nor in these loops, under a condition word and under a time limit
                "if [ -d sympy ]; then for t in core solvers; do bin/test $t; done; fi",
                "timeout 900 sh -c 'while true; do bin/test core && break; done'",
                # a runner named in quoted text alone is counted the same way
                'python -c "import pytest; run(1)"; python -c "import pytest; run(2)"',
            )
        ),
        # The braces of a group are no command: this one only shows text.
        [_edit(), _run(_PASS, "{ cat /tmp/t.log; } 2>&1 | tail -5")],
    ],
)
def test_no_activity_without_an_edit_and_a_pass_seen_after_it(steps: list[dict[str, Any]]) -> None:
    assert fix_record.session_activity(steps) is None


@pytest.mark.parametrize(
    ("stdout", "command"),
    [
        ("===== 2 passed, 1 warning in 0.03s =====", "pytest tests -q"),
        (
            "Ran 124 tests in 0.718s\n\nOK (skipped=1)\nDestroying test database",
            "python runtests.py",
        ),
        ("# tests 2\n# pass 2\n# fail 0", "node --test"),
        ("Tests:       1 skipped, 2 passed, 3 total\nTime:        1.2 s", "npx jest"),
        ("3 examples, 0 failures", "bundle exec rspec"),
        ("running 3 tests\ntest result: ok. 3 passed; 0 failed; 0 ignored", "cargo test"),
        ("  3 passing (12ms)", "npx mocha"),
    ],
)
def test_the_closing_summary_of_a_clean_run_is_a_pass(stdout: str, command: str) -> None:
    assert fix_record.session_activity([_edit(), _run(stdout, command)]) == fix_record.Activity(
        edited=(_FILE,), commands=(command,)
    )


@pytest.mark.parametrize(
    ("step", "listed"),
    [
        # An argv array is the command it runs, without the shell that wraps it.
        (
            _shell(["bash", "-lc", "cd /work/repo && pytest -q"], _PASS),
            "cd /work/repo && pytest -q",
        ),
        (_shell(["/bin/zsh", "-c", "pytest -q"], _PASS), "pytest -q"),
        (_shell(["pytest", "tests/test_parse.py", "-q"], _PASS, key="cmd"), _RUN.split(" 2>")[0]),
        # A quoted script is listed as the session ran it.
        (_run(_PASS, 'bash -lc "pytest -q"'), 'bash -lc "pytest -q"'),
        # Of several lines, the ones that run tests: never the file a command writes.
        (
            _run(
                _PASS,
                "cat > tests/test_t.py <<'EOF'\nimport pytest\n\ndef test_x():\n"
                "    assert parse('') == ()\nEOF\npytest tests/test_t.py -q",
            ),
            "pytest tests/test_t.py -q",
        ),
        (_run(_PASS, "cd /work/repo\npytest tests \\\n  -q"), "pytest tests -q"),
    ],
)
def test_a_test_command_is_listed_as_the_command_that_ran_the_tests(
    step: dict[str, Any], listed: str
) -> None:
    assert fix_record.session_activity([_edit(), step]) == fix_record.Activity(
        edited=(_FILE,), commands=(listed,)
    )


def test_an_argv_array_cut_inside_its_script_is_still_read() -> None:
    asked = json.dumps({"command": ["bash", "-lc", "pytest -q " + "tests/a.py " * 90]})
    narrative = f"[command_run] tool=shell\ninput: {asked[:786]}\n…[truncated]\noutput: {_FAIL}"
    failing = {"kind": "command_run", "narrative": narrative}
    assert fix_record.session_activity([_edit(), _run(_PASS), failing]) is None


def test_an_output_the_server_cut_is_read_for_its_summary_after_the_cut() -> None:
    """The server keeps the start and the end of an output it cuts: the summary that
    closes the last command is in the end."""
    command = "pytest tests/a.py -q && pytest tests/b.py -q"

    def stored(output: str) -> dict[str, Any]:
        narrative = observe._build_narrative(
            tool_name="shell",
            kind="command_run",
            tool_input=command,
            tool_output=output,
            error=None,
        )
        assert "chars elided]" in narrative and "2 passed in 0.03s" in narrative
        return {"kind": "command_run", "narrative": narrative}

    first = "..\n2 passed in 0.03s\n" + "." * 900
    steps = [_edit(), stored(first + "\n900 passed in 4.1s")]
    assert fix_record.session_activity(steps) == fix_record.Activity((_FILE,), (command,))
    # Nothing after the cut closes the run, or what does is a failure.
    assert fix_record.session_activity([_edit(), stored(first + "\n" + "." * 300)]) is None
    failing = [_edit(), stored(first + "\n1 failed, 899 passed in 4.1s")]
    assert fix_record.session_activity(failing) is None


def test_the_edited_file_is_the_one_the_tool_was_given() -> None:
    # `observe.record` also lists the paths an edit's text quotes.
    quoting = {**_edit(), "file_paths": [_FILE, "http/request.py"]}
    activity = fix_record.session_activity([quoting, _run(_PASS)])
    assert activity is not None and activity.edited == (_FILE,)
    # A tool that names its file under another key: the first path, the caller's own.
    patch = {
        "kind": "file_edit",
        "narrative": '[file_edit] tool=apply_patch\ninput: {"input":"*** Begin Patch"}',
        "file_paths": ["http/parse.py", "http/request.py"],
    }
    activity = fix_record.session_activity([patch, _run(_PASS)])
    assert activity is not None and activity.edited == ("http/parse.py",)
    # A record that names only a quoted file is not this session's.
    quoted = "`a` in http/request.py dropped a row. Fixed in `a` in http/request.py."
    _, dropped = fix_record.settle([_record(quoted)], activity)
    assert [f["_fix_record"] for f in dropped] == ["names no edited file"]


# A project's own runner with its closing summary, and the files a session writes once
# its work is done. The checkout is /work/repo and the session's folder /work.
_RUNNER = "python3 tests/runtests.py forms_tests.tests.test_media --verbosity=2 2>&1 | tail -30"
_RAN_OK = (
    "test_multi_widget (forms_tests.tests.test_media.FormsMediaTestCase) ... ok\n\n"
    + "-" * 70
    + "\nRan 17 tests in 0.005s\n\nOK"
)
_RAN_FAILED = "-" * 70 + "\nRan 45 tests in 0.640s\n\nFAILED (failures=3)"
_PATCH_FILE = "/work/output/patch.json"
_SCRATCH = "/work/repo/test_pk_clearing.py"
_REPO_TEST = "/work/repo/tests/forms_tests/tests/test_media.py"
_ADDED = "/work/repo/http/headers.py"
_PACKAGER = "/work/create_patch_json.py"
_NOTE = "/work/SOLUTION_SUMMARY.md"


@pytest.mark.parametrize(
    ("written", "created"),
    [
        # a script that packages the patch, beside the checkout, and its run
        (
            [
                _write(_PACKAGER),
                _run("Patch saved to output/patch.json", f"python3 {_PACKAGER}"),
            ],
            (_PACKAGER,),
        ),
        # a script of checks inside the checkout, which names no runner, then the file
        # that holds the patch
        (
            [
                _write(_SCRATCH),
                _run("Exit code 1\nPASS: PK cleared to None", f"python3 {_SCRATCH}", failed=True),
                _write(_PATCH_FILE),
            ],
            (_SCRATCH, _PATCH_FILE),
        ),
        # the file that holds the patch, written a second time
        ([_write(_PATCH_FILE), _write(_PATCH_FILE, created=False)], (_PATCH_FILE,)),
        ([_write(_NOTE)], (_NOTE,)),
        # a wait loop or a stashed run after the file is no test run that loaded it
        (
            [
                _write(_NOTE),
                _run(_PASS, "until grep -q passed /tmp/t.out; do sleep 5; done; tail /tmp/t.out"),
            ],
            (_NOTE,),
        ),
        (
            [_write(_NOTE), _run(_PASS, "git stash -q; pytest -q tests | tail -2; git stash pop")],
            (_NOTE,),
        ),
    ],
)
def test_files_created_after_the_last_test_run_do_not_end_the_tested_change(
    written: list[dict[str, Any]], created: tuple[str, ...]
) -> None:
    steps = [_edit(), _run(_RAN_OK, _RUNNER), *written]
    assert fix_record.session_activity(steps) == fix_record.Activity(
        edited=(_FILE,), commands=(_RUNNER,), created=created
    )


@pytest.mark.parametrize(
    "steps",
    [
        # the last run failed
        [_edit(), _run(_RAN_FAILED, _RUNNER), _write(_PATCH_FILE)],
        # nothing ran after the change: the script of checks prints no runner's summary
        [
            _edit(),
            _write("/work/repo/test_issue.py"),
            _run("All tests passed!", "python3 test_issue.py"),
            _write(_PATCH_FILE),
        ],
        [_run(_RAN_OK, _RUNNER), _edit(), _write(_PATCH_FILE)],
        # a file that was there is written after the last passing run: an output file
        # the shell made, a test of the repository
        [_edit(), _run(_RAN_OK, _RUNNER), _write(_PATCH_FILE, created=False)],
        [_edit(), _run(_RAN_OK, _RUNNER), _edit(_REPO_TEST), _write(_PATCH_FILE)],
        # a file created before the last run and edited after it
        [_edit(), _write(_ADDED), _run(_RAN_OK, _RUNNER), _edit(_ADDED)],
        # the edited file itself, removed and made again after the run
        [_edit(), _run(_RAN_OK, _RUNNER), _write(_FILE)],
        # an edit tool whose result does not say that it created the file
        [
            _edit(),
            _run(_RAN_OK, _RUNNER),
            {
                "kind": "file_edit",
                "narrative": "[file_edit] tool=apply_patch\ninput: "
                + json.dumps({"input": "*** Begin Patch\n*** Add File: notes.md"}),
                "file_paths": ["notes.md"],
            },
        ],
        # no file was changed before the last run
        [_run(_RAN_OK, _RUNNER), _write(_PATCH_FILE)],
        [_write(_PATCH_FILE)],
        # the cut output of a command that may have run the tests again
        [
            _edit(),
            _ended(_SECOND_PASSED, "pytest tests/a.py -q; pytest tests/b.py -q"),
            _write(_PATCH_FILE),
        ],
    ],
)
def test_a_file_created_after_the_last_test_run_takes_no_refusal_away(
    steps: list[dict[str, Any]],
) -> None:
    assert fix_record.session_activity(steps) is None


def test_a_file_created_before_the_last_test_run_is_a_change_like_any_other() -> None:
    passed = fix_record.Activity(edited=(_ADDED,), commands=(_RUNNER,))
    assert fix_record.session_activity([_write(_ADDED), _run(_RAN_OK, _RUNNER)]) == passed
    steps = [_edit(), _run(_FAIL), _write(_ADDED), _run(_RAN_OK, _RUNNER), _write(_PATCH_FILE)]
    activity = fix_record.session_activity(steps)
    assert activity == fix_record.Activity(
        edited=(_FILE, _ADDED), commands=(_RUNNER,), created=(_PATCH_FILE,)
    )
    # A record that names only the file written after the run is not borne out.
    late = "`dump` in output/patch.json held no patch. Fixed in `dump` in output/patch.json."
    _, dropped = fix_record.settle([_record(late)], activity)
    assert [f["_fix_record"] for f in dropped] == ["names no edited file"]


def test_a_record_names_no_file_created_after_the_last_test_run() -> None:
    # A module the session added once its tests had passed: no run loaded it.
    helper = "/work/repo/http/fold.py"
    activity = fix_record.session_activity([_edit(), _run(_RAN_OK, _RUNNER), _write(helper)])
    assert activity == fix_record.Activity(edited=(_FILE,), commands=(_RUNNER,), created=(helper,))
    both = f"{_WRONG} Fixed in `parse_header` in http/parse.py and `fold` in http/fold.py."
    kept, dropped = fix_record.settle([_record(both)], activity)
    assert [f["_fix_record"] for f in dropped] == ["names a file created after the last test run"]
    assert kept == [{"key": "fix_record", "value": _WRONG, "tags": ["code", "session-change"]}]
    # The record of the files the run passed on is written.
    kept, dropped = fix_record.settle([_record()], activity)
    assert dropped == [] and kept[0]["files"] == ["http/request.py", "http/parse.py"]
    assert kept[0]["value"] == f"{_CAUSE} Tests passed after the change: `{_RUNNER}`."


def test_the_record_gets_its_key_its_files_and_the_commands_that_passed() -> None:
    cause_fact = {"key": "k", "value": "`a` in src/a.py calls `b` in src/b.py.", "tags": ["code"]}
    kept, dropped = fix_record.settle(
        [cause_fact, _record(files=["http/request.py", "notes.md"])], _ACTIVITY
    )
    assert dropped == [] and kept[0] == cause_fact
    record = kept[1]
    assert record["key"] == _KEY
    assert record["value"] == f"{_CAUSE} Tests passed after the change: `{_RUN}`."
    # The files its own text names, not those of the turns it cites.
    assert record["files"] == ["http/request.py", "http/parse.py"]
    # Neither the write-side rules nor the read-side filter take it for session narration.
    tags = [*record["tags"], "source:claude-code"]
    assert durable_facts.non_durable_class({**record, "tags": tags}) is None
    assert fact_quality.junk_class(record["key"], record["value"], tags=tags) is None


_TEMPLATE = fix_record.Activity(edited=("/work/repo/views/home.tmplx",), commands=(_RUN,))


@pytest.mark.parametrize(
    ("value", "activity", "why", "cause"),
    [
        (_CAUSE, None, "no edit with a passing test run", _WRONG),
        (_CAUSE + "\n```\nreturn ()\n```", _ACTIVITY, "patch text", _WRONG),
        (_CAUSE + "\n-    return None\n+    return ()", _ACTIVITY, "patch text", _WRONG),
        # a list of the definitions, one to a line
        (
            f"{_WRONG}\nFixed in:\n- `parse_header` in http/parse.py",
            _ACTIVITY,
            "patch text",
            _WRONG,
        ),
        (
            "`a` in src/a.py dropped a row. Fixed in `a` in src/a.py.",
            _ACTIVITY,
            "names no edited file",
            "`a` in src/a.py dropped a row.",
        ),
        # a file of a kind the file detection does not know
        (
            "`render` in views/home.tmplx kept a stale title; fixed in `render` in views/home.tmplx.",
            _TEMPLATE,
            "names no edited file",
            "`render` in views/home.tmplx kept a stale title",
        ),
        # the definition is not written as code
        (
            "The header parser crashed. Fixed in parse_header in http/parse.py.",
            _ACTIVITY,
            "names no definition",
            "The header parser crashed.",
        ),
    ],
)
def test_a_record_the_session_does_not_bear_out_is_left_out_and_its_cause_kept(
    value: str, activity: fix_record.Activity | None, why: str, cause: str
) -> None:
    kept, dropped = fix_record.settle([_record(value, key="request_init_none_header")], activity)
    assert [f["_fix_record"] for f in dropped] == [why]
    # The cause is a fact under the extractor's key, for the verifier to judge, tagged
    # as true of the code before the session's change.
    marked = ["code", "session-change"]
    assert kept == [{"key": "request_init_none_header", "value": cause, "tags": marked}]


def test_a_record_that_states_no_cause_leaves_nothing() -> None:
    kept, dropped = fix_record.settle([_record("Fixed in `parse_header` in http/parse.py.")], None)
    assert kept == [] and len(dropped) == 1


@pytest.mark.parametrize(
    "value",
    [
        # the patch text is in the cause
        "`f` in http/parse.py returned None:\n```\nreturn None\n```\nFixed in `f` in http/parse.py.",
        "`f` in http/parse.py returned None:\n-    return None\nFixed in `f` in http/parse.py.",
        # no "Fixed in": the whole value is the cause
        "`f` in http/parse.py returned None:\n```\nreturn None\n```",
    ],
)
def test_a_cause_that_holds_patch_text_is_not_kept(value: str) -> None:
    kept, dropped = fix_record.settle([_record(value, key="k")], _ACTIVITY)
    assert kept == [] and [f["_fix_record"] for f in dropped] == ["patch text"]


def test_an_edit_the_tool_named_with_backslashes_is_the_file_the_record_names() -> None:
    windows = fix_record.Activity(edited=("C:\\repo\\http\\parse.py",), commands=(_RUN,))
    kept, dropped = fix_record.settle([_record()], windows)
    assert [f["key"] for f in kept] == [_KEY] and dropped == []


def test_the_key_is_the_definitions_one_session_fixed_whatever_the_wording() -> None:
    assert _KEY.startswith("fix_record_parse_header_test_empty_header_") and len(_KEY) <= 64
    # The session's record of the same definitions, worded and ordered differently.
    again = "A None header value crashed. Fixed in `test_empty_header` and `parse_header` in http/parse.py"
    assert fix_record.record_key(again) == _KEY
    assert fix_record.record_key("Fixed in `parse_header` in http/parse.py.") != _KEY
    # A cause that holds the phrase does not move the clause: its names are not the key's.
    regression = "A regression of the bug fixed in `load_rows` in db/rows.py. " + again
    assert fix_record.record_key(regression) == _KEY
    # One name in two files, and in two repositories, is two records.
    one = "Fixed in `Reader.__init__` in a/x.py."
    assert fix_record.record_key(one) != fix_record.record_key(one.replace("a/x.py", "b/y.py"))
    in_r1 = fix_record.record_key(one, ["repo:r1"])
    assert in_r1 != fix_record.record_key(one, ["repo:r2"]) and in_r1 != fix_record.record_key(one)
    assert in_r1[:-9] == fix_record.record_key(one)[:-9] and len(in_r1) <= 64
    # Two sessions that fixed the same definitions recorded two fixes.
    by_s1 = fix_record.record_key(one, ["repo:r1"], "s-1")
    assert by_s1 not in (in_r1, fix_record.record_key(one, ["repo:r1"], "s-2"))
    assert by_s1[:-9] == in_r1[:-9] and by_s1 == fix_record.record_key(one, ["repo:r1"], "s-1")
    # Two long lists that differ past what the key has room for.
    long = "Fixed in `RequestHeaderParser.parse_continuation_line` and `RequestHeaderParser.%s`."
    a, b = fix_record.record_key(long % "parse_folded"), fix_record.record_key(long % "parse_whole")
    assert a != b and len(a) <= 64 and a[:-9] == b[:-9]


def test_the_names_the_link_pass_holds_back_are_the_definitions_after_fixed_in() -> None:
    # `Request.__init__` is the cause's: trunk has it as the record describes it.
    held = fix_record.waiting_names(["Fix-Record", "code"], _CAUSE)
    assert held == {"parse_header", "test_empty_header"}
    assert fix_record.waiting_names(["code"], _CAUSE) == frozenset()
    # The files after "Fixed in" are stated as they are after the change; the cause's
    # file is stated as the session found it.
    assert fix_record.waiting_files(["Fix-Record", "code"], _CAUSE) == {"http/parse.py"}
    assert fix_record.waiting_files(["code"], _CAUSE) == frozenset()


def test_a_record_is_read_up_to_its_test_commands() -> None:
    closed = fix_record._closed(_CAUSE, fix_record.Activity((_FILE,), (_RUN,)))
    assert closed.endswith(f" Tests passed after the change: `{_RUN}`.")
    assert fix_record.through_clause(closed) == _CAUSE
    assert fix_record.through_clause(_CAUSE) == _CAUSE
    assert fix_record.through_clause(_WRONG) == ""
    # a cause may hold the phrase, and the words of the ending before its clause
    again = f"A regression of the bug fixed in `b`. Tests passed after the change: none. {_CAUSE}"
    assert fix_record.through_clause(again + " Tests passed after the change: `x`.") == again
    assert not fix_record.opens_fixed(_CAUSE) and not fix_record.opens_fixed(_WRONG)
    assert fix_record.opens_fixed("  fixed in `parse_header` in http/parse.py.")


def test_a_name_spelled_two_ways_is_held_back_under_one_of_them() -> None:
    tags = ["fix-record"]
    assert not fix_record.respelled(tags, _CAUSE)  # `parse_header`, in cause and clause
    fixed = " Fixed in `Parser.parse_header` in http/parse.py."
    for cause in (
        "`parse_header` in http/parse.py returns None.",
        "The call of parse_header in http/request.py crashes.",
        "`http.Parser.parse_header` returns None.",
        "`Parser::parse_header` returns None.",
    ):
        assert fix_record.respelled(tags, cause + fixed), cause
        assert not fix_record.respelled(["code"], cause + fixed)
    # a word of the clause's own prose is another spelling too
    assert fix_record.respelled(tags, "It crashed." + fixed[:-1] + ", so parse_header is safe.")
    # another definition that ends in the same letters is not the name
    assert not fix_record.respelled(tags, "`reparse_header` returns None." + fixed)
    assert not fix_record.respelled(tags, "`Parser.parse` returns None." + fixed)


def test_one_record_per_session_and_it_is_the_last() -> None:
    first = _record(
        "`parse_header` in http/parse.py returned None. Fixed in `parse_header` in http/parse.py."
    )
    kept, dropped = fix_record.settle([first, _record()], _ACTIVITY, ["repo:r1"], "s-1")
    # The earlier one stays as its cause, in its place.
    assert [(f["key"], f["tags"]) for f in kept] == [
        ("fix_record", ["code", "session-change"]),
        (fix_record.record_key(_CAUSE, ["repo:r1"], "s-1"), ["fix-record", "code"]),
    ]
    assert kept[0]["value"] == "`parse_header` in http/parse.py returned None."
    assert [f["_fix_record"] for f in dropped] == ["a later record is kept"]


def test_the_rules_are_in_the_prompt_only_of_a_session_that_made_a_tested_change() -> None:
    plain = _extraction_base_prompt(False, coding_session=True)
    asked = _extraction_base_prompt(False, coding_session=True, fix_record=True)
    assert plain == _CODING_SESSION_SYSTEM_PROMPT and "FIX RECORD" not in plain
    assert asked.replace(_FIX_RECORD_RULES, "") == plain
    assert asked.index(_FIX_RECORD_RULES) < asked.index("EXISTING MEMORIES")
    assert '"fix-record"' in _FIX_RECORD_RULES and "the server appends" in _FIX_RECORD_RULES
    # The extractor keys it as any fact: a record left out is written under that key.
    assert '"key" as for any other fact' in _FIX_RECORD_RULES
    # The schema stays the last section, which is what a sweep's prompt takes.
    assert slim_sweep_system_prompt(asked, "") == slim_sweep_system_prompt(plain, "")
    # A conversation is never asked for one.
    assert "FIX RECORD" not in _extraction_base_prompt(False, fix_record=True)


def _capture(session_id: str = "s") -> pipeline_state.WorkflowState:
    return pipeline_state.WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        session_id=session_id,
        messages=[
            {"role": "user", "content": "An empty header value crashes request construction."},
            {"role": "assistant", "content": _CAUSE + " All tests pass."},
        ],
        extra_tags=["source:claude-code", "repo:r1"],
    )


def _reply(value: str = _CAUSE) -> str:
    record = _record(
        value,
        key="request_init_none_header",
        entities=["parse_header", "request.__init__"],
        relations=[{"s": "request.__init__", "v": "indexes_result_of", "o": "parse_header"}],
        source_message_indices=[1],
    )
    return json.dumps({"facts": [record]})


# The key of the capture's record: its definitions and file, in its repository and session.
_CAPTURE_KEY = fix_record.record_key(_CAUSE, ["repo:r1"], "s")


async def _extracted(
    monkeypatch: pytest.MonkeyPatch,
    steps: list[dict[str, Any]],
    *,
    reply: str = "",
    session_id: str = "s",
) -> tuple[pipeline_state.WorkflowState, ScriptedLLM]:
    llm = ScriptedLLM([reply or _reply()])

    async def _steps(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        return steps

    async def _inherit(org: str, namespace: str) -> None:
        return None

    events: list[dict[str, Any]] = []

    async def _event(**sent: Any) -> None:
        events.append(sent)

    monkeypatch.setattr(fix_records, "session_steps", _steps)
    monkeypatch.setattr("server.memory.store.usage.record_usage_event", _event)
    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", _inherit)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    state = await pipeline._REGISTRY["loom.llm_extract"](_capture(session_id), {})
    # The extract step reads no other session's row and reinforces nothing.
    assert events == []
    return state, llm


@pytest.mark.asyncio
async def test_a_capture_of_a_tested_change_writes_its_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, llm = await _extracted(monkeypatch, [_edit(), _run(_PASS)])
    assert "FIX RECORD" in llm.calls[0].system and len(llm.calls) == 1
    (record,) = state.extracted_facts
    assert record["key"] == _CAPTURE_KEY != _KEY
    assert record["value"] == f"{_CAUSE} Tests passed after the change: `{_RUN}`."
    assert record["files"] == ["http/request.py", "http/parse.py"]
    # The steps that follow keep it, up to the write.
    for step in (
        "loom.drop_session_echoes",
        "loom.drop_activity_narration",
        "loom.drop_non_durable",
        "loom.verify_durable",
        "loom.hash_dedup",
    ):
        state = await pipeline._REGISTRY[step](state, {})
    assert [f["key"] for f in state.extracted_facts] == [record["key"]]


@pytest.mark.parametrize("steps", [[], [_run(_PASS)], [_edit(), _run("1 failed in 0.02s")]])
@pytest.mark.asyncio
async def test_a_capture_without_a_tested_change_is_not_asked_and_writes_no_record(
    monkeypatch: pytest.MonkeyPatch, steps: list[dict[str, Any]]
) -> None:
    # The extractor returns a record all the same: its cause is a fact like any other,
    # marked when the session changed a file it names.
    state, llm = await _extracted(monkeypatch, steps)
    assert llm.calls[0].system == _CODING_SESSION_SYSTEM_PROMPT
    marked = ["session-change"] if any(s["kind"] == "file_edit" for s in steps) else []
    assert [(f["key"], f["value"], f["tags"]) for f in state.extracted_facts] == [
        ("request_init_none_header", _WRONG, ["code", *marked])
    ]


@pytest.mark.asyncio
async def test_a_capture_that_names_no_session_reads_no_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, llm = await _extracted(monkeypatch, [_edit(), _run(_PASS)], session_id="-")
    assert llm.calls[0].system == _CODING_SESSION_SYSTEM_PROMPT
    assert [f["value"] for f in state.extracted_facts] == [_WRONG]


def _row(value: Any, version: int, created: int, called: int | None = None) -> SimpleNamespace:
    """A stored step: the second it arrived in, and the one its client saw the call in."""
    at = datetime(2024, 1, 1, 0, 0, created)
    return SimpleNamespace(
        value=value,
        version=version,
        created_at=at,
        valid_at=None if called is None else at.replace(second=called),
    )


@pytest.mark.parametrize(
    "rows",
    [
        # Newest first, as the list reads them, and one row that is not a step. The
        # edit was rewritten since (`observe.crystallize`), so its version is the latest.
        [_row(_run(_PASS), 3, 9), _row("a string", 2, 5), _row(_edit(), 7, 5)]
        + [_row(_run("1 failed"), 1, 5)],
        # The failing run was called before the edit and arrived after the passing one.
        [_row(_run("1 failed"), 4, 12, 4), _row(_run(_PASS), 3, 10, 9), _row(_edit(), 2, 6, 5)],
    ],
)
@pytest.mark.asyncio
async def test_the_activity_is_read_from_the_sessions_own_observations_in_call_order(
    monkeypatch: pytest.MonkeyPatch, rows: list[SimpleNamespace]
) -> None:
    asked: dict[str, Any] = {}

    async def _rows(identity: Any, **kw: Any) -> list[SimpleNamespace]:
        asked.update(kw, identity=identity)
        return rows

    monkeypatch.setattr(fix_records, "session_steps", _SESSION_STEPS)
    monkeypatch.setattr(fix_records.memory_repo, "list_by_namespace", _rows)
    assert await fix_records.activity_of(_capture("s-1")) == _ACTIVITY
    identity = asked["identity"]
    assert (identity.org, identity.namespace, identity.agent, identity.session_id) == (
        "o",
        "n",
        "a",
        "s-1",
    )
    assert asked["key_prefix"] == "obs:s-1:" and asked["memory_type"] == "episodic"
    assert asked["exclude_high_sensitivity"] is True and asked["limit"] == 400


@pytest.mark.asyncio
async def test_unreadable_observations_write_no_record(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        raise ConnectionError("store")

    monkeypatch.setattr(fix_records, "session_steps", _down)
    assert await fix_records.activity_of(_capture()) is None


@pytest.mark.asyncio
async def test_the_cause_of_a_record_that_is_refused_is_extracted_and_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = f"{_WRONG}\nFixed in:\n- `parse_header` in http/parse.py\n- `test_empty_header`"
    state, _ = await _extracted(monkeypatch, [_edit(), _run(_PASS)], reply=_reply(listed))
    (cause,) = state.extracted_facts
    # The cause names a file the session went on to change, and is marked as such.
    assert (cause["key"], cause["value"], cause["tags"]) == (
        "request_init_none_header",
        _WRONG,
        ["code", "session-change"],
    )
    # No longer a record, so the verifier is shown it.
    llm = ScriptedLLM([json.dumps({"verdicts": [{"i": 0, "keep": True, "why": "a cause"}]})])

    async def _no_neighbours(state: pipeline_state.WorkflowState, facts: list[Any]) -> list[Any]:
        return []

    monkeypatch.setattr(pipeline, "_verify_clients", lambda state: [llm])
    monkeypatch.setattr(pipeline, "_stored_neighbours", _no_neighbours)
    state = await pipeline._REGISTRY["loom.verify_durable"](state, {})
    assert [f["value"] for f in state.extracted_facts] == [_WRONG]
    assert len(llm.calls) == 1 and "crashed request construction" in llm.calls[0].user


@pytest.mark.asyncio
async def test_the_verifier_is_not_shown_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    verdicts = {"verdicts": [{"i": 0, "keep": False, "why": "reports an edit"}]}
    llm = ScriptedLLM([json.dumps(verdicts)])

    async def _no_neighbours(state: pipeline_state.WorkflowState, facts: list[Any]) -> list[Any]:
        return []

    monkeypatch.setattr(pipeline, "_verify_clients", lambda state: [llm])
    monkeypatch.setattr(pipeline, "_stored_neighbours", _no_neighbours)
    # A capture that holds the record alone makes no verifier call.
    state = _capture()
    state.extracted_facts = [_record()]
    state = await pipeline._REGISTRY["loom.verify_durable"](state, {})
    assert state.extracted_facts == [_record()] and llm.calls == []
    # Beside another fact, only that fact is judged, and the record is kept.
    state.extracted_facts = [_record(), {"key": "k", "value": "Tests were run.", "tags": []}]
    state = await pipeline._REGISTRY["loom.verify_durable"](state, {})
    assert state.extracted_facts == [_record()] and len(llm.calls) == 1
    assert "Tests were run." in llm.calls[0].user and "Fixed in" not in llm.calls[0].user
    # A trajectory replay settles no record: a fact it tags as one is judged like any.
    replay = _capture()
    replay.extra_tags = ["repo:r1"]
    replay.extraction_instructions = TRAJECTORY_EXTRACTION_INSTRUCTIONS
    replay.extracted_facts = [_record()]
    llm.replies.append(json.dumps(verdicts))
    replay = await pipeline._REGISTRY["loom.verify_durable"](replay, {})
    assert replay.extracted_facts == [] and "Fixed in" in llm.calls[1].user


@pytest.mark.asyncio
async def test_a_loom_call_that_named_a_changed_definition_does_not_drop_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The session asked Loom for `parse_header` and went on to change it: the record
    # names it between backticks, as every record names its definitions.
    echo = {"key": "k", "value": "`parse_header` is defined in http/parse.py.", "tags": []}
    rule = {"key": "db_mocks", "value": "The user never mocks the database.", "tags": []}
    state = _capture()
    state.session_values = ["parse_header"]
    state.extracted_facts = [_record(), echo, rule]
    state = await pipeline._REGISTRY["loom.drop_session_echoes"](state, {})
    # The record follows the facts kept, as it does after the verifier.
    assert state.extracted_facts == [rule, _record()] and state.skipped_session_echo == 1

    # Nor does a memory the namespace holds under the name of one.
    async def _held(state: pipeline_state.WorkflowState, tokens: set[str]) -> set[str]:
        return {"parse_header"} & tokens

    monkeypatch.setattr(pipeline, "_existing_keys_named", _held)
    state.extracted_facts = [_record(), echo, rule]
    state = await pipeline._REGISTRY["loom.drop_recall_echoes"](state, {})
    assert state.extracted_facts == [rule, _record()] and state.skipped_recall_echo == 1
    # A trajectory replay settles no record: a fact it tags as one is an echo like any.
    replay = _capture()
    replay.extra_tags = ["repo:r1"]
    replay.session_values = ["parse_header"]
    replay.extracted_facts = [_record()]
    replay = await pipeline._REGISTRY["loom.drop_session_echoes"](replay, {})
    assert replay.extracted_facts == []


_NAMED = fix_record.Activity(
    edited=("http/parse.py",),
    commands=(_RUN,),
    named=(("http/parse.py", ("parse_header", "Parser")),),
)
_FIXED = "Fixed in `parse_header` and `Parser` in http/parse.py."
_STATED = f"{_FIXED} Tests passed after the change: `{_RUN}`."


def test_a_record_is_stated_from_the_definitions_the_client_named() -> None:
    record = fix_record.written(_NAMED, ["repo:r1"], "s")
    # Where the change is and which tests passed: no turn is quoted, so none is cited.
    assert record is not None and record["value"] == _STATED
    assert record["tags"] == ["fix-record", "code"] and record["files"] == ["http/parse.py"]
    assert record["entities"] == ["parse_header", "parser", "http/parse.py"]
    assert record["source_message_indices"] == []
    # Keyed like a record the extractor wrote: by its definitions, repository and session.
    assert record["key"] == fix_record.record_key(_FIXED, ["repo:r1"], "s")
    assert record["key"] != fix_record.written(_NAMED, ["repo:r1"], "s2")["key"]
    # The code link pass holds the same names back as for any record.
    assert fix_record.waiting_names(record["tags"], record["value"]) == {"parse_header", "Parser"}
    # As many names of a file as the wire takes, each as long as the wire takes.
    names = tuple(f"load_{i}" for i in range(fix_record.MAX_NAMES + 1))
    many = fix_record.written(dataclasses.replace(_NAMED, named=(("http/parse.py", names),)))
    assert many is not None and f"`load_{fix_record.MAX_NAMES - 1}`" in many["value"]
    assert f"`load_{fix_record.MAX_NAMES}`" not in many["value"]
    sent = MemorySetFromMessagesInput.model_json_schema()["$defs"]["_ChangedFile"]["properties"]
    assert sent["definitions"]["maxItems"] == fix_record.MAX_NAMES
    assert sent["definitions"]["items"]["maxLength"] == fix_record.NAME_CHARS
    longest = "load_" + "n" * (fix_record.NAME_CHARS - 5)
    for name, stated in ((longest, True), (longest + "n", False)):
        one = dataclasses.replace(_NAMED, named=(("http/parse.py", (name,)),))
        assert (fix_record.written(one) is not None) is stated


@pytest.mark.parametrize(
    "activity",
    [
        None,
        fix_record.Activity(edited=("http/parse.py",), commands=(_RUN,)),
        # Names and paths a record cannot state between backticks.
        dataclasses.replace(_NAMED, named=(("http/parse.py", ("a`b", "two words")),)),
        dataclasses.replace(_NAMED, named=(("http/pa rse.py", ("parse_header",)),)),
        # Only a file the session created after its last test run.
        dataclasses.replace(_NAMED, created=("http/parse.py",)),
    ],
)
def test_no_record_is_stated_without_a_definition_a_record_may_name(
    activity: fix_record.Activity | None,
) -> None:
    assert fix_record.written(activity, ["repo:r1"], "s") is None


def test_the_definitions_of_a_changed_file_that_is_no_test_are_kept_beside_it() -> None:
    changed = [
        fix_record.Change("src/a.py", _AT.replace(second=5), ("Parser",)),
        fix_record.Change("src/b.py", _AT.replace(second=5)),
        fix_record.Change("tests/test_a.py", _AT.replace(second=5), ("test_parse",)),
    ]
    activity = fix_record.session_activity([_at(_run(_PASS), 6)], changed)
    assert activity is not None and activity.named == (("src/a.py", ("Parser",)),)


def test_a_file_the_sessions_edit_tool_did_not_write_names_no_definition() -> None:
    # The edit tool wrote one file. A pull during the session rewrote seven more, which
    # the client lists among the changed files with the definitions of other commits.
    at = _AT.replace(second=5)
    pulled = [fix_record.Change(f"http/a{i}.py", at, (f"Pulled{i}",)) for i in range(7)]
    own = fix_record.Change("http/parse.py", at, ("parse_header",))
    ran = _at(_run(_PASS), 6)
    activity = fix_record.session_activity([_at(_edit(), 4), ran], [*pulled, own])
    assert activity is not None and activity.named == (("http/parse.py", ("parse_header",)),)
    # Every changed file is still one a model's record may name.
    assert len(activity.edited) == 8
    record = fix_record.written(activity, ["repo:r1"], "s")
    assert record is not None and record["files"] == ["http/parse.py"]
    assert record["value"].startswith("Fixed in `parse_header` in http/parse.py. Tests passed")
    # The tool may be given the path as the client lists it.
    relative = fix_record.session_activity([_at(_edit("http/parse.py"), 4), ran], [*pulled, own])
    assert relative is not None and relative.named == activity.named
    # A file of the same name in another folder is not the one the tool wrote.
    nested = fix_record.Change("vendor/http/parse.py", at, ("Vendored",))
    both = fix_record.session_activity([_at(_edit(), 4), ran], [own, nested])
    assert both is not None and both.named == activity.named
    # An edit put back leaves no file of the tool's among the changed ones: no record
    # is stated from the files something else wrote.
    undone = fix_record.session_activity([_at(_edit("/work/repo/http/x.py"), 4), ran], pulled)
    assert undone is not None and undone.named == ()
    assert fix_record.written(undone, ["repo:r1"], "s") is None
    # A session with no edit tool call wrote its change with a command: every file's
    # names are kept, six files of them stated.
    by_command = fix_record.session_activity([ran], [*pulled, own])
    assert by_command is not None and len(by_command.named) == 8
    stated = fix_record.written(by_command, ["repo:r1"], "s")
    assert stated is not None and stated["files"] == [f"http/a{i}.py" for i in range(6)]


_RECORDED = fix_records._recorded


async def _captured(
    monkeypatch: pytest.MonkeyPatch,
    state: pipeline_state.WorkflowState,
    replies: list[str],
    *,
    held: bool = False,
    asked: list[str] | None = None,
) -> tuple[pipeline_state.WorkflowState, ScriptedLLM]:
    """`state` through the extract step, its session's observations one passing test run
    seen after the client's changed files were written, and its session one that holds a
    fix record already or not (`held`); `asked` gets the session of each such reading."""
    llm = ScriptedLLM(replies, repeat_last=bool(replies))

    async def _steps(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        return [_at(_run(_PASS), 6)]

    async def _held(state: pipeline_state.WorkflowState) -> bool:
        if asked is not None:
            asked.append(str(state.session_id))
        return held

    monkeypatch.setattr(fix_records, "_recorded", _held)

    async def _inherit(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(fix_records, "session_steps", _steps)
    monkeypatch.setattr("server.memory.app.coverage_sweep_gate.resolve", _inherit)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    return await pipeline._REGISTRY["loom.llm_extract"](state, {}), llm


def _named_capture() -> pipeline_state.WorkflowState:
    state = _capture()
    at = _AT.replace(second=5).isoformat() + "Z"
    state.changed_files = [("http/parse.py", at, ("parse_header", "Parser"))]
    return state


_RULE = "Fix the empty-header crash. In this repo never mock the database."


@pytest.mark.asyncio
async def test_a_session_whose_client_named_the_change_is_still_read_by_the_extractor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One prompt that holds a standing rule, a passing test run and a client that named
    # the changed definitions: the commonest session, and the one a record stated
    # without a model would say least about.
    state = _named_capture()
    state.messages[0]["content"] = _RULE
    rule = {"key": "db_mocks", "value": "The user never mocks the database.", "tags": []}
    state, llm = await _captured(monkeypatch, state, [json.dumps({"facts": [rule, _record()]})])
    # One call, which is shown the user's turn and asked for the record with its cause.
    assert len(llm.calls) == 1 and "never mock the database" in llm.calls[0].user
    assert "FIX RECORD" in llm.calls[0].system
    values = [f["value"] for f in state.extracted_facts]
    assert values == [rule["value"], f"{_CAUSE} Tests passed after the change: `{_RUN}`."]
    assert _STATED not in values


@pytest.mark.asyncio
async def test_a_tested_change_the_extractor_wrote_no_record_of_is_stated_from_the_clients_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marked = ["fix-record", "code", "session-change"]
    empty = json.dumps({"facts": []})
    # The extractor kept nothing of the turns: the change whose tests passed is recorded.
    state, llm = await _captured(monkeypatch, _named_capture(), [empty])
    assert len(llm.calls) == 1 and "FIX RECORD" in llm.calls[0].system
    (record,) = state.extracted_facts
    assert (record["value"], record["tags"]) == (_STATED, marked)
    # A record the checks refuse leaves its cause, and the stated record after it.
    listed = f"{_WRONG}\nFixed in:\n- `parse_header` in http/parse.py"
    state, _ = await _captured(monkeypatch, _named_capture(), [_reply(listed)])
    assert [f["value"] for f in state.extracted_facts] == [_WRONG, _STATED]
    # A session whose earlier capture left a record keeps that one: the stated record
    # has the key of a record that names the same definitions, and states no cause.
    state, _ = await _captured(monkeypatch, _named_capture(), [empty], held=True)
    assert state.extracted_facts == []
    # The session's records are read only for a record that would be stated: not when
    # the extractor wrote one, and not when the client named no definition.
    asked: list[str] = []
    wrote = json.dumps({"facts": [_record()]})
    state, _ = await _captured(monkeypatch, _named_capture(), [wrote], asked=asked)
    assert [f["tags"][0] for f in state.extracted_facts] == ["fix-record"]
    unnamed = _named_capture()
    unnamed.changed_files = [(path, at, ()) for path, at, _ in unnamed.changed_files]
    state, _ = await _captured(monkeypatch, unnamed, [empty], asked=asked)
    assert state.extracted_facts == [] and asked == []
    # A deployment that asks no extractor does not hold its record back: the record the
    # session holds is a stated one, which a later capture of the session revises.
    monkeypatch.setattr(pipeline.settings, "memory_extract_session_captures", False)
    state, llm = await _captured(monkeypatch, _named_capture(), [], held=True, asked=asked)
    assert [f["value"] for f in state.extracted_facts] == [_STATED]
    assert llm.calls == [] and asked == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_session_holds_a_record_when_a_row_of_its_own_is_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.memory.store.rows import build_first_version_row

    ch = KeptCH(tmp_path, ddl("memory"))
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)

    def row(session: str, key: str, tags: list[str], **more: Any) -> dict[str, Any]:
        own = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": session}
        fact = {"memory_key": key, "memory_type": "semantic", "value": _STATED, "tags": tags}
        stored = {"value_json": "{}", "content_sha256": "", "actor": "process:a", "version": 1}
        return build_first_version_row({**own, **fact, **stored, **more}, now=_AT)

    record = ["fix-record", "code"]
    await ch.insert(
        "loom.memory",
        [
            row("s", "fix_record_parse_header_0a1b2c3d", record),
            # Another agent's record of the session, and a fact keyed like a record.
            row("s-agent", "fix_record_parse_header_0a1b2c3d", record, agent="b"),
            row("s-fact", "fix_record_notes", ["code"]),
            # A fact of another capture kind that carries the tag under a key of its own.
            row("s-tag", "request_init_none_header", record),
            # A record its writer deleted is still the session's.
            row("s-gone", "fix_record_parse_header_0a1b2c3d", record, tombstoned_at=_AT),
        ],
    )
    sessions = ("s", "s-agent", "s-fact", "s-tag", "s-gone", "s-2")
    held = [s for s in sessions if await _RECORDED(_capture(s))]
    assert held == ["s", "s-gone"] and degradations.current() == []

    # Records that cannot be read: no record is stated, and the capture goes on.
    async def _unread(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the store is away")

    monkeypatch.setattr(fix_records.memory_repo, "list_by_namespace", _unread)
    assert await _RECORDED(_capture("s-2")) is True
    noted = "memory.set_from_messages: fix_record_unread (RuntimeError)"
    assert degradations.current() == [noted]


@pytest.mark.asyncio
async def test_a_deployment_can_turn_the_model_calls_of_a_session_capture_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipeline.settings, "memory_extract_session_captures", False)
    # With the client's names a record says where the change is and which tests passed,
    # whatever the user's turns were about: it quotes none of them. The rule the user
    # stated is not extracted.
    state = _named_capture()
    state.messages[0]["content"] = "Explain the header parser."
    state.messages.append({"role": "user", "content": _RULE})
    state, llm = await _captured(monkeypatch, state, [])
    assert llm.calls == [] and (state.tokens_in, state.tokens_out) == (0, 0)
    (record,) = state.extracted_facts
    assert record["value"] == _STATED
    # Every step that follows keeps it and none asks a model: it is written under the
    # capture's identity with its own tags and the capture's, and its files.
    sent: list[MemoryBulkSetInput] = []

    async def _no_key(state: pipeline_state.WorkflowState, tokens: set[str]) -> set[str]:
        return set()  # the namespace holds no memory under a name the record states

    async def _policy(state: pipeline_state.WorkflowState) -> str:
        return ""

    async def _write(bulk: MemoryBulkSetInput, **_kw: Any) -> SimpleNamespace:
        sent.append(bulk)
        return SimpleNamespace(written=[])

    monkeypatch.setattr(pipeline, "_verify_clients", lambda state: [llm])
    monkeypatch.setattr(pipeline, "_existing_keys_named", _no_key)
    monkeypatch.setattr(pipeline, "_conflict_policy", _policy)
    monkeypatch.setattr("server.memory.app.bulk_set.handle_memory_bulk_set", _write)
    after = [s.step_id for s in pipeline.DEFAULT_PIPELINE]
    for step in after[after.index("loom.llm_extract") + 1 :]:
        state = await pipeline._REGISTRY[step](state, {})
    assert llm.calls == []
    (bulk,) = sent
    assert (bulk.org, bulk.namespace, bulk.agent, bulk.session_id) == ("o", "n", "a", "s")
    (entry,) = bulk.entries
    assert (entry.memory_key, entry.value) == (record["key"], _STATED)
    # It cites no turn, so no role is attributed to it. It names a file the session
    # changed, so it is marked like the record a model writes.
    unattributed = "source_role:unattributed"
    marked = ["fix-record", "code", "session-change"]
    assert entry.tags == [*marked, "source:claude-code", "repo:r1", unattributed]
    assert entry.files == ["http/parse.py"] and entry.relations == []
    # Without the client's names nothing is written.
    state, llm = await _captured(monkeypatch, _capture(), [])
    assert llm.calls == [] and state.extracted_facts == []
    # No other capture is a session capture: a conversation is still extracted.
    chat = _capture()
    chat.extra_tags = []
    _, llm = await _captured(monkeypatch, chat, [json.dumps({"facts": []})])
    assert len(llm.calls) >= 1


@pytest.mark.asyncio
async def test_a_record_stated_without_a_model_carries_the_commit_of_its_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipeline.settings, "memory_extract_session_captures", False)
    commit = "0123456789abcdef0123456789abcdef01234567"
    state = _named_capture()
    state.extra_tags.append(f"change:{commit}")
    state, llm = await _captured(monkeypatch, state, [])
    assert llm.calls == []
    (record,) = state.extracted_facts
    assert record["tags"] == ["fix-record", "code", "session-change", f"change:{commit}"]
    # Only the marked record carries the commit: it is taken off the capture's tags.
    assert state.extra_tags == ["source:claude-code", "repo:r1"]
    # A capture that leaves no record keeps no commit on its tags either.
    bare = _capture()
    bare.extra_tags.append(f"change:{commit}")
    bare, _ = await _captured(monkeypatch, bare, [])
    assert bare.extracted_facts == [] and bare.extra_tags == ["source:claude-code", "repo:r1"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_replayed_capture_reads_the_observations_its_session_stored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both bodies as a plugin sends them, neither naming a user: each tool call stored
    by `observe.record` in the real table, and the session's deferred capture run by
    the queue's replay, which reads them under its own identity and read scope."""
    import server.identity.app.namespace_ontology as ontology
    import server.memory.app.extract.handler as handler
    from server.memory.app import extraction_policy

    ch = KeptCH(tmp_path, ddl("memory"))

    async def _insert(rows: list[dict[str, Any]], **_: Any) -> None:
        await ch.insert("loom.memory", [dict(r) for r in rows])

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _no_rows(*_a: Any, **_k: Any) -> list[str]:
        return []

    async def _no_policy(org: str, namespace: str) -> str:
        return ""

    async def _no_ontology(org: str, namespace: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(observe, "insert_memory_versions", _insert)
    monkeypatch.setattr(observe, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", _none)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr(fix_records, "session_steps", _SESSION_STEPS)
    who = {"org": "o", "namespace": "n", "agent": "claude-code"}

    def call(
        tool: str, asked: dict[str, Any], shown: dict[str, Any], second: int, session: str = "s-1"
    ) -> ObserveRecordInput:
        return ObserveRecordInput(
            **who,
            session_id=session,
            tool_name=tool,
            tool_input=json.dumps(asked),
            tool_output=json.dumps(shown),
            file_paths=[asked["file_path"]] if "file_path" in asked else [],
            observed_at=f"2024-01-01T10:00:{second:02d}.250Z",
        )

    edit = call(
        "Edit",
        {"file_path": _FILE, "old_string": "return None", "new_string": "return ()  # http/a.py"},
        {"filePath": _FILE},
        3,
    )
    failed = call("Bash", {"command": _RUN}, {"stdout": "F.\n1 failed, 1 passed in 0.04s"}, 1)
    passed = call("Bash", {"command": _RUN}, {"stdout": _PASS, "stderr": ""}, 5)
    later = call("Bash", {"command": _RUN}, {"stdout": "F\n1 failed in 0.02s"}, 9, "s-2")
    # They arrive in another order than the calls were made in, beside another session's.
    stored = [await observe.handle_observe_record(sent) for sent in (edit, passed, later, failed)]
    # The edit's text quotes a path, which the stored step lists beside the edited one.
    assert stored[0].file_paths == [_FILE, "http/a.py"]

    seen: list[Any] = []

    async def _pipeline(steps: Any, state: pipeline_state.WorkflowState) -> Any:
        seen.append((state.user_id, await fix_records.activity_of(state)))
        return state

    monkeypatch.setattr(handler, "get_client", lambda: ch)
    monkeypatch.setattr(extraction_policy, "effective", _no_policy)
    monkeypatch.setattr(pipeline, "run_pipeline", _pipeline)
    monkeypatch.setattr(ontology, "load_namespace_ontology", _no_ontology)
    monkeypatch.setattr(handler, "_write_source_evidence", _no_rows)
    for write in ("_link_written_memories_to_evidence", "write_memory_chunks"):
        monkeypatch.setattr(handler, write, _none)
    monkeypatch.setattr(handler, "_write_session_summary", _none)
    capture = MemorySetFromMessagesInput(
        **who,
        session_id="s-1",
        messages=[
            {"role": "user", "content": "An empty header value crashes request construction."},
            {"role": "assistant", "content": _CAUSE + " All tests pass."},
        ],
        extra_tags=["source:claude-code", "repo:r1"],
        defer=True,
    )
    payload, _, _ = extraction_queue.payload_for(
        capture, scope=WHOLE_NAMESPACE, enqueued_by="process:sa:t:writer"
    )
    await extraction_queue.replay_row({"org": "o", "namespace": "n", "payload": payload})
    assert seen == [("-", _ACTIVITY)]


# What recorded sessions printed, trimmed: a Django run over parallel workers, the
# project's own runner started three ways, and pytest's summary in colour.
_DJANGO_END = (
    "----------------------------------------------------------------------\n"
    "Ran 667 tests in 1.064s\n\nOK (skipped=1)\n"
    + "Destroying test database for alias 'default'...\n" * 7
    + "Destroying test database for alias 'other'...\n" * 6
    + "Destroying test database for alias 'other'..."
)
_SYMPY_END = (
    "random seed:        26313971\nhash randomization: on (PYTHONHASHSEED=611704775)\n\n"
    "sympy/solvers/tests/test_diophantine.py[46] ...........w........................\n"
    "f......f..                                                                  [OK]\n\n"
    "== tests finished: 43 passed, 1 skipped, 2 expected to fail, in 4.67 seconds ==="
)
_SYMPY_BROKEN = (
    "NotImplementedError: \nThis equation is not yet recognized or else has not been simplified\n"
    "sufficiently to put it in a form recognized by diop_classify().\n\n"
    " tests finished: 42 passed, 1 skipped, 2 expected to fail, 1 exceptions, \n"
    "in 5.02 seconds \nDO *NOT* COMMIT!"
)
_UNITTEST_BROKEN = (
    "ModuleNotFoundError: No module named 'migrations'\n\n\n"
    "----------------------------------------------------------------------\n"
    "Ran 1 test in 0.000s\n\nFAILED (errors=1)\nSystem check identified no issues (0 silenced)."
)
_COLOURED = (
    "sklearn/utils/tests/test_multiclass.py::test_type_of_target \x1b[32mPASSED\x1b[0m\n\n"
    "\x1b[33m========================= \x1b[32m1 passed\x1b[0m, \x1b[33m\x1b[1m1 warning\x1b[0m"
    "\x1b[33m in 0.32s\x1b[0m\x1b[33m =========================\x1b[0m"
)
_SYMPY_TEST = (
    "python -c \"\nimport sympy\nsympy.test('sympy/solvers/tests/test_diophantine.py')\n\""
)


def test_a_long_output_that_keeps_its_end_shows_the_verdict() -> None:
    command = "python tests/runtests.py migrations 2>&1 | tail -20"
    long = "Creating test database for alias 'default'...\n" + "." * 4000 + "\n"
    passed = _ended(long + _DJANGO_END, command)
    assert "Ran 667 tests" not in passed["narrative"] and "OK (skipped=1)" in passed["narrative"]
    assert fix_record.session_activity([_edit(), passed]) == fix_record.Activity(
        edited=(_FILE,), commands=(command,)
    )
    failed = _ended(long + _DJANGO_END.replace("OK (skipped=1)", "FAILED (failures=2)"), command)
    assert fix_record.session_activity([_edit(), _run(_PASS), failed]) is None
    # The verdict is further from the end than the client keeps: no pass was seen.
    hidden = _ended(long + _DJANGO_END + "\nDestroying test database for alias 'x'..." * 9, command)
    assert fix_record.session_activity([_edit(), hidden]) is None
    # A command that runs the tests once hides no earlier run, whatever else it does, and
    # neither does one that stops at a failed run (`&&`).
    for once in (
        "cd /work/repo && source .venv/bin/activate && pytest -q 2>&1 | tail -30; echo exit=$?",
        "python - <<'EOF'\nfor path in paths:\n    patch(path)\nEOF\npytest tests -q | tail -30",
        'grep -n "^import pytest" tests/test_a.py; pytest tests/test_a.py -q | tail -3',
        "pytest tests/a.py -q && pytest tests/b.py -q",
        # a line end after `&&` joins nothing of its own
        "cd /work/repo &&\npytest tests/a.py -q &&\n  pytest tests/b.py -q",
        "source .venv/bin/activate && bin/test sympy/core 2>&1 | tail -30",
        # the stages of a pipeline are one run, and the braces of a group are no command
        "bin/test sympy/core 2>&1 | tee /tmp/t.log",
        "{ ./run_tests.sh; } 2>&1 | tail -5",
        # quoted text is no part of the command
        'python -c "import sys; for p in sys.path: print(p)"; pytest tests -q',
        'grep -E "pytest|unittest" setup.cfg; pytest tests -q | tail -40',
    ):
        assert fix_record.session_activity([_edit(), _ended(long + _PASS, once)])
    # a part that only waits, or a comment line, is no second run of a command, named or
    # not
    for single in (
        "[ -f .env ]; bin/test core",
        "if [ -x ./runtests.py ]; then ./runtests.py; fi",
        "# core tests\nbin/test core",
        "# run pytest again\npytest -q tests",
        # nor is a part that shows text in a script handed to a shell named by its path
        "/bin/sh -c 'cat t.log; ./run.sh'",
    ):
        ended = _ended(_SECOND_PASSED, single)
        assert fix_record.session_activity([_edit(), ended]) is not None, single
    # nor is a runner named in the quoted text of a script a shell is handed, whose
    # escaped quotes are the script's own
    handed = _ended(
        _SECOND_PASSED, 'bash -c "echo \\"next: pytest -q a.py; pytest -q b.py\\"; pytest -q tests"'
    )
    assert fix_record.session_activity([_edit(), handed]) is not None
    # An output stored whole shows every run of the command.
    both = _run(_PASS + "\n" + _PASS, "pytest tests/a.py -q; pytest tests/b.py -q")
    assert fix_record.session_activity([_edit(), both])


@pytest.mark.parametrize(
    ("stdout", "command", "listed"),
    [
        # The project's own runner: a script, and its entry point from `python -c`.
        (_SYMPY_END, "bin/test sympy/solvers/tests/test_diophantine.py 2>&1 | tail -50", None),
        (
            _SYMPY_END,
            _SYMPY_TEST + " 2>&1 | tail -10",
            "python -c \" import sympy sympy.test('sympy/solvers/tests/test_diophantine.py') \""
            " 2>&1 | tail -10",
        ),
        # A framework's test command, which runs unittest.
        (
            "Ran 3 tests in 0.093s\n\nOK\nDestroying test database for alias 'default'...",
            "python -m django test admin_inlines --settings=tests.test_sqlite",
            None,
        ),
        # A script that wraps a runner, whose summary comes in colour.
        (_COLOURED, "./scripts/check.sh sklearn/utils", None),
        # The forms other runners close with.
        ("Finished in 0.2 seconds\n5 tests, 0 failures", "mix check", None),
        ("12 runs, 30 assertions, 0 failures, 0 errors, 0 skips", "bin/rails t", None),
        # A brace group is a command, not a tool input that names none.
        ("Ran 3 tests in 0.093s\n\nOK", "{ ./run_tests.sh; } 2>&1 | tail -5", None),
        # A command with a `<<` that no line ends is a run by its summary where a line
        # after that sign is no part that shows text.
        (
            "Ran 3 tests in 0.093s\n\nOK",
            'grep -c "<<EOF" run.sh\n./run_tests.sh',
            'grep -c "<<EOF" run.sh',
        ),
        # Quoted text whose closing quote does not end its word is not the whole script
        # a shell is handed: the call is a part that does more than show text.
        (
            "Ran 3 tests in 0.093s\n\nOK",
            "bash -c 'cd '\\''/work/my repo'\\'' && ./run_tests.sh'",
            None,
        ),
    ],
)
def test_a_command_that_names_no_runner_is_a_test_run_by_its_closing_summary(
    stdout: str, command: str, listed: str | None
) -> None:
    assert fix_record.session_activity([_edit(), _run(stdout, command)]) == fix_record.Activity(
        edited=(_FILE,), commands=(listed or command,)
    )


@pytest.mark.parametrize(
    "last",
    [
        _run(_SYMPY_BROKEN, _SYMPY_TEST + " 2>&1 | tail -20"),
        _run(_UNITTEST_BROKEN, "python -m django test migrations.test_writer -v 1 2>&1 | tail -20"),
        _run("5 tests, 1 failure", "mix check"),
        # The run stands on a line after a `<<` that no line ends.
        _run(_UNITTEST_BROKEN, 'grep -c "<<EOF" run.sh\n./run_tests.sh'),
        # The run stands in quoted text whose closing quote does not end its word.
        _run(_UNITTEST_BROKEN, "bash -c 'cd '\\''/work/my repo'\\'' && ./run_tests.sh'"),
        # The call itself failed, and its error text closes with the summary.
        {
            "kind": "error",
            "narrative": "[error] tool=Bash\ninput: bin/test sympy/solvers\nerror: Exit code 1\n"
            + _SYMPY_BROKEN,
            "error": "Exit code 1\n" + _SYMPY_BROKEN,
        },
    ],
)
def test_a_failing_summary_of_an_unnamed_runner_is_the_last_run(last: dict[str, Any]) -> None:
    assert fix_record.session_activity([_edit(), _run(_PASS), last]) is None


def test_a_script_that_prints_no_runner_summary_is_no_test_run() -> None:
    # What a reproduction script of a recorded session printed at its end.
    said = "✓ PASS: is_ge returns None without assumptions\n\n" + "=" * 50 + "\nAll tests passed! ✓"
    script = _run(said + "\n" + "=" * 50, "python /work/test_fix.py")
    assert fix_record.session_activity([_edit(), script]) is None
    assert fix_record.session_activity([_edit(), _run("OK", "python check.py")]) is None
    # Nor does it take away the pass before it, whatever it printed.
    crashed = _run("Traceback (most recent call last):\nAssertionError", "python repro.py")
    assert fix_record.session_activity([_edit(), _run(_PASS), crashed]) == _ACTIVITY
    # Nor does the log of a failed run that a later command only shows.
    shown = _run(_FAIL, "cat /tmp/earlier.log")
    assert fix_record.session_activity([_edit(), _run(_PASS), shown]) == _ACTIVITY
    # Nor does a loop that waits for a background run and shows its log, passed or failed.
    loop = "until grep -q passed /tmp/t.out; do sleep 5; done; tail -8 /tmp/t.out"
    for printed in (_PASS, _FAIL):
        waited = _run(printed, loop)
        assert fix_record.session_activity([_edit(), _run(_PASS), waited]) == _ACTIVITY, printed
    # Nor does a command whose every part shows text and that holds a `<<` no line ends,
    # in quoted text or in arithmetic, alone or with a line after it. Its pass is no run
    # either.
    for shows in (
        'grep -c "<<EOF" run.sh; tail -3 /tmp/t.log',
        'grep -c "<<EOF" run.sh\ntail -3 /tmp/t.log',
        "echo $((1<<4)); tail -3 /tmp/t.log",
    ):
        assert fix_record.session_activity([_edit(), _run(_PASS, shows)]) is None, shows
        failed = _run(_FAIL, shows)
        assert fix_record.session_activity([_edit(), _run(_PASS), failed]) == _ACTIVITY, shows
    # Nor does a run made with the change stashed, which fails where the change is the fix.
    # A comment line that names the runner is no run on the change, a part before the stash
    # is not read, and a stash the command never brings back puts the change away as well.
    for stashed in (
        "git stash -q; pytest -q tests | tail -2; git stash pop",
        "# pytest without the change\ngit stash -q; pytest -q tests | tail -2; git stash pop",
        "bin/test core; git stash; pytest -q; git stash pop",
        "git stash; git stash drop; pytest -q tests",
    ):
        without = _run(_FAIL, stashed)
        assert fix_record.session_activity([_edit(), _run(_PASS), without]) == _ACTIVITY


_BROUGHT_BACK_OR_KEPT = (
    "pop",
    "apply",
    "branch b",
    "list",
    "show",
    "drop",
    "clear",
    "create",
    "store x",
    "export --print",
    "import abc123",
)


def test_a_loop_or_a_stash_that_leaves_the_run_on_the_change_is_a_test_run() -> None:
    for command in (
        # the loop runs the tests
        "while read t; do pytest $t -q; done < tests.txt",
        # a loop or a condition word, or a time limit, before a command that is no wait
        # is no wait either
        "for t in core solvers; do bin/test $t; done",
        "if [ -f run.sh ]; then ./run.sh; fi",
        "if [ -f a.log ]; then cat a.log; else ./run.sh; fi",
        "timeout 600 bin/test core",
        # a stash after the run, one brought back before it or one that leaves the tree
        # as it is has the change in the tree the run is on
        "pytest -q tests | tail -2; git stash -q",
        "git stash && git pull --rebase && git stash pop && pytest -q tests",
        *(f"git stash {word}; pytest -q tests | tail -2" for word in _BROUGHT_BACK_OR_KEPT),
        # the word after an option of `git` is its command, and this one stashes nothing
        "git --no-pager show stash@{0} | head -3; pytest -q tests",
        # nor is the value of an option the command
        "git -c stash.showStat=false log -1; pytest -q tests",
        "git -C stash status; pytest -q tests",
        # an option other than `-C` and `-c` is read without a value, so the word after
        # this one's value is not read as the command: the command does stash the change
        # and is listed, a limit of the reading
        "git --work-tree .. stash; pytest -q tests",
        # a runner the command does not name, after a stash brought back or one that leaves
        # the tree as it is
        "git stash pop; bin/test core",
        "git stash list; bin/test core",
        # a runner inside a substitution is run by a command that shows its output
        'echo "$(pytest -q tests 2>&1 | tail -3)"',
        # a loop that waits on the runner's name names the runner, so it is listed though
        # it runs nothing: a limit of the reading
        "while pgrep -f pytest >/dev/null; do sleep 5; done; tail out.log",
    ):
        activity = fix_record.session_activity([_edit(), _run(_PASS, command)])
        assert activity is not None and activity.commands == (command,), command
    # a stash brought back on the next line: the run's own line is listed
    lines = _run(_PASS, "git stash\ngit stash apply\npytest -q tests")
    activity = fix_record.session_activity([_edit(), lines])
    assert activity is not None and activity.commands == ("pytest -q tests",)
    # a comment line that names a stash or a runner is no stash command and is not listed
    for note in ("# on the change again, the git stash run failed", "# run pytest again"):
        noted = _run(_PASS, f"{note}\npytest -q tests")
        activity = fix_record.session_activity([_edit(), noted])
        assert activity is not None and activity.commands == ("pytest -q tests",), note
    # nor are the words of a comment after a command on its line: the run is on the change
    for noted in (
        "cd repo  # git stash was dropped\npytest -q tests",
        "bin/test core  # git stash was dropped",
    ):
        assert fix_record.session_activity([_edit(), _run(_PASS, noted)]) is not None, noted
        failing = [_edit(), _run(_PASS), _run(_FAIL, noted)]
        assert fix_record.session_activity(failing) is None, noted
    # a comment line after a line that a backslash continues ends that line, as the shell
    # reads it: the line after the comment is no part of the run
    continued = _run(_PASS, "pytest -q tests \\\n# only the fast ones\n-k fast")
    activity = fix_record.session_activity([_edit(), continued])
    assert activity is not None and activity.commands == ("pytest -q tests # only the fast ones",)


def test_a_command_the_client_cut_in_its_middle_is_listed_by_its_whole_lines() -> None:
    """The plugin keeps both ends of a long command: one that writes a file and then
    runs the tests shows its last line."""
    ran = "git diff --stat; python -m pytest tests/test_blueprints.py -q 2>&1 | tail -3"
    script = (
        "cd /workspace; python - <<'EOF'\np='src/flask/blueprints.py'\ns=open(p).read()\n"
        "s=s.replace('''a''','''b…[812 chars elided]\nopen(p,'w').write(s)\nEOF\n" + ran
    )
    assert fix_record.session_activity(
        [_edit(), _run("60 passed in 0.12s", script)]
    ) == fix_record.Activity(edited=(_FILE,), commands=(ran,))
    # Of a line that holds the cut, the whole words before it are listed when they name
    # the runner: the cut fell inside the last one, or after a space.
    for start in ("tests/test_a.py tests/test_b.p", "tests/test_a.py "):
        one_line = f"cd repo && pytest {start}…[900 chars elided]tests/test_z.py -q"
        assert fix_record.session_activity([_edit(), _run(_PASS, one_line)]) == fix_record.Activity(
            edited=(_FILE,), commands=("cd repo && pytest tests/test_a.py",)
        )
    # A cut inside the runner's name leaves no command to list.
    inside = "cd repo && pyte…[900 chars elided]tests/test_z.py -q"
    assert fix_record.session_activity([_edit(), _run(_PASS, inside)]) is None
    # A run known by its summary alone has no such part: its cut line is not listed.
    unnamed = "bin/test sympy/solvers…[900 chars elided]sympy/core 2>&1 | tail -5"
    assert fix_record.session_activity([_edit(), _run(_SYMPY_END, unnamed)]) is None
    # Of a comment line that holds the cut, what follows the mark stays in the command:
    # it may be the run, and one that fails is the session's last run. The comment's text
    # before the mark is taken out, so a stash or a runner it names is none.
    for note in ("run the changed tests", "compare with git stash"):
        noted = f"cd repo && ls\n# {note} …[900 chars elided] && pytest tests/test_z.py -q"
        steps = [_edit(), _run(_PASS), _run(_FAIL, noted)]
        assert fix_record.session_activity(steps) is None, note
        # One that passes is a run with its verdict, so the pass before it keeps its
        # record: a stash read in the comment would leave the run with none.
        steps = [_edit(), _run(_PASS), _run(_PASS, noted)]
        assert fix_record.session_activity(steps) == _ACTIVITY, note
    # Nor are the comment's words listed as the run.
    shown = "# run pytest on the change …[900 chars elided] | tail -3"
    assert fix_record.session_activity([_edit(), _run(_PASS, shown)]) is None
    # A stash kept in a command that holds the cut may be the words of a comment whose
    # start was cut, or be brought back in the part cut away: the run has no verdict, so
    # one that fails after a pass leaves no record, and one that passes writes none, alone
    # or after a pass.
    for kept in (
        "# compare the tree …[900 chars elided] baseline from git stash\npytest -q tests",
        "cd repo && ls sr…[900 chars elided]he baseline from git stash\npytest -q tests",
        "git stash -q; pytest -q tests/a.py…[900 chars elided] tests/z.py; git stash pop",
    ):
        for steps in (
            [_run(_PASS), _run(_FAIL, kept)],
            [_run(_PASS, kept)],
            [_run(_PASS), _run(_PASS, kept)],
        ):
            assert fix_record.session_activity([_edit(), *steps]) is None, kept
    # A comment after a command ends at the cut mark too: the stash kept after the mark
    # is read, and the run under it has no verdict.
    after = "cd repo  # compare …[900 chars elided] git stash -q\npytest -q tests\ngit stash pop"
    assert fix_record.session_activity([_edit(), _run(_PASS, after)]) is None


_AT = datetime(2024, 1, 1, 10, 0, 5)


def _at(step: dict[str, Any], second: int) -> dict[str, Any]:
    return {**step, "at": _AT.replace(second=second)}


def _changed(*files: tuple[str, float]) -> list[fix_record.Change]:
    """Files of the checkout and the second of the minute each was last written in."""
    return [
        fix_record.Change(path, _AT.replace(second=int(s), microsecond=int(s % 1 * 1e6)))
        for path, s in files
    ]


def test_the_checkouts_changed_files_are_the_sessions_change_whatever_wrote_them() -> None:
    # One command writes the file from a script and runs the tests: no edit tool call.
    command = "python - <<'EOF'\nopen('src/a.py','w').write(s)\nEOF\npytest tests/test_a.py -q"
    steps = [_at(_run("ls output", "ls src"), 1), _at(_run(_PASS, command), 5)]
    assert fix_record.session_activity(steps) is None
    changed = _changed(("src/a.py", 5.2), ("tests/test_a.py", 3.0))
    assert fix_record.session_activity(steps, changed) == fix_record.Activity(
        edited=("src/a.py",), commands=("pytest tests/test_a.py -q",)
    )


def test_a_stash_brought_back_is_a_write_of_the_changed_files() -> None:
    """The client found the file written by `git stash pop`: the pass before the stashed
    run is before the last write, and only a run after the pop bears a record out."""
    stashed = "git stash -q; pytest -q tests | tail -2; git stash pop"
    steps = [_at(_edit(), 1), _at(_run(_PASS), 3), _at(_run(_PASS, stashed), 6)]
    changed = _changed(("http/parse.py", 5.5))
    assert fix_record.session_activity(steps, changed) is None
    assert fix_record.session_activity(
        [*steps, _at(_run(_PASS), 8)], changed
    ) == fix_record.Activity(edited=("http/parse.py",), commands=(_RUN,))


def test_a_file_the_test_run_wrote_does_not_bear_out_a_record_of_a_test_file() -> None:
    """A session that changed only a test, whose run left a file git does not ignore."""
    steps = [_at(_edit("/work/repo/tests/test_parse.py"), 3), _at(_run(_PASS), 5)]
    changed = _changed(("tests/test_parse.py", 3.0), (".coverage", 5.0))
    activity = fix_record.session_activity(steps, changed)
    assert activity == fix_record.Activity(edited=(".coverage",), commands=(_RUN,))
    value = f"{_WRONG} Fixed in `test_empty_header` in tests/test_parse.py."
    kept, dropped = fix_record.settle([_record(value)], activity)
    assert [d["_fix_record"] for d in dropped] == ["names no edited file"]
    assert [f["value"] for f in kept] == [_WRONG]


@pytest.mark.parametrize(
    ("steps", "changed"),
    [
        # The file was written after the run that passed.
        ([_at(_run(_PASS), 5)], _changed(("src/a.py", 6.0))),
        (
            [_at(_run(_PASS), 5), _at(_run("ok", "sed -i s/a/b/ src/a.py"), 9)],
            _changed(("src/a.py", 9.0)),
        ),
        # The last run after the last write failed.
        ([_at(_run(_PASS), 5), _at(_run(_FAIL), 8)], _changed(("src/a.py", 4.0))),
        # Nothing but tests changed, and nothing at all.
        ([_at(_run(_PASS), 5)], _changed(("tests/test_a.py", 4.0), ("spec/a_spec.rb", 4.0))),
        ([_at(_edit(), 3), _at(_run(_PASS), 5)], []),
        # A step with no time is not known to be after the write.
        ([_run(_PASS)], _changed(("src/a.py", 4.0))),
    ],
)
def test_no_activity_when_the_checkout_shows_no_tested_change(
    steps: list[dict[str, Any]], changed: list[fix_record.Change]
) -> None:
    assert fix_record.session_activity(steps, changed) is None


def test_an_edit_that_left_no_file_changed_does_not_end_the_tested_change() -> None:
    """A test file changed for the run and put back after it is not among the
    checkout's changed files."""
    steps = [
        _at(_edit(), 2),
        _at(_edit("/work/repo/tests/test_parse.py"), 3),
        _at(_run(_PASS), 5),
        _at(_edit("/work/repo/tests/test_parse.py"), 7),
    ]
    assert fix_record.session_activity(steps) is None
    activity = fix_record.session_activity(steps, _changed(("http/parse.py", 2.0)))
    assert activity == fix_record.Activity(edited=("http/parse.py",), commands=(_RUN,))
    # The record names the file as the checkout does.
    kept, dropped = fix_record.settle([_record()], activity)
    assert [f["key"] for f in kept] == [_KEY] and dropped == []
    # The same edit left in the checkout was not tested.
    left = _changed(("http/parse.py", 2.0), ("tests/test_parse.py", 7.0))
    assert fix_record.session_activity(steps, left) is None


def test_a_run_seen_in_the_second_of_the_last_write_counts_as_after_it() -> None:
    steps = [_at(_run(_PASS), 5)]
    assert fix_record.session_activity(steps, _changed(("src/a.py", 5.9))) is not None
    assert fix_record.session_activity(steps, _changed(("src/a.py", 6.0))) is None


@pytest.mark.asyncio
async def test_the_changed_files_a_capture_reports_reach_the_rule_as_utc_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.extract.handler import _extract_request_pins

    sent = MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="a",
        session_id="s-1",
        messages=[{"role": "user", "content": "x"}],
        changed_files=[
            {
                "path": "src/a.py",
                "modified_at": "2024-01-01T10:00:05.250Z",
                "definitions": ["Parser"],
            },
            {"path": "tests/test_a.py", "modified_at": "2024-01-01T12:00:03+02:00"},
        ],
    )
    # The request survives the queue as it was sent.
    payload, _, _ = extraction_queue.payload_for(sent, scope=WHOLE_NAMESPACE, enqueued_by="p")
    again = MemorySetFromMessagesInput.model_validate(json.loads(payload))
    assert again.changed_files == sent.changed_files
    pins = _extract_request_pins(again)
    assert pins["changed_files"] == [
        ("src/a.py", "2024-01-01T10:00:05.250Z", ("Parser",)),
        ("tests/test_a.py", "2024-01-01T12:00:03+02:00", ()),
    ]
    state = _capture("s-1")
    state.changed_files = pins["changed_files"]
    assert fix_records._changed(state) == [
        fix_record.Change("src/a.py", datetime(2024, 1, 1, 10, 0, 5, 250000), ("Parser",)),
        fix_record.Change("tests/test_a.py", datetime(2024, 1, 1, 10, 0, 3)),
    ]

    async def _steps(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        return [_at(_run(_PASS), 5)]

    monkeypatch.setattr(fix_records, "session_steps", _steps)
    assert await fix_records.activity_of(state) == fix_record.Activity(
        edited=("src/a.py",), commands=(_RUN,), named=(("src/a.py", ("Parser",)),)
    )
    # A capture that reports none is read by its edit tool's calls, and one whose time
    # cannot be read writes no record.
    unsent = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", messages=[{"role": "user", "content": "x"}]
    )
    assert _extract_request_pins(unsent)["changed_files"] is None
    state.changed_files = [("src/a.py", "yesterday", ())]
    assert await fix_records.activity_of(state) is None
