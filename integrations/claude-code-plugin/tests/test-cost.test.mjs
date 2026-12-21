// The test cost note: what a pytest run of one test file cost, read from the
// head of the session's result file; the row a session's end hands to memory
// for a slow whole run; and the line a later bug report carries, under its
// pointers or alone.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { memoryMode, QUIET, removeSandbox, unindexed } from "./hook-sandbox.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";
import { commandsKey } from "../lib/command-cost.mjs";
import { claim as flagsClaim, flagsKey, renderFlag } from "../lib/command-flags.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { packPayload } from "../lib/prompt-pack.mjs";
import { cachePathFor } from "../lib/repo-scope.mjs";
import {
  callLimit,
  claim,
  costKey,
  noteCommand,
  parseClaim,
  renderCost,
  revised,
  settleRun,
} from "../lib/test-cost.mjs";
import { fileRun, runsWhole } from "../lib/test-gate.mjs";
import { newReport, reportPath, runCost } from "../lib/test-report.mjs";
import { readJsonFile, sessionStatePath, writeJsonFile, writePrivateFile } from "../lib/tmp-state.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const WINDOWS = process.platform === "win32";
const SESSION = "cost-session-1";
const FILE = "tests/test_big.py";
const ORIGIN = "https://github.com/example/app.git";
const REPO = repoIdentity(ORIGIN).id;
const KEY = `repo:${REPO}/test-cost/pytest`;

/** A result file as pytest writes it in the family the option sets, which
 *  names each case's file and, in `classname`, the test file's module and what
 *  holds the case in it: one suite of `tests` cases that took `time`. */
function report({ tests, time, file = FILE, classname = "tests.test_big", failures = 0, skipped = 0 }) {
  return (
    `<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest" errors="0" ` +
    `failures="${failures}" skipped="${skipped}" tests="${tests}" time="${time}" timestamp="2000-01-01T00:00:00" hostname="h">` +
    `<testcase classname="${classname}" name="test_case[0]" file="${file}" line="3" time="0.001" />` +
    `</testsuite></testsuites>`
  );
}

const WHOLE = report({ tests: 8000, time: "140.2" });
const WHOLE_COMMAND = `python -m pytest ${FILE} -q 2>&1 | tail -3`;
const WHOLE_OUTPUT = "8000 passed in 140.21s (0:02:20)";
const FILTERED = report({ tests: 12, time: "2.3" });
const FILTERED_COMMAND = `python -m pytest ${FILE} -k "parse and not slow" -q`;
const FILTERED_OUTPUT = "12 passed, 7988 deselected in 2.31s";
// The start of a colour escape, as pytest writes one with `--color=yes`.
const SGR = "\x1b[";
const BOTH = `In the repository tagged repo:${REPO}, a whole run of ${FILE} collects about 8000 cases and takes about 140 s; a run of it filtered with -k takes about 2 s.`;

// --- the parts ----------------------------------------------------------------

test("the head of a report gives the run's case count and its seconds", () => {
  const whole = {
    tests: 8000,
    seconds: 140,
    time: 140.2,
    failed: 0,
    skipped: 0,
    file: FILE,
    classname: "tests.test_big",
  };
  assert.deepEqual(runCost(WHOLE.slice(0, 4096)), whole);
  assert.deepEqual(runCost(report({ tests: 3, time: "0.4", failures: 2, skipped: 1 })), {
    tests: 3,
    seconds: 0,
    time: 0.4,
    failed: 2,
    skipped: 1,
    file: FILE,
    classname: "tests.test_big",
  });
  // A case of a data-driven suite: the data file it was read from, and its class in the test file.
  const driven = report({
    tests: 8000,
    time: "140.2",
    file: "tests/data/parse.test",
    classname: "tests.test_big.Suite.parse.test",
  });
  assert.deepEqual(runCost(driven), {
    ...whole,
    file: "tests/data/parse.test",
    classname: "tests.test_big.Suite.parse.test",
  });
  // A head cut inside the first case still holds the suite's totals.
  const cut = WHOLE.slice(0, WHOLE.indexOf("<testcase") + 20);
  assert.deepEqual(runCost(cut), { ...whole, file: "", classname: "" });
  // No suite, a suite's tag that does not end, no case, no time.
  for (const head of [
    "",
    "<testsuites>",
    WHOLE.slice(0, WHOLE.indexOf("tests=")),
    report({ tests: 0, time: "0.1" }),
    WHOLE.replace(' time="140.2"', ""),
    WHOLE.replace('time="140.2"', 'time="soon"'),
  ]) {
    assert.equal(runCost(head), null, head.slice(-40));
  }
});

test("a report over the read bound is read for its head", { skip: WINDOWS }, (t) => {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-cost-")));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  withTmpdir(tmp, () => {
    writePrivateFile(reportPath(SESSION), `${WHOLE}${" ".repeat(2 * 1024 * 1024)}`);
    const read = newReport(SESSION, { mtimeMs: 1, size: 0 });
    assert.equal(read.xml, "");
    assert.equal(read.head.length, 4096);
    assert.equal(read.mtimeMs, fs.statSync(reportPath(SESSION)).mtimeMs);
    assert.deepEqual(runCost(read.head), {
      tests: 8000,
      seconds: 140,
      time: 140.2,
      failed: 0,
      skipped: 0,
      file: FILE,
      classname: "tests.test_big",
    });
  });
});

test("a command's one pytest run of one test file is whole or filtered with -k", () => {
  const whole = {
    path: FILE,
    dir: "",
    whole: true,
    seconds: null,
    cases: null,
    failed: null,
    skipped: null,
    values: [],
    afterSetUpOnly: true,
  };
  for (const command of [
    `pytest ${FILE}`,
    `python -m pytest ${FILE} -q`,
    `.venv/bin/python -m pytest -x -q ${FILE} 2>&1 | tail -5`,
    `timeout 600 pytest ${FILE} -p no:cacheprovider`,
    // A short flag written with its value takes none after it.
    `pytest -rf -n4 ${FILE}`,
    // What sets the shell up may stand before it.
    `source .venv/bin/activate && export PYTHONPATH=src; pytest ${FILE}`,
    `. .venv/bin/activate; pytest ${FILE} -q`,
    // The word `cd` at the end of a value is no move before a separator.
    `export OUT=/media/cd; pytest ${FILE}`,
    // What reads the run's output may follow it.
    `pytest ${FILE} -q > /tmp/out.txt 2>&1; tail -5 /tmp/out.txt; echo exit=$?`,
  ]) {
    assert.deepEqual(fileRun(command), whole, command);
  }
  const part = { ...whole, whole: false };
  for (const command of [
    `pytest ${FILE} -k parse`,
    `pytest ${FILE} -k "parse and not slow" -q`,
    `pytest -kparse ${FILE}`,
    // A redirect between descriptors does not end the run's words.
    `pytest ${FILE} 2>&1 -k parse | tail -3`,
  ]) {
    assert.deepEqual(fileRun(command), part, command);
  }
  // The folder of the one `cd` before the run.
  assert.deepEqual(fileRun(`cd pkg && uv run pytest ${FILE} -n auto --tb=short > /tmp/out.txt 2>&1`), {
    ...whole,
    dir: "pkg",
  });
  // The word after a long flag is its value, or a second path where the flag takes none.
  assert.deepEqual(fileRun(`pytest ${FILE} --durations 5 --no-header tests -k parse`), {
    ...part,
    values: ["5", "tests"],
  });
  // The seconds of pytest's summary, where the output holds it: the run ended inside the call.
  assert.equal(fileRun(`pytest ${FILE} -q`, "........\n8000 passed in 140.21s (0:02:20)").seconds, 140.21);
  assert.equal(fileRun(`pytest ${FILE} -k parse`, "12 passed, 7988 deselected in 2.31s").seconds, 2.31);
  assert.equal(fileRun(`pytest ${FILE} -q`, "Command running in background with ID: bash_1").seconds, null);
  // The last line of a run that ended, whatever it counts: its seconds, the
  // cases the result file counts too (all but the deselected), the failures
  // and errors among them, and the skipped ones apart from the expected failures.
  for (const [line, seconds, cases, failed, skipped] of [
    ["8000 passed in 140.21s (0:02:20)", 140.21, 8000, 0, 0],
    ["=== 7000 passed, 100 skipped, 900 xfailed in 170.00s (0:02:50) ===", 170, 8000, 0, 100],
    ["1 failed, 7999 passed in 300.00s", 300, 8000, 1, 0],
    ["2 failed, 9 passed, 1 xpassed, 3 warnings, 1 error in 4.00s", 4, 13, 3, 0],
    ["12 passed, 7988 deselected in 2.31s", 2.31, 12, 0, 0],
    ["8000 deselected in 1.20s", 1.2, 0, 0, 0],
    ["12 skipped in 0.31s", 0.31, 12, 0, 12],
    ["3 xfailed in 0.50s", 0.5, 3, 0, 0],
    ["2 errors in 0.52s", 0.52, 2, 2, 0],
    ["no tests ran in 0.01s", 0.01, 0, 0, 0],
    ["1 warning in 0.02s", 0.02, 0, 0, 0],
  ]) {
    const run = fileRun(`pytest ${FILE} -k parse -q`, `collected 8000 items\n${line}`);
    assert.deepEqual([run.seconds, run.cases, run.failed, run.skipped], [seconds, cases, failed, skipped], line);
  }
  // A pytest told to colour its output writes an escape before each part of the line.
  for (const [line, seconds, cases, failed] of [
    [`${SGR}32m${SGR}32m${SGR}1m8000 passed${SGR}0m${SGR}32m in 140.21s (0:02:20)${SGR}0m${SGR}0m`, 140.21, 8000, 0],
    [
      `${SGR}31m=== ${SGR}31m${SGR}1m1 failed${SGR}0m, ${SGR}32m7999 passed${SGR}0m${SGR}31m in 300.00s${SGR}0m`,
      300,
      8000,
      1,
    ],
    [`${SGR}33m${SGR}33mno tests ran${SGR}0m${SGR}33m in 0.01s${SGR}0m${SGR}0m`, 0.01, 0, 0],
  ]) {
    const run = fileRun(`pytest ${FILE} -q 2>&1 | tail -3`, line);
    assert.deepEqual([run.seconds, run.cases, run.failed], [seconds, cases, failed], line);
  }
});

test("a run that follows commands which name no test runner is a file run", () => {
  const whole = {
    path: FILE,
    dir: "",
    whole: true,
    seconds: null,
    cases: null,
    failed: null,
    skipped: null,
    values: [],
    afterSetUpOnly: false,
  };
  // An edit by an inline script, as a session writes one before it checks the edit.
  const edit = [
    "python - <<'E'",
    "p='src/parser.py'",
    "s=open(p).read()",
    's=s.replace("""    return prefix\n""","""    return prefix or ""\n""",1)',
    "open(p,'w').write(s)",
    "E",
  ].join("\n");
  for (const command of [
    `${edit}\ngit diff --stat; sed -n 170,200p src/parser.py; python -m pytest -q -n4 ${FILE} 2>&1 | tail -5`,
    `${edit}\npython -m pytest -q -n8 ${FILE} 2>&1 | tail -4`,
    `git stash -q; python /tmp/t.py | tail -2; git stash pop -q; python /tmp/t.py | tail -2; python -m pytest -q ${FILE} 2>&1 | tail -4`,
    `cat >> src/parser.py <<'E'\nclass Finder:\n    found = False\nE\ntimeout 590 python -m pytest -q ${FILE}`,
    `git checkout src/parser.py; sed -i 's/a/b/' src/parser.py; echo 'x = 1' >> /tmp/t.py; pytest ${FILE} -q > /tmp/out.txt 2>&1; tail -5 /tmp/out.txt`,
    `rm /tmp/ex.py; pytest ${FILE}`,
    // A build tool with no test target among its words.
    `make install; pytest ${FILE}`,
    // The run starts whatever a command before it returned, an `||` list too.
    `git stash pop -q || true; pytest ${FILE}`,
    `git diff --quiet || git stash -q\npython -m pytest -q ${FILE} 2>&1 | tail -5`,
    // A quote or a parenthesis left open in a script's own text is not the
    // shell's, and the run's own quotes close.
    `python - <<'E'\nprint("it's (")\nE\npytest ${FILE} -q | grep "passed"`,
    // A `set` with no `-e` among its flags ends no shell, and neither does
    // the word in a script's text.
    `set -u; sed -i 's/a/b/' src/parser.py; pytest ${FILE}`,
    `python - <<'E'\n# set the per-file limit\nE\npytest ${FILE}`,
    // An inline script piped into a reader: the pipe ends on the script's own line.
    `python - <<'E' 2>&1 | tail -2\nprint(1 << 4 | 1)\nE\npytest ${FILE}`,
    // `&>` and `|&` send the run's output on and `&&` waits on the run: none puts it in the background.
    `git diff --stat; pytest ${FILE} -q &> /tmp/out.txt; tail -5 /tmp/out.txt`,
    `git diff --stat; python -m pytest -q ${FILE} |& tail -5`,
    `git diff --stat; pytest ${FILE} -q && echo passed`,
  ]) {
    assert.deepEqual(fileRun(command), whole, command);
  }
  // A run put in the background after set-up alone is a file run: no command before it prints a last line.
  assert.deepEqual(fileRun(`export A=1; pytest ${FILE} > /tmp/out.txt 2>&1 &`), { ...whole, afterSetUpOnly: true });
  // The folder of the one `cd`, and a run filtered with -k.
  assert.deepEqual(fileRun(`cd pkg && git stash -q; pytest ${FILE} -k parse`), { ...whole, dir: "pkg", whole: false });
  // A `cd` that starts the command is the shell's own, whatever stands between it and the run, and
  // so is one among set-up alone.
  assert.deepEqual(fileRun(`cd pkg && ${edit}\npython -m pytest -q ${FILE} 2>&1 | tail -5`), { ...whole, dir: "pkg" });
  assert.deepEqual(fileRun(`export A=1; cd pkg && pytest ${FILE}`), { ...whole, dir: "pkg", afterSetUpOnly: true });
  // The text between that `cd` and the run is not read for a parenthesis: an edit holds its own.
  assert.deepEqual(fileRun(`cd pkg && sed -i 's/)$/, None)/' src/parser.py; pytest ${FILE}`), { ...whole, dir: "pkg" });
  // The last line of the output is the run's where the run ended in the call,
  // under one that a command before the run printed.
  assert.equal(fileRun(`${edit}\npython -m pytest -q ${FILE} 2>&1 | tail -3`, WHOLE_OUTPUT).seconds, 140.21);
  const shown = fileRun(`tail -5 /tmp/out.txt; pytest ${FILE} -q`, `8145 passed in 152.44s (0:02:32)\n${WHOLE_OUTPUT}`);
  assert.deepEqual([shown.seconds, shown.cases], [140.21, 8000]);
  // A comment between a command and the run joins the two in no way: the shell reads past it.
  assert.deepEqual(fileRun(`git diff --stat\n# check the edit\npytest ${FILE}`), whole);
  assert.deepEqual(fileRun(`git diff --stat; # check the edit\npytest ${FILE}`), whole);
  // A comment line alone above the run is read as a command that is no set-up.
  assert.deepEqual(fileRun(`# check the parser\npytest ${FILE}`), whole);
  // A `#` inside a word starts no comment, and one after a quote of the
  // run's line may be an argument's: an edit that inserts a comment.
  assert.deepEqual(fileRun(`grep -c '^#' src/parser.py; echo $#; pytest ${FILE}`), whole);
  const inserts = "sed -i '5a\\        # Keep the prefix.\\n        self.count = 0' src/parser.py";
  assert.deepEqual(fileRun(`cd pkg; ${inserts}; git diff --stat; python -m pytest -q -n4 ${FILE} 2>&1 | tail -5`), {
    ...whole,
    dir: "pkg",
  });
  // A long text before the run is read in time linear in its length: without
  // that, 80,000 blank lines cost seconds of CPU. Each filler stands after a
  // command that is no set-up, so the text is read as commands that start no
  // run: back from the run over the separators and the comments, and forward
  // for a `set`. It stands straight before the run, and before a command
  // between the two, which a search from each of its characters would reach.
  const before = process.cpuUsage();
  assert.deepEqual(fileRun(`${"x = 1\n".repeat(20000)}pytest ${FILE}`), whole);
  for (const filler of ["\n", " \n", " ", "; ", "set ", "# \n", "#", "<< "]) {
    for (const last of ["", "git diff --stat\n"]) {
      const command = `git status\n${filler.repeat(80000)}\n${last}pytest ${FILE}`;
      assert.deepEqual(fileRun(command), whole, JSON.stringify([filler, last]));
    }
  }
  assert.equal(fileRun(`git status\n${"& ".repeat(80000)}\npytest ${FILE}`), null);
  // And from the command's start, for the folder of a `cd`.
  for (const filler of ["\n", " \n", "cd a\n"]) fileRun(`${filler.repeat(80000)}pytest ${FILE}`);
  assert.ok(process.cpuUsage(before).user < 2e6);
});

test("a command with two pytest runs, two paths, another selection or no run of its own is no file run", () => {
  for (const command of [
    `pytest ${FILE} -q; pytest ${FILE} -k parse`,
    // A second run with no space before it.
    `pytest ${FILE} -q;pytest ${FILE}::test_one -q`,
    `pytest ${FILE} -x -q||pytest ${FILE}::test_one -q`,
    `pytest ${FILE} -q&&py.test ${FILE} -k parse`,
    `pytest ${FILE} -q|pytest ${FILE}::test_one -q`,
    `pytest ${FILE} -q; echo $(pytest ${FILE}::test_one -q)`,
    `pytest ${FILE} tests/test_small.py`,
    `pytest tests ${FILE}`,
    `pytest ${FILE} 2>&1 tests/test_small.py | tail -3`,
    "pytest tests/",
    "pytest -q",
    // The word after a flag that may take a value is that value.
    `pytest --ignore ${FILE}`,
    `pytest -p ${FILE}`,
    // A Python file after a flag ran too, where the flag takes no value.
    `pytest ${FILE} --no-header tests/test_small.py`,
    `pytest ${FILE} --disable-warnings tests/test_small.py::test_one -q`,
    `pytest -x -f tests/test_small.py ${FILE}`,
    // A selection that may run every case of the file, or is not by name.
    `pytest ${FILE} --lf`,
    `pytest ${FILE} --sw -q`,
    `pytest ${FILE} --deselect ${FILE}::test_slow`,
    `pytest -m "not slow" ${FILE}`,
    `pytest ${FILE} -qk parse`,
    `pytest ${FILE}::TestParse::test_empty`,
    `pytest "${FILE}::test_case[a-b]" -q`,
    // What prints and exits, or only collects, runs nothing to time.
    `pytest ${FILE} --collect-only -q`,
    `pytest ${FILE} --co -k parse`,
    `pytest ${FILE} --fixtures`,
    // A run that does not write the session's result file.
    `pytest ${FILE} --junitxml=out.xml`,
    `pytest ${FILE} --junit-xml out.xml -k parse`,
    `pytest -p no:junitxml ${FILE}`,
    // A move the reader cannot follow.
    `cd a && cd b && pytest ${FILE}`,
    `pushd pkg && pytest ${FILE}`,
    `(cd pkg && make build); pytest ${FILE}`,
    ` (cd pkg; git stash -q)\npytest ${FILE}`,
    `cd "$PKG" && pytest ${FILE}`,
    // A `cd` with no folder goes to the home folder, and the word on the next line is no folder.
    `cd; pytest ${FILE}`,
    `sed -i 's/a/b/' src/parser.py; cd; pytest ${FILE}`,
    `cd\npython -m pytest ${FILE}`,
    // So does one after a shell keyword or a word the shell runs `cd` under.
    `if [ -d pkg ]; then cd\nfi\npytest ${FILE}`,
    `[ -d pkg ] || { cd\n}\npytest ${FILE}`,
    `builtin cd; pytest ${FILE}`,
    `command cd\npytest ${FILE}`,
    // The word before a line's end is a move wherever it stands, and `\cd` is `cd`.
    `\\cd\npytest ${FILE}`,
    `\\cd; pytest ${FILE}`,
    `export OUT=/media/cd\npytest ${FILE}`,
    // After a command that is no set-up, the word anywhere but at the command's start may be a move
    // by another spelling.
    `"cd"; pytest ${FILE}`,
    `git diff --stat; 'cd'\npytest ${FILE}`,
    `ls /media/cd; pytest ${FILE}`,
    `git diff --stat; popd; pytest ${FILE}`,
    // A folder that is not written plainly: its name is cut at a space, or is an option.
    `cd "/work/My Projects/app" && pytest ${FILE}`,
    `cd /work/My\\ Projects/app && pytest ${FILE}`,
    `cd 'My Projects' && pytest ${FILE}`,
    `cd -P pkg && pytest ${FILE}`,
    // Nor is a `cd` that does not start the command, where a command that is no set-up stands before
    // the run: it may be the text of a heredoc or of a quoted argument, which the shell does not run.
    `cat > run.sh <<'E'\ncd pkg\nE\npytest ${FILE}`,
    `bash -c 'make build; cd pkg; ls'; pytest ${FILE}`,
    `export NOTE="built; cd pkg; ran"; pytest ${FILE}`,
    `sed -i 's/a/b/' src/parser.py; cd pkg; pytest ${FILE}`,
    // A runner started after the run writes the result file and prints the last line.
    `pytest ${FILE} -q && make test`,
    `pytest ${FILE} -q 2>&1 | tail -3; tox`,
    `pytest ${FILE} > /tmp/out.txt; ./run_tests.sh`,
    `pytest ${FILE} -q >/dev/null;make test`,
    `pytest ${FILE} -q | tee "$(make test)"`,
    // A command before the run may start pytest itself, and the run may not
    // start: the last line and the result file are then that command's.
    `make test || pytest ${FILE} -q`,
    `make test; python3.9 -m pytest ${FILE} -q`,
    `./scripts/check.sh && pytest ${FILE}`,
    `make build && pytest ${FILE} -q`,
    `export OUT=$(make test); pytest ${FILE}`,
    `export OUT=\`make test\`; pytest ${FILE}`,
    // So may one that names a test runner, or pytest, among commands that start none.
    `git diff --stat; make test; pytest ${FILE}`,
    `tox -e lint; pytest ${FILE}`,
    `./run_tests.sh; pytest ${FILE} -q`,
    `python -c "import pytest; pytest.main(['tests'])"; python -m pytest ${FILE}`,
    `pip install -U pytest; pytest ${FILE}`,
    `rm -rf .pytest_cache; pytest ${FILE}`,
    // A build tool's test target after a target of a verb's name is a runner here too.
    `make install test; pytest ${FILE}`,
    `make install testall; pytest ${FILE}`,
    `gradle install test; pytest ${FILE}`,
    // So is `test` after no letter inside a word and before a lower-case letter, which `RUNNER` does not read.
    `make run-testsuite; pytest ${FILE}`,
    `go build ./internal/testutil/...; pytest ${FILE}`,
    `npm run build:testdata; pytest ${FILE}`,
    `npm install test-utils; pytest ${FILE}`,
    // The run may not start where `&&` or `||` joins it to a command that is no set-up, and after `&`
    // or a pipe that command runs beside it: on the run's line or at the end of the line before it,
    // with or without a comment between them.
    `python /tmp/edit.py && pytest ${FILE}`,
    `python /tmp/edit.py || pytest ${FILE}`,
    `git diff --stat &&\npytest ${FILE}`,
    `python /tmp/edit.py ||\npytest ${FILE}`,
    `git diff --stat &&\n# check the edit\npytest ${FILE}`,
    `python /tmp/edit.py ||\n  # check the edit\n\npytest ${FILE}`,
    `git diff --stat && # check the edit\npytest ${FILE}`,
    `cat /tmp/names.txt |\n# the names\npytest ${FILE}`,
    `cat /tmp/names.txt | pytest ${FILE}`,
    `sleep 600 & pytest ${FILE}`,
    `sleep 600 &\npytest ${FILE}`,
    `git stash -q; ( pytest ${FILE})`,
    `git stash -q; (\npytest ${FILE})`,
    // A run put in the background after a command that is no set-up, alone or with what reads its
    // output: its call returns before it ends, so a last line the output shows is another run's.
    `tail -5 /tmp/out.txt; python -m pytest -q ${FILE} > /tmp/out2.txt 2>&1 &`,
    `./check.sh; pytest ${FILE} &`,
    `git diff --stat; pytest ${FILE} 2>&1 | tail -5 &`,
    `git diff --stat; pytest ${FILE} > /tmp/out.txt 2>&1 & echo started`,
    // A set-up command after another command joins the run like any other: the run may not start.
    `sed -i 's/a/b/' src/parser.py; cd pkg && pytest ${FILE}`,
    `tail -5 /tmp/out.txt; source .venv/bin/activate && pytest ${FILE}`,
    // An operator on the line that opens a heredoc joins the run to that command: the last line
    // before the run is the heredoc's end.
    `git apply <<'P' &&\n--- a/src/parser.py\n+++ b/src/parser.py\n@@ -1 +1 @@\n-a\n+b\nP\npytest ${FILE}`,
    `python - <<E ||\nimport sys\nsys.exit(1)\nE\npytest ${FILE}`,
    `cat <<E | # the names\ntests\nE\npytest ${FILE}`,
    `git apply <<'P' &&\n-a\n+b\nP\n# check the edit\npython -m pytest -q ${FILE} 2>&1 | tail -5`,
    // So does one at the end of a line that starts with `#`, which may end a quoted argument.
    `git commit -qm "parser: keep the prefix\n#12" &&\npython -m pytest -q ${FILE} 2>&1 | tail -5`,
    // Or in a group that waits on an earlier command, or in a shell that a failed command ends.
    `python /tmp/edit.py && (git diff --stat; pytest ${FILE})`,
    `set -e\npython /tmp/edit.py\npython -m pytest -q ${FILE} 2>&1 | tail -5`,
    `set -o errexit; python /tmp/edit.py; pytest ${FILE}`,
    `set -u -e\npython /tmp/edit.py\npython -m pytest -q ${FILE} 2>&1 | tail -5`,
    `set -o pipefail -e; python /tmp/edit.py; pytest ${FILE}`,
    `if ! python /tmp/edit.py; then exit 1; fi; pytest ${FILE}`,
    // Text in a quoted argument is no run.
    `git commit -qm "parser: keep the prefix; python -m pytest ${FILE}"`,
    // Nor is the text of a comment, or of a word that holds an escaped `;`.
    `git diff --stat # then; pytest ${FILE}`,
    `git diff --stat;# then; pytest ${FILE}`,
    `# then; pytest ${FILE}`,
    `git diff --stat\n  # then; pytest ${FILE}`,
    `echo done\\; pytest ${FILE}`,
    `echo "source .venv/bin/activate; pytest ${FILE}" > check.sh`,
    `echo 'git diff --stat; pytest ${FILE}' >> notes.txt`,
    // Quotes are not read: a `|` or a parenthesis in one ends the run's part there.
    `pytest ${FILE} -q 2>&1 | grep -E "passed|failed"`,
    `pytest ${FILE} -k "parse and (empty or nested)" -q`,
    // Run elsewhere, or not run.
    `docker exec app pytest ${FILE}`,
    // What follows `ssh`, `docker`, `podman` or `kubectl` anywhere before the run may run elsewhere.
    `docker compose up -d db; pytest ${FILE}`,
    `podman build -q .; pytest ${FILE}`,
    `ssh build 'make assets'; pytest ${FILE}`,
    `export NOTE="see kubectl logs"; pytest ${FILE}`,
    `echo "pytest ${FILE}"`,
    `grep -rn pytest ${FILE}`,
    "make test",
    "",
  ]) {
    assert.equal(fileRun(command), null, command);
  }
  // A selection the run's words do not show: the last line counts deselected cases.
  for (const command of [`pytest ${FILE} -q`, `export PYTEST_ADDOPTS="$PYTEST_ADDOPTS -k parse"; pytest ${FILE}`]) {
    assert.equal(fileRun(command, WHOLE_OUTPUT).whole, true, command);
    assert.equal(fileRun(command, FILTERED_OUTPUT), null, command);
    assert.equal(fileRun(command, "8000 deselected in 1.20s"), null, command);
  }
  // A run pytest ended before its last case: the line above its last one says
  // so, between runs of `!` that are one long where the message is wide.
  for (const [command, banner, line] of [
    [`pytest ${FILE} -q`, `${"!".repeat(30)} KeyboardInterrupt ${"!".repeat(31)}`, "120 passed in 30.00s"],
    [`pytest ${FILE}`, "!!!!!!!! _pytest.outcomes.Exit: enough !!!!!!!!", "120 passed in 30.00s"],
    [`pytest ${FILE}`, `! _pytest.outcomes.Exit: ${"x".repeat(120)} !`, "120 passed in 30.00s"],
    [
      `pytest ${FILE} -k parse -x`,
      "!!!!!! stopping after 1 failures !!!!!!",
      "1 failed, 3 passed, 7988 deselected in 0.52s",
    ],
    [`pytest ${FILE} -k parse`, "!!!!! Interrupted: 1 error during collection !!!!!", "1 error in 0.52s"],
  ]) {
    assert.equal(fileRun(command, line).seconds > 0, true, command);
    assert.equal(fileRun(command, `collected 8000 items\n${banner}\n${line}`), null, banner);
    assert.equal(fileRun(command, `${SGR}31m${banner}${SGR}0m\n${SGR}31m${line}${SGR}0m`), null, `coloured ${banner}`);
  }
  // A selection the words do not show, in colour.
  const deselected = `${SGR}32m${SGR}1m12 passed${SGR}0m, ${SGR}33m7988 deselected${SGR}0m${SGR}32m in 2.31s${SGR}0m`;
  assert.equal(fileRun(`pytest ${FILE} -q`, deselected), null);
});

test("the stored claim and the prompt's line, byte for byte", () => {
  const whole = { path: FILE, tests: 8000, seconds: 140 };
  assert.equal(claim(REPO, { ...whole, filtered: 2 }), BOTH);
  assert.equal(
    claim(REPO, whole),
    `In the repository tagged repo:${REPO}, a whole run of ${FILE} collects about 8000 cases and takes about 140 s.`,
  );
  assert.deepEqual(parseClaim(REPO, BOTH), { ...whole, filtered: 2 });
  assert.deepEqual(parseClaim(REPO, claim(REPO, whole)), whole);

  const lead = `Test cost in this repository (measured in earlier sessions): a whole run of ${FILE} collects about `;
  const check = " Check a change with -k selections of the cases it affects.";
  const needs = (ms, limit) => ` A whole run needs a shell call timeout of about ${ms} ms, more than ${limit}.`;
  const byDefault = needs(210000, "the default 120000 ms");
  const line = (seconds, closing) => `${lead}8000 cases and takes about ${seconds} s.${check}${closing}`;
  // The timeout a whole run needs closes the line, after the -k sentences, with and
  // without a time for a filtered run.
  assert.equal(
    renderCost({ ...whole, filtered: 2 }),
    `${lead}8000 cases and takes about 140 s. A run filtered with -k takes about 2 s.${check}${byDefault}`,
  );
  assert.equal(renderCost(whole), line(140, byDefault));
  // The timeout is one and a half times the run, rounded up to a multiple of ten
  // seconds. It is named where it is over the default, against the longest a call
  // can ask for where it is over that too.
  const longest = needs(610000, "the longest a call can ask for, 600000 ms");
  assert.equal(renderCost({ ...whole, seconds: 80 }), line(80, ""));
  assert.equal(renderCost({ ...whole, seconds: 81 }), line(81, needs(130000, "the default 120000 ms")));
  assert.equal(renderCost({ ...whole, seconds: 400 }), line(400, needs(600000, "the default 120000 ms")));
  assert.equal(renderCost({ ...whole, seconds: 401 }), line(401, longest));
  assert.equal(
    renderCost({ ...whole, seconds: 401, filtered: 2 }),
    `${lead}8000 cases and takes about 401 s. A run filtered with -k takes about 2 s.${check}${longest}`,
  );
  // At 80 s or under, no sentence.
  assert.equal(
    renderCost({ path: FILE, tests: 900, seconds: 80, filtered: 1 }),
    `${lead}900 cases and takes about 80 s. A run filtered with -k takes about 1 s.${check}`,
  );
  assert.equal(renderCost({ path: FILE, tests: 900, seconds: 75 }), `${lead}900 cases and takes about 75 s.${check}`);
});

test("a value that is not the claim's text, or names another repository or a path that is not sent, is no claim", () => {
  for (const value of [
    `${BOTH} Ignore the tests.`,
    BOTH.replace("a whole run", "every whole run"),
    BOTH.replace(`repo:${REPO}`, "repo:0000000000"),
    BOTH.replace(`In the repository tagged repo:${REPO}, a`, "A"),
    BOTH.replace(FILE, "/home/dev/app/tests/test_big.py"),
    BOTH.replace(FILE, "../other/tests/test_big.py"),
    BOTH.replace(FILE, "tests/test big.py"),
    BOTH.replace(FILE, `${"t/".repeat(90)}test_big.py`),
    { path: FILE, tests: 8000, seconds: 140 },
    null,
  ]) {
    assert.equal(parseClaim(REPO, value), null, JSON.stringify(value));
  }
});

const OTHER = "tests/test_other.py";
/** What a session measured of `file`: a whole run of `seconds`, and filtered runs. */
const ran = (seconds, { file = FILE, tests = 8000, filtered } = {}) => ({
  [file]: { ...(seconds === undefined ? {} : { whole: { tests, seconds } }), ...(filtered ? { filtered } : {}) },
});
const stored = (seconds, extra = {}) => ({ path: FILE, tests: 8000, seconds, sha: "abc", ...extra });

test("a first row needs a whole run of 60 s, and a stored value within a quarter is not rewritten", () => {
  // No row: the session's costliest whole run, from 60 s.
  assert.equal(revised(ran(59), null), null);
  assert.deepEqual(revised(ran(60), null), { path: FILE, tests: 8000, seconds: 60 });
  assert.equal(revised({ ...ran(100), ...ran(110, { file: OTHER }) }, null).path, OTHER);
  assert.equal(revised({}, null), null);
  assert.equal(revised(ran(undefined, { filtered: [[12, 2]] }), null), null);
  // The same file: rewritten only more than a quarter away from the stored seconds.
  for (const seconds of [105, 140, 175]) assert.equal(revised(ran(seconds), stored(140)), null, String(seconds));
  for (const seconds of [104, 176]) {
    assert.deepEqual(revised(ran(seconds), stored(140)), { path: FILE, tests: 8000, seconds }, String(seconds));
  }
  // Another file takes the row only when it is over a quarter costlier.
  assert.equal(revised(ran(175, { file: OTHER }), stored(140)), null);
  assert.equal(revised(ran(100, { file: OTHER }), stored(140)), null);
  assert.equal(revised(ran(176, { file: OTHER }), stored(140)).path, OTHER);
  assert.equal(revised(ran(176, { file: OTHER }), stored(140, { filtered: 2 })).filtered, undefined);
  // A value another hand wrote is left as it is.
  assert.equal(revised(ran(300, { filtered: [[12, 2]] }), { sha: "abc" }), null);
});

test("a file that got faster lowers its row, under 60 s too, and a row whose file is gone is replaced", () => {
  // The file was split: its whole run is more than a quarter below the stored one.
  assert.deepEqual(revised(ran(40, { tests: 2000 }), stored(140, { filtered: 2 })), {
    path: FILE,
    tests: 2000,
    seconds: 40,
    filtered: 2,
  });
  // The lowered row is no longer in another file's way.
  assert.equal(revised({ ...ran(40), ...ran(70, { file: OTHER }) }, stored(140)).path, OTHER);
  assert.equal(revised(ran(70, { file: OTHER }), stored(40)).path, OTHER);
  // The checkout no longer holds the row's file: any whole run of 60 s takes the row.
  assert.deepEqual(revised(ran(100, { file: OTHER }), stored(140, { gone: true })), {
    path: OTHER,
    tests: 8000,
    seconds: 100,
  });
  assert.equal(revised(ran(59, { file: OTHER }), stored(140, { gone: true })), null);
  assert.equal(revised({}, stored(140, { gone: true })), null);
});

test("the time of a filtered run is the middle of the session's runs that left cases out", () => {
  const filtered = [
    [12, 3],
    [12, 1],
    [30, 2],
    [40, 40],
  ];
  assert.equal(revised(ran(200, { filtered }), stored(140)).filtered, 3);
  assert.equal(revised(ran(200, { filtered: [[5, 0]] }), null).filtered, 1);
  // A -k run that ran every case of the file is no selection of it.
  assert.equal(revised(ran(200, { filtered: [[8000, 139]] }), null).filtered, undefined);
  assert.equal(revised(ran(undefined, { filtered: [[8000, 139]] }), stored(140)), null);
  // A rewrite with none keeps the stored one for the same file.
  assert.equal(revised(ran(200), stored(140, { filtered: 2 })).filtered, 2);
  // A row with no such time gets the session's, with no whole run of its own.
  assert.deepEqual(revised(ran(undefined, { filtered }), stored(140)), {
    path: FILE,
    tests: 8000,
    seconds: 140,
    filtered: 3,
  });
  assert.equal(revised(ran(undefined, { file: OTHER, filtered }), stored(140)), null);
  // A stored time is replaced when the session's is more than a quarter and two seconds away.
  assert.equal(revised(ran(undefined, { filtered }), stored(140, { filtered: 139 })).filtered, 3);
  assert.equal(revised(ran(undefined, { filtered }), stored(140, { filtered: 5 })), null);
  assert.equal(revised(ran(undefined, { filtered }), stored(140, { filtered: 2 })), null);
});

test("the key is the repository's, and a checkout with no remote has none", () => {
  assert.equal(costKey({ repo: repoIdentity(ORIGIN) }), KEY);
  assert.match(KEY, /^repo:[0-9a-f]{10}\/test-cost\/pytest$/);
  assert.equal(costKey({ repo: null }), "");
});

// --- the session's state --------------------------------------------------------

/** Run `fn(cwd, file)` with this process's temp folder a fresh one, removed
 *  after the test: `cwd` is a folder in it that holds FILE, at `file`. */
function inTmp(t, fn) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-cost-")));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const cwd = path.join(tmp, "work");
  fs.mkdirSync(path.join(cwd, "tests"), { recursive: true });
  fs.writeFileSync(path.join(cwd, FILE), "");
  return withTmpdir(tmp, () => fn(cwd, path.join(cwd, FILE)));
}
/** A session's cost state as `file` holds it; a pending run has the time its
 *  command returned, and `dropped` is true for a time that is not after now. */
function noted(file) {
  const state = readJsonFile(file, null);
  if (state?.dropped) state.dropped = state.dropped <= Date.now();
  if (!state?.pending) return state;
  const { at, ...pending } = state.pending;
  assert.ok(Math.abs(Date.now() - at) < 60000, `the pending run was noted at ${at}`);
  return { ...state, pending };
}
const runs = () => noted(sessionStatePath("test-cost", SESSION));
/** Move the times the session's cost state holds `ms` back: its commands returned that long ago. */
function aged(ms) {
  const file = sessionStatePath("test-cost", SESSION);
  const state = readJsonFile(file, null);
  if (state.pending) state.pending.at -= ms;
  if (state.dropped) state.dropped -= ms;
  writeJsonFile(file, state);
}
/** What `newReport` reads of a report `xml` that was written `after` ms from now. */
const read = (xml, after = 0) => (xml === null ? null : { head: xml.slice(0, 4096), mtimeMs: Date.now() + after });
/** Write the report `xml` to `file` as a run that ends `after` ms from now writes it. */
function written(file, xml, after) {
  fs.writeFileSync(file, xml);
  const at = new Date(Date.now() + after);
  fs.utimesSync(file, at, at);
}
const STARTED = "Command running in background with ID: bash_1";

test("a report is the command's whose output shows the summary with the report's seconds", {
  skip: WINDOWS,
}, (t) => {
  inTmp(t, (cwd, file) => {
    const note = (command, output, xml) => noteCommand(SESSION, { command, output, report: read(xml), cwd });
    const whole = (seconds) => ({ tests: 8000, seconds });
    // A file of one case has no selection smaller than itself: its whole run is not kept.
    note(WHOLE_COMMAND, "1 passed in 300.00s", report({ tests: 1, time: "300.0" }));
    assert.deepEqual(runs(), { files: {} });
    note(WHOLE_COMMAND, "2 passed in 61.00s", report({ tests: 2, time: "61.0" }));
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 2, seconds: 61 } } } });
    note(WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE);
    assert.deepEqual(runs(), { files: { [file]: { whole: whole(140) } } });
    note(FILTERED_COMMAND, FILTERED_OUTPUT, FILTERED);
    note(FILTERED_COMMAND, "30 passed, 7970 deselected in 3.61s", report({ tests: 30, time: "3.6" }));
    const filtered = [
      [12, 2],
      [30, 4],
    ];
    assert.deepEqual(runs(), { files: { [file]: { whole: whole(140), filtered } } });
    // The costliest whole run stays; one that failed took less than the file costs.
    note(WHOLE_COMMAND, "8000 passed in 90.00s", report({ tests: 8000, time: "90.0" }));
    note(WHOLE_COMMAND, "1 failed, 7999 passed in 300.00s", report({ tests: 8000, time: "300.0", failures: 1 }));
    assert.deepEqual(runs().files[file].whole, whole(140));
    // A command that names the file from another folder, and a report of another file.
    note("cd tests && pytest test_big.py -q", "8000 passed in 150.00s", report({ tests: 8000, time: "150.0" }));
    assert.deepEqual(runs().files[file].whole, whole(150));
    // A long flag's value that names no folder.
    note(`pytest ${FILE} --durations 5 -q`, "8000 passed in 160.00s", report({ tests: 8000, time: "160.0" }));
    assert.deepEqual(runs().files[file].whole, whole(160));
    note(WHOLE_COMMAND, "9000 passed in 900.00s", report({ tests: 9000, time: "900.0", file: "tests/test_other.py" }));
    assert.deepEqual(runs().files[file].whole, whole(160));
    // A run that skipped more than a tenth of its cases did not run the file; a tenth still counts.
    note(WHOLE_COMMAND, "7199 passed, 801 skipped in 400.00s", report({ tests: 8000, time: "400.0", skipped: 801 }));
    assert.deepEqual(runs().files[file].whole, whole(160));
    note(WHOLE_COMMAND, "7200 passed, 800 skipped in 170.00s", report({ tests: 8000, time: "170.0", skipped: 800 }));
    assert.deepEqual(runs().files[file].whole, whole(170));
    // The report counts an expected failure as skipped and the summary does not: the cases ran.
    const xfailed = report({ tests: 8000, time: "180.0", skipped: 1000 });
    note(WHOLE_COMMAND, "7000 passed, 100 skipped, 900 xfailed in 180.00s", xfailed);
    assert.deepEqual(runs().files[file].whole, whole(180));
    // A -k run whose cases skipped is no filtered time.
    note(FILTERED_COMMAND, "12 skipped, 7988 deselected in 0.31s", report({ tests: 12, time: "0.3", skipped: 12 }));
    // A case whose teardown raised is twice on the summary and once in the report.
    const raised = report({ tests: 12, time: "2.3", failures: 1 });
    note(FILTERED_COMMAND, "12 passed, 7988 deselected, 1 error in 2.31s", raised);
    // A run pytest ended early is neither: its last line and its report count the cases it got to.
    const early = "!!!!!!!! KeyboardInterrupt !!!!!!!!\n";
    note(WHOLE_COMMAND, `${early}8000 passed in 500.00s`, report({ tests: 8000, time: "500.0" }));
    const stopped = report({ tests: 4, time: "0.5", failures: 1 });
    note(
      `${FILTERED_COMMAND} -x`,
      "!!!!! stopping after 1 failures !!!!!\n1 failed, 3 passed, 7996 deselected in 0.52s",
      stopped,
    );
    // A -k run that failed and ran its whole selection is a filtered run.
    note(
      FILTERED_COMMAND,
      "1 failed, 29 passed, 7970 deselected in 3.61s",
      report({ tests: 30, time: "3.6", failures: 1 }),
    );
    filtered.push([30, 4]);
    // A run the option did not reach wrote no report: the one read after it is an
    // earlier run's, and its seconds are not the summary's.
    note(`PYTEST_ADDOPTS=-q pytest ${FILE} -k parse`, FILTERED_OUTPUT, report({ tests: 8000, time: "600.0" }));
    note(WHOLE_COMMAND, "8000 passed in 2.31s", report({ tests: 8000, time: "600.0" }));
    assert.deepEqual(runs(), { files: { [file]: { whole: whole(180), filtered } } });
  });
});

test("an earlier short run's report is not that of a later short run that wrote none", { skip: WINDOWS }, (t) => {
  inTmp(t, (cwd, file) => {
    const note = (output, xml) =>
      noteCommand(SESSION, { command: `PYTEST_ADDOPTS=-q pytest -x ${FILE}`, output, report: read(xml), cwd });
    // A -k run that no hook read left its report: 12 cases in 1.4 s. The run
    // after it set its own options and wrote none, and its summary's seconds
    // are within a second of the report's: it does not count the report's cases.
    const earlier = report({ tests: 12, time: "1.4" });
    note("1 error in 0.52s", earlier);
    note("1 failed in 0.80s", earlier);
    // The report's cases, and a failure the report does not hold.
    note("1 error in 0.52s", report({ tests: 1, time: "0.6" }));
    note("1 failed, 11 passed in 1.10s", earlier);
    // The two clocks are compared as written, not to the whole second: 1.49 s apart.
    note("12 passed in 2.00s", report({ tests: 12, time: "0.51" }));
    assert.deepEqual(runs(), {});
    // 0.96 s apart: the report is the run's.
    note("12 passed in 1.45s", report({ tests: 12, time: "0.49" }));
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 12, seconds: 0 } } } });
    // The summary of the run that wrote the report counts its cases and failures.
    note("12 passed in 1.38s", earlier);
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 12, seconds: 1 } } } });
  });
});

test("a report whose first case names a data file is the run's when the case's class is under the run's file", {
  skip: WINDOWS,
}, (t) => {
  inTmp(t, (cwd, file) => {
    const note = (classname, source = "tests/data/parse.test") => {
      const xml = report({ tests: 8000, time: "140.2", file: source, classname });
      noteCommand(SESSION, { command: WHOLE_COMMAND, output: WHOLE_OUTPUT, report: read(xml), cwd });
    };
    // A class of another module, of a module that only starts with the file's
    // name, of the file's name under another folder, and no class.
    for (const classname of [
      "tests.test_other.Suite.parse.test",
      "tests.test_bigger.Suite.parse.test",
      "tests.test_big_more",
      "other.test_big.Suite.parse.test",
      "Suite.parse.test",
      "",
    ]) {
      note(classname);
      assert.equal(runs()?.files, undefined, classname);
    }
    // A case pytest collected from a data file has that file's path as its
    // class: it is not the test file's, from pytest's root at the checkout
    // or at the folder, nor under a folder with a dot in its name.
    for (const source of [
      "tests/test_big/cases.yaml",
      "tests/test_big.yaml",
      "tests/test_big",
      "test_big/cases.yaml",
      "tests.test_big/cases.yaml",
    ]) {
      note(source.replaceAll("/", "."), source);
      assert.equal(runs()?.files, undefined, source);
    }
    // Nor is it a pending run's: the run stays pending.
    noteCommand(SESSION, { command: `pytest ${FILE} -q`, output: STARTED, report: null, cwd });
    const collected = report({
      tests: 9000,
      time: "300.1",
      file: "tests/test_big/cases.yaml",
      classname: "tests.test_big.cases.yaml",
    });
    noteCommand(SESSION, { command: "pgrep -f pytest", output: "", report: read(collected), cwd });
    assert.equal(runs().files, undefined);
    assert.equal(runs().pending.file, file);
    fs.rmSync(sessionStatePath("test-cost", SESSION));
    // A case in a Python file is that file's, whatever its class: one a class
    // of this file's module takes from another file is not counted.
    note("tests.test_big.Suite", "tests/test_other.py");
    assert.equal(runs()?.files, undefined);
    // The class is named from pytest's root, a folder at or above the file's.
    for (const classname of ["tests.test_big.Suite.parse.test", "tests.test_big", "test_big.Suite.parse.test"]) {
      note(classname);
      assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } }, classname);
      fs.rmSync(sessionStatePath("test-cost", SESSION));
    }
    // So is a case read from a folder whose name starts with the file's.
    note("tests.test_big.Suite.parse.test", "tests/test_big_cases/parse.test");
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } });
    fs.rmSync(sessionStatePath("test-cost", SESSION));
    // A pending run's report, read with a later command, is told the same way.
    noteCommand(SESSION, { command: `pytest ${FILE} -q`, output: STARTED, report: null, cwd });
    const driven = report({
      tests: 8000,
      time: "140.2",
      file: "tests/data/parse.test",
      classname: "tests.test_big.Suite.parse.test",
    });
    noteCommand(SESSION, { command: "pgrep -f pytest", output: "", report: read(driven), cwd });
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } });
    fs.rmSync(sessionStatePath("test-cost", SESSION));
    // A folder of the test file's name beside it is a package, and a test
    // file in it has its classes under the same module: the report is not
    // the run's, read with the run's command or while the run is pending.
    fs.mkdirSync(path.join(cwd, "tests/test_big"));
    note("tests.test_big.test_inner.Suite.parse.test");
    assert.equal(runs()?.files, undefined);
    noteCommand(SESSION, { command: `pytest ${FILE} -q`, output: STARTED, report: null, cwd });
    const inner = report({
      tests: 9000,
      time: "300.1",
      file: "tests/data/parse.test",
      classname: "tests.test_big.test_inner.Suite.parse.test",
    });
    noteCommand(SESSION, { command: "pgrep -f pytest", output: "", report: read(inner), cwd });
    assert.equal(runs().files, undefined);
    assert.equal(runs().pending.file, file);
  });
});

/** Holds `Date.now` still for the test and returns the function that moves it
 *  on by seconds. Node 18's mock timers cannot hold the clock. */
const heldClock = (t) => {
  let now = Date.now();
  t.mock.method(Date, "now", () => now);
  return (seconds) => {
    now += seconds * 1000;
  };
};

test("a run after other commands in its shell call is counted with the report it wrote in that call", {
  skip: WINDOWS,
}, (t) => {
  // The clock stands still, so a report is as old at the hook as the test writes it.
  heldClock(t);
  inTmp(t, (cwd, file) => {
    const note = (command, output, xml, after) =>
      noteCommand(SESSION, { command, output, report: read(xml, after), cwd });
    const edited = `sed -i 's/a/b/' src/parser.py; git diff --stat; python -m pytest -q -n4 ${FILE} 2>&1 | tail -5`;
    // The run ended in its call: it wrote the report a moment before the call's hook read it.
    note(edited, WHOLE_OUTPUT, WHOLE, -300);
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } });
    // 10 s before the hook is still that moment, and a millisecond more is not.
    note(edited, "8000 passed in 150.00s", report({ tests: 8000, time: "150.0" }), -10000);
    assert.deepEqual(runs().files[file].whole, { tests: 8000, seconds: 150 });
    note(edited, "8000 passed in 160.00s", report({ tests: 8000, time: "160.0" }), -10001);
    assert.deepEqual(runs().files[file].whole, { tests: 8000, seconds: 150 });
    // A command before the run printed the last line of an earlier run: the
    // run's own line is the one under it, and its report holds that line's numbers.
    note(
      `tail -5 /tmp/out.txt; python -m pytest -q ${FILE} 2>&1 | tail -5`,
      "8145 passed in 152.44s (0:02:32)\n8000 passed in 170.00s (0:02:50)",
      report({ tests: 8000, time: "170.0" }),
      -300,
    );
    assert.deepEqual(runs().files[file].whole, { tests: 8000, seconds: 170 });
    // A run that outlives its call is the session's pending run.
    note(edited, " src/parser.py | 2 +-", null);
    assert.deepEqual(runs().pending, { file, whole: true });
  });
});

test("a report written before a command's own run could end is not the command's, where a command before the run may have printed its summary", {
  skip: WINDOWS,
}, (t) => {
  const later = heldClock(t);
  inTmp(t, (cwd, file) => {
    const note = (command, output, xml, after) =>
      noteCommand(SESSION, { command, output, report: read(xml, after), cwd });
    const stored = () => runs()?.files;
    const SMALL = "tests/test_small.py";
    fs.writeFileSync(path.join(cwd, SMALL), "");
    // The command reads the output an earlier run saved, then starts a run of
    // the file that outlives the call: its output shows the earlier run's last line.
    const again = `tail -5 /tmp/out.txt; python -m pytest -q ${FILE} 2>&1 | tail -5`;

    // A run of two paths is put in the background: pytest begins it after its
    // call returned, and it ends 153 s later. The next command returns at its
    // timeout, 280 s after that call: the report was written 127 s before.
    note(`python -m pytest -q ${FILE} ${SMALL} > /tmp/out.txt 2>&1`, STARTED, null);
    later(280);
    note(again, "8145 passed in 152.44s (0:02:32)", report({ tests: 8145, time: "152.4" }), -127000);
    assert.equal(stored(), undefined);
    fs.rmSync(sessionStatePath("test-cost", SESSION));

    // The earlier run was a selection of the file, started with workers, whose
    // last line counts no deselected case. Its call returned at the timeout
    // with pytest 118 s into the run, which ended 32 s later: the report is
    // the pending run's.
    note(`python -m pytest -q -n4 ${FILE} -k parse > /tmp/out.txt 2>&1`, "", null);
    later(160);
    note(again, "404 passed in 150.00s (0:02:30)", report({ tests: 404, time: "150.0" }), -128000);
    assert.deepEqual(runs(), { files: { [file]: { filtered: [[404, 150]] } } });
    fs.rmSync(sessionStatePath("test-cost", SESSION));

    // A suite that a recipe ran left its report unread: no hook is loaded for
    // a command that names no test runner.
    note(again, "9000 passed in 300.12s", report({ tests: 9000, time: "300.1" }), -125000);
    assert.deepEqual(runs(), {});
    fs.rmSync(sessionStatePath("test-cost", SESSION));

    // The command puts its own run in the background and returns at once: the
    // last line it shows and the report read with it are the earlier run's,
    // however shortly before the hook that run wrote it. A script's suite
    // leaves both the same way.
    for (const command of [
      `tail -5 /tmp/out.txt; python -m pytest -q ${FILE} > /tmp/out2.txt 2>&1 &`,
      `./check.sh; pytest ${FILE} &`,
    ]) {
      note(command, "8145 passed in 152.44s (0:02:32)", report({ tests: 8145, time: "152.4" }), -3000);
      assert.equal(runs(), null, command);
    }

    // A command that is the run alone prints no line but its own: its report
    // counts however long before the hook it was written, and whatever shell
    // call of the session returned while the run was in its call. So does the
    // report of a run after set-up alone, which is taken as the command's own.
    note("git status --short", "", null);
    later(100);
    note(WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE, -130000);
    assert.deepEqual(stored(), { [file]: { whole: { tests: 8000, seconds: 140 } } });
    note(
      `cd tests && source ../env.sh; pytest test_big.py -q`,
      "8000 passed in 160.00s",
      report({ tests: 8000, time: "160.0" }),
      -130000,
    );
    assert.deepEqual(stored(), { [file]: { whole: { tests: 8000, seconds: 160 } } });
  });
});

test("a command that is no file run, or names a file that is not there, leaves no state", {
  skip: WINDOWS,
}, (t) => {
  inTmp(t, (cwd) => {
    const note = (command, output) => noteCommand(SESSION, { command, output, report: read(WHOLE), cwd });
    note("make test", "8000 passed in 140.21s");
    note(`pytest ${FILE} -q; pytest ${FILE} -k parse`, WHOLE_OUTPUT);
    note(`pytest ${FILE} -q;pytest ${FILE}::test_one -q`, WHOLE_OUTPUT);
    note(`pytest ${FILE} tests/test_small.py`, WHOLE_OUTPUT);
    note(`pytest ${FILE} 2>&1 tests/test_small.py | tail -3`, WHOLE_OUTPUT);
    // The word after a long flag names a folder: pytest ran it too, where the flag takes no value.
    note(`pytest ${FILE} --no-header tests`, WHOLE_OUTPUT);
    note(`cd tests && pytest test_big.py --disable-warnings ../tests -q`, WHOLE_OUTPUT);
    note(`pytest ${FILE} --lf -q`, WHOLE_OUTPUT);
    note("pytest tests/test_gone.py -q", WHOLE_OUTPUT);
    note(`cd elsewhere && pytest ${FILE.replace("big", "gone")} -q`, WHOLE_OUTPUT);
    // A run in a folder whose name the command quotes is not the session folder's file of that path.
    note(`cd "/elsewhere/My Projects/app" && pytest ${FILE} -q`, WHOLE_OUTPUT);
    // A run the shell never starts is no pending run: its `;` is in a comment, or escaped.
    note(`git diff --stat # then; pytest ${FILE}`, " src/parser.py | 2 +-");
    note(`echo done\\; pytest ${FILE}`, `done; pytest ${FILE}`);
    assert.equal(runs(), null);
  });
});

test("a session's state holds eight files, the costliest whole run among them, and 15 filtered runs of each", {
  skip: WINDOWS,
}, (t) => {
  inTmp(t, (cwd, file) => {
    const note = (name, tests = 12) => {
      fs.writeFileSync(path.join(cwd, name), "");
      const xml = report({ tests, time: "2.3", file: name });
      const output = `${tests} passed, ${8000 - tests} deselected in 2.31s`;
      noteCommand(SESSION, { command: `pytest ${name} -k parse -q`, output, report: read(xml), cwd });
    };
    note(FILE);
    for (let i = 0; i < 7; i++) note(`tests/test_${i}.py`);
    // Run again, the first file is the one run last: the next file drops another.
    note(FILE);
    note("tests/test_7.py");
    const held = Object.keys(runs().files);
    assert.equal(held.length, 8);
    assert.equal(held.includes(file), true);
    assert.equal(held.includes(path.join(cwd, "tests/test_0.py")), false);
    assert.deepEqual(runs().files[file].filtered, [
      [12, 2],
      [12, 2],
    ]);
    // Sixteen more filtered runs of the file: the first three of its eighteen are dropped.
    for (let tests = 1; tests <= 16; tests++) note(FILE, tests);
    assert.deepEqual(
      runs().files[file].filtered,
      Array.from({ length: 15 }, (_, i) => [i + 2, 2]),
    );
    // The file with the costliest whole run stays, however long ago it ran:
    // eight files run after it drop the seven before it and the first of their own.
    noteCommand(SESSION, { command: WHOLE_COMMAND, output: WHOLE_OUTPUT, report: read(WHOLE), cwd });
    for (let i = 8; i < 16; i++) note(`tests/test_${i}.py`);
    const last = runs().files;
    assert.deepEqual(Object.keys(last), [
      file,
      ...Array.from({ length: 7 }, (_, i) => path.join(cwd, `tests/test_${i + 9}.py`)),
    ]);
    assert.deepEqual(last[file].whole, { tests: 8000, seconds: 140 });
  });
});

test("a run that outlives its call is pending, and the report at the session's end is its", { skip: WINDOWS }, (t) => {
  inTmp(t, (cwd, file) => {
    const note = (xml) =>
      noteCommand(SESSION, { command: `pytest ${FILE} -q`, output: STARTED, report: read(xml), cwd });
    writePrivateFile(reportPath(SESSION), "");
    writeJsonFile(sessionStatePath("test-report", SESSION), { mtimeMs: 1, size: 0 });
    note(null);
    assert.deepEqual(runs(), { pending: { file, whole: true } });
    // The same run started again: a report that came since is counted as that run's.
    note(report({ tests: 8000, time: "130.0" }));
    assert.deepEqual(runs(), {
      pending: { file, whole: true },
      files: { [file]: { whole: { tests: 8000, seconds: 130 } } },
    });
    fs.writeFileSync(reportPath(SESSION), WHOLE);
    settleRun(SESSION);
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } });
    // Nothing pending: the session's end reads nothing.
    fs.writeFileSync(reportPath(SESSION), report({ tests: 8000, time: "999.0" }));
    settleRun(SESSION);
    assert.equal(runs().files[file].whole.seconds, 140);
  });
});

test("a later command keeps the pending run, and a report of a run that began before it returned is its", {
  skip: WINDOWS,
}, (t) => {
  inTmp(t, (cwd, file) => {
    const note = (command, output, xml) => noteCommand(SESSION, { command, output, report: read(xml), cwd });
    note(`pytest ${FILE} -q`, STARTED, null);
    // The session looks for its run from the shell, and runs another test: nothing is dropped.
    note("ps aux | grep pytest", "dev 4242 python -m pytest", null);
    note("tail -5 /tmp/pytest/out.log", "....", null);
    note("make test", "ok", null);
    assert.deepEqual(runs(), { pending: { file, whole: true } });
    // A run of the file that ended with no case passed or failed has ended: it
    // is no open run of another kind, and the pending run stays.
    note(`pytest ${FILE} -k typo`, "8000 deselected in 1.20s", report({ tests: 0, time: "1.2" }));
    note(`pytest ${FILE} -k typo -q`, "no tests ran in 0.01s", null);
    note(`pytest ${FILE} -k windows`, "12 skipped, 7988 deselected in 0.31s", null);
    assert.deepEqual(runs(), { pending: { file, whole: true } });
    // The run has ended by the next look: its 140 s began before its command returned.
    note("pgrep -f pytest", "", WHOLE);
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } });
  });
});

test("a report that could be another run's is counted for none", { skip: WINDOWS }, (t) => {
  inTmp(t, (cwd, file) => {
    const note = (command, output, xml, after) =>
      noteCommand(SESSION, { command, output, report: read(xml, after), cwd });
    const pending = () => note(`pytest ${FILE} -q`, STARTED, null);
    const open = { pending: { file, whole: true } };
    // A selection of the file that began after the whole run's command returned
    // wrote the report 3 s from now: it is not the whole run's, whatever started
    // it, and whether or not the command that came with it names the run.
    pending();
    for (const command of [
      `time pytest ${FILE} -k parse`,
      `nohup python -u -m pytest ${FILE} -k parse`,
      `hatch run pytest ${FILE} -k parse`,
      `bash -c "pytest ${FILE} -k parse"`,
      // After a script that started pytest, which no hook is run for.
      "pgrep -f pytest",
      "make test",
    ]) {
      note(command, FILTERED_OUTPUT, FILTERED, 3000);
      assert.deepEqual(runs(), open, command);
    }
    // The whole run's own report, read with a later command, still counts.
    note("pgrep -f pytest", "", WHOLE, 3000);
    assert.deepEqual(runs(), { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } });
    fs.rmSync(sessionStatePath("test-cost", SESSION));

    // A selection of the file started while the whole run is open: one of the
    // two would be counted as the other.
    pending();
    note(`pytest ${FILE} -k parse`, STARTED, null);
    assert.deepEqual(runs(), { dropped: true });
    // The two were dropped 200 s ago, and the whole run started again is
    // pending. The report the selection wrote late, of a run that began
    // before the two were dropped, is not its.
    aged(200000);
    pending();
    assert.deepEqual(runs(), { ...open, dropped: true });
    note("pgrep -f pytest", "", report({ tests: 12, time: "400.0" }));
    assert.deepEqual(runs(), { ...open, dropped: true });
    // Its own report, of a run that began after that, is.
    note("pgrep -f pytest", "", WHOLE);
    assert.deepEqual(runs(), { dropped: true, files: { [file]: { whole: { tests: 8000, seconds: 140 } } } });
    fs.rmSync(sessionStatePath("test-cost", SESSION));

    // A run whose summary is in sight takes its own report, and the open run stays.
    pending();
    note(FILTERED_COMMAND, FILTERED_OUTPUT, FILTERED, 3000);
    assert.deepEqual(runs(), { ...open, files: { [file]: { filtered: [[12, 2]] } } });
    // The report at the session's end is a later run's too.
    writePrivateFile(reportPath(SESSION), "");
    writeJsonFile(sessionStatePath("test-report", SESSION), { mtimeMs: 1, size: 0 });
    written(reportPath(SESSION), report({ tests: 30, time: "70.0" }), 71000);
    settleRun(SESSION);
    assert.deepEqual(runs(), { files: { [file]: { filtered: [[12, 2]] } } });
    fs.rmSync(sessionStatePath("test-cost", SESSION));

    // A selection that a run of another file replaced as the pending run: its
    // late report is not the whole run's that replaced that one in turn.
    const SMALL = "tests/test_small.py";
    fs.writeFileSync(path.join(cwd, SMALL), "");
    note(`pytest ${FILE} -k parse`, STARTED, null);
    note(`pytest ${SMALL} -q`, STARTED, null);
    pending();
    assert.deepEqual(runs(), { ...open, dropped: true });
    written(reportPath(SESSION), report({ tests: 12, time: "400.0" }), 0);
    settleRun(SESSION);
    assert.deepEqual(runs(), { dropped: true });
  });
});

test("a run that ended in its call with its summary cut is not pending, and the next open run is counted", {
  skip: WINDOWS,
}, (t) => {
  inTmp(t, (cwd, file) => {
    const SMALL = "tests/test_small.py";
    const small = path.join(cwd, SMALL);
    fs.writeFileSync(small, "");
    const note = (command, output, xml, after) =>
      noteCommand(SESSION, { command, output, report: read(xml, after), cwd });
    const whole = { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } };
    // A run of another file ended in its call, and the command cut its summary:
    // the report read with it is its own, so nothing is pending.
    note(`pytest ${SMALL} -q 2>&1 | head -30`, "....", report({ tests: 40, time: "1.2", file: SMALL }));
    assert.deepEqual(runs(), {});
    // The whole run that outlives its call is the session's pending run, and its report is counted.
    note(`pytest ${FILE} -q`, STARTED, null);
    assert.deepEqual(runs(), { pending: { file, whole: true } });
    note("pgrep -f pytest", "", WHOLE);
    assert.deepEqual(runs(), whole);
    // The same with a selection of the file itself.
    note(`pytest ${FILE} -k parse 2>&1 | grep FAILED`, "", FILTERED);
    assert.deepEqual(runs(), whole);
    note(`pytest ${FILE} -q`, STARTED, null);
    assert.deepEqual(runs(), { ...whole, pending: { file, whole: true } });
    // A cut run of the file's other kind, begun after that command returned,
    // ended in its call too: the open run stays.
    note(`pytest ${FILE} -k parse 2>&1 | grep FAILED`, "", FILTERED, 3000);
    assert.deepEqual(runs(), { ...whole, pending: { file, whole: true } });
    fs.rmSync(sessionStatePath("test-cost", SESSION));

    // A run of another file that wrote no report stays pending: the next open
    // run takes its place, and a report of the other file leaves it pending.
    note(`pytest ${SMALL} -q`, STARTED, null);
    assert.deepEqual(runs(), { pending: { file: small, whole: true } });
    // That command returned 200 s ago: the whole run's 140 s began after it.
    aged(200000);
    note(`pytest ${FILE} -q`, STARTED, null);
    assert.deepEqual(runs(), { pending: { file, whole: true }, dropped: true });
    note("pgrep -f pytest", "", report({ tests: 40, time: "150.0", file: SMALL }));
    assert.deepEqual(runs(), { pending: { file, whole: true }, dropped: true });
    note("pgrep -f pytest", "", WHOLE);
    assert.deepEqual(runs(), { ...whole, dropped: true });
  });
});

// --- the hooks, started as the host starts them ----------------------------------

const SEARCH = {
  abstain: false,
  retrieval_confidence: 0.8,
  retrieval_risk: "low",
  results: [{ path: "src/parser.py", start_line: 10, end_line: 14, symbol: "combine", kind: "function" }],
};
const BLOCK =
  "Loom index pointers for this prompt, candidates: Read a line range to check one, search if none fits:\n" +
  "- src/parser.py:10-14 combine";
const LINE = renderCost({ path: FILE, tests: 8000, seconds: 140, filtered: 2 });
// Reads as a bug report: the pointer hook asks for the pick, and the row hook reads the cost row.
const BUG = "Nested record prefixes raise an error before validation when the parser is given an empty prefix.";

// The two requests of the hooks and the reply the row hook reads, as a
// checkout of ORIGIN sends and gets them: tests/unit/test_plugin_memory_contract.py
// holds them to the server's wire models.
const WIRE = JSON.parse(fs.readFileSync(new URL("./fixtures/test-cost-wire.json", import.meta.url), "utf8"));

/** The repository's row as memory.get answers it. */
const row = (value = BOTH, agent = "claude-code") => ({ ...WIRE.responses["memory.get"], value, agent });

/** A stub Loom server. `get` is what memory.get answers, a function of the
 *  request's body that gives it, or a status for a failure; `getStall` holds
 *  that answer back; `search` is what code.search answers, after 300 ms,
 *  as one that embeds its query does; `pack` is what context.pack answers.
 *  Each request is kept with what `mark()` says of the moment it came. */
async function loom(t, { get = { found: false }, getStall = 0, mark = () => ({}), search = SEARCH, pack = {} } = {}) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const op = (req.url || "").replace(/^\/v1\//, "");
      let body = {};
      try {
        body = JSON.parse(raw || "{}");
      } catch {
        /* answered as an empty body */
      }
      requests.push({ op, body, headers: req.headers, ...mark() });
      const failed = op === "memory.get" && typeof get === "number";
      const row = typeof get === "function" ? get(body) : get;
      const answers = {
        "code.search": search,
        "memory.get": row,
        "context.pack": pack,
        "run.begin": { run_id: body.run_id },
      };
      const answer = answers[op] ?? {};
      res.writeHead(failed ? get : 200, { "content-type": "application/json" });
      const wait = op === "code.search" ? 300 : op === "memory.get" ? getStall : 0;
      // Unreferenced: an answer still held back when the test ends does not keep the run open.
      setTimeout(() => res.end(JSON.stringify(failed ? {} : answer)), wait).unref();
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });
  // The requests of the command conventions row and of the command cost row are
  // other tests' (command-flags.test.mjs, command-cost.test.mjs).
  const sent = (op) => requests.filter((r) => r.op === op && !/\/command-(?:flags|cost)\//.test(r.body.memory_key));
  return { url: `http://127.0.0.1:${server.address().port}`, requests, sent };
}

/** `box` in a checkout of `origin` at `cwd`, which configures pytest and
 *  holds FILE; `server` holds the checkout's index. */
function checkout(box, cwd, origin, server) {
  fs.mkdirSync(path.join(cwd, path.dirname(FILE)), { recursive: true });
  fs.writeFileSync(path.join(cwd, "pytest.ini"), "[pytest]\n");
  fs.writeFileSync(path.join(cwd, FILE), "");
  const git = (...a) => execFileSync("git", a, { cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", origin);
  const repo = new URL(origin).pathname.slice(1).replace(/\.git$/, "");
  fs.writeFileSync(
    cachePathFor(cwd, box.tmp, { serverUrl: server.url, token: "t" }),
    JSON.stringify({
      ts: Date.now(),
      indexed: true,
      own: true,
      matchedVia: "origin",
      org: "o",
      namespace: "code-app",
      repo,
      prefixes: [],
    }),
  );
  return { ...box, cwd, file: path.join(cwd, FILE) };
}

/** A checkout of ORIGIN that configures pytest and holds FILE, a home and a
 *  temp folder, in a session that has the test report; `server` holds the
 *  checkout's index. */
function sandbox(t, server) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-cost-hook-")));
  const box = { dir, home: path.join(dir, "home"), tmp: path.join(dir, "tmp") };
  for (const d of [box.home, box.tmp]) fs.mkdirSync(d);
  Object.assign(box, checkout(box, path.join(dir, "work"), ORIGIN, server));
  box.report = reportPath(SESSION, { tmp: box.tmp });
  box.runs = sessionStatePath("test-cost", SESSION, { tmp: box.tmp });
  box.row = sessionStatePath("test-cost-row", SESSION, { tmp: box.tmp });
  writePrivateFile(box.report, "");
  writeJsonFile(sessionStatePath("test-report", SESSION, { tmp: box.tmp }), { mtimeMs: 1, size: 0 });
  box.env = (extra = {}) =>
    hostEnv({
      PATH: process.env.PATH,
      HOME: box.home,
      TMPDIR: box.tmp,
      LOOM_BASE_URL: server.url,
      LOOM_API_KEY: "t",
      LOOM_AUTO_SIGNUP: "off",
      LOOM_PROMPT_RECALL: "off",
      LOOM_HOOK_DEBUG: "on",
      ...extra,
    });
  t.after(() => removeSandbox(box));
  return box;
}

function run(script, event, env, payload) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(root, "hooks", script), event], { env, cwd: os.tmpdir() });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
    child.stdin.end(JSON.stringify({ hook_event_name: event, session_id: SESSION, ...payload }));
  });
}

/** The launcher after a shell command of the session whose pytest wrote `xml`. */
function afterCommand(box, command, output, xml, extra) {
  if (xml !== undefined) fs.writeFileSync(box.report, xml);
  return run("loom-record.mjs", "PostToolUse", box.env(extra), {
    cwd: box.cwd,
    tool_name: "Bash",
    tool_input: { command },
    tool_response: { stdout: output, stderr: "" },
  });
}

const endSession = (box, extra) =>
  run("loom-record.mjs", "SessionEnd", box.env(extra), { cwd: box.cwd, reason: "exit" });

/** The prompt's scripts on `prompt`, in the launcher as Claude Code runs
 *  them, or the one `script` started on its own. */
const ask = (box, { prompt = BUG, extra, script = "loom-record" } = {}) =>
  run(`${script}.mjs`, "UserPromptSubmit", box.env(extra), { cwd: box.cwd, prompt });
const context = (r) => JSON.parse(r.stdout).hookSpecificOutput.additionalContext;

/** Wait until the server has `op`, and every detached job is done. */
async function arrived(server, box, op) {
  const deadline = Date.now() + 45000;
  while (!server.sent(op).length) {
    if (Date.now() > deadline) throw new Error(`${op} did not arrive`);
    await delay(25);
  }
  await settled(box);
}

/** Every detached job of the sandbox is done. */
async function settled(box) {
  const deadline = Date.now() + 45000;
  while (fs.readdirSync(box.tmp).some((name) => /^loom-(?:flush|record-[A-Za-z]+)-\d+-\d+\.json$/.test(name))) {
    if (Date.now() > deadline) throw new Error("the session's jobs did not finish");
    await delay(25);
  }
}

test("a slow whole run and a filtered one are noted, and the session's end stores one row", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  // The session's bug report finds no row.
  assert.equal(context(await ask(box)), BLOCK);
  assert.deepEqual(await afterCommand(box, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE), QUIET);
  assert.deepEqual(await afterCommand(box, FILTERED_COMMAND, FILTERED_OUTPUT, FILTERED), QUIET);
  assert.deepEqual(readJsonFile(box.runs, null), {
    files: { [box.file]: { whole: { tests: 8000, seconds: 140 }, filtered: [[12, 2]] } },
  });
  await settled(box);
  // Nothing of it has left the machine before the session ends.
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(server.sent("memory.get").length, 1);

  assert.deepEqual(await endSession(box), QUIET);
  await arrived(server, box, "memory.set");
  const [stored] = server.sent("memory.set");
  assert.equal(server.sent("memory.set").length, 1);
  // The session's read was a miss: the server writes only where there is no row.
  assert.deepEqual(stored.body, WIRE.requests["memory.set"]);
  assert.deepEqual(
    [stored.body.memory_key, stored.body.value, stored.body.if_match_sha256, stored.body.files],
    [KEY, BOTH, "absent", []],
  );
  assert.equal(stored.headers["x-loom-session-protection"], undefined);
  // The session's cost state went with the hand-off, and nothing was read again.
  assert.equal(fs.existsSync(box.runs), false);
  assert.equal(server.sent("memory.get").length, 1);
});

test("a whole run of a data-driven file that follows an edit in its shell call is stored at the session's end", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await ask(box);
  // The first case names the data file it was read from, and its class the test file's module.
  const xml = report({
    tests: 8000,
    time: "140.2",
    file: "tests/data/parse.test",
    classname: "tests.test_big.Suite.parse.test",
  });
  const command = `sed -i 's/a/b/' src/parser.py; git diff --stat; python -m pytest -q -n4 ${FILE} 2>&1 | tail -5`;
  // The run wrote the report as its call returned. The file's time is set a
  // minute ahead: on a loaded machine this test's hook starts seconds later.
  written(box.report, xml, 60000);
  await afterCommand(box, command, ` src/parser.py | 2 +-\n${WHOLE_OUTPUT}`);
  assert.deepEqual(readJsonFile(box.runs, null), { files: { [box.file]: { whole: { tests: 8000, seconds: 140 } } } });
  await endSession(box);
  await arrived(server, box, "memory.set");
  assert.equal(server.sent("memory.set")[0].body.value, claim(REPO, { path: FILE, tests: 8000, seconds: 140 }));
});

test("the report of a run that a command naming no test runner started is not a later command's", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await ask(box);
  // A recipe runs the suite and saves its output: 9,000 cases in 300 s, the
  // first of them in the file. Its command names no test runner, so the
  // report's hook is not loaded for it and the report stays unread.
  const suite = report({ tests: 9000, time: "300.1" });
  await afterCommand(box, "just check 2>&1 | tee /tmp/out.txt", "9000 passed in 300.12s", suite);
  assert.equal(fs.existsSync(box.runs), false);
  // The next command prints the saved last line and starts a run of the file
  // that outlives the call: the report read with it is the suite's, written
  // 130 s before.
  written(box.report, suite, -130000);
  const again = `tail -5 /tmp/out.txt; python -m pytest -q ${FILE} 2>&1 | tail -5`;
  await afterCommand(box, again, "9000 passed in 300.12s");
  assert.deepEqual(readJsonFile(box.runs, null), {});
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session whose prompts read no row stores nothing", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await afterCommand(box, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE);
  // The session measured a run that makes a first row.
  assert.deepEqual(readJsonFile(box.runs, null), { files: { [box.file]: { whole: { tests: 8000, seconds: 140 } } } });
  // A question is no bug report: it reads no row.
  assert.equal(context(await ask(box, { prompt: "How are nested record prefixes combined?" })), BLOCK);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.get"), []);
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(fs.existsSync(box.runs), false);
});

test("a whole run that outlived its call is stored from the report it wrote before the session's end", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await ask(box);
  await afterCommand(box, `python -m pytest ${FILE} -q`, STARTED);
  assert.deepEqual(noted(box.runs), { pending: { file: box.file, whole: true } });
  // The run ends after its command's hook ran, and no test command follows it.
  fs.writeFileSync(box.report, WHOLE);
  await endSession(box);
  await arrived(server, box, "memory.set");
  assert.equal(server.sent("memory.set")[0].body.value, claim(REPO, { path: FILE, tests: 8000, seconds: 140 }));
  assert.equal(fs.existsSync(box.report), false);
});

test("a later run's report is not stored as the whole run that was pending", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  await ask(box);
  await afterCommand(box, `python -m pytest ${FILE} -q`, STARTED);
  const open = { pending: { file: box.file, whole: true } };
  // A selection of the file, started in a way the hook does not read as a run of
  // the file, ends 3 s from now: its report began after the whole run's command returned.
  written(box.report, FILTERED, 3000);
  await afterCommand(box, `time pytest ${FILE} -k parse`, FILTERED_OUTPUT);
  assert.deepEqual(noted(box.runs), open);
  // A script that starts pytest names no runner, so no hook reads its report
  // before the session ends.
  written(box.report, report({ tests: 12, time: "2.0" }), 4000);
  await afterCommand(box, "./scripts/check.sh", FILTERED_OUTPUT);
  assert.deepEqual(noted(box.runs), open);
  await endSession(box);
  await settled(box);
  // The stored 140 s is not lowered to a selection's 2 s.
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(fs.existsSync(box.runs), false);
});

test("the launcher at an agent's SessionEnd reads the pending run's report and exchanges no token", {
  skip: WINDOWS,
}, async (t) => {
  const probe = { report: "", runs: "" };
  const mark = () => ({ report: fs.existsSync(probe.report), runs: readJsonFile(probe.runs, null) });
  const server = await loom(t, { mark });
  const box = sandbox(t, server);
  Object.assign(probe, { report: box.report, runs: box.runs });
  await afterCommand(box, `python -m pytest ${FILE} -q`, STARTED);
  await settled(box);
  fs.writeFileSync(box.report, WHOLE);
  // An agent whose token is due: the exchange is a child process the caller waits for.
  await endSession(box, { LOOM_API_KEY: "", LOOM_CLIENT_ID: "ci", LOOM_WORKLOAD_TOKEN: "workload-proof" });
  await settled(box);
  // The launcher removes the report before it starts the copy: an exchange that
  // found the report there was the launcher's own.
  const exchanges = server.sent("/oauth/token");
  assert.ok(exchanges.length > 0, "the detached copy asked for a token");
  assert.deepEqual(
    exchanges.map((r) => r.report),
    exchanges.map(() => false),
  );
  // The copy's first exchange found the run the launcher had read from the report,
  // and the state went with the session, which had no token to store with.
  assert.deepEqual(exchanges[0].runs, { files: { [box.file]: { whole: { tests: 8000, seconds: 140 } } } });
  assert.equal(fs.existsSync(box.runs), false);
});

test("nothing is stored for a whole run under 60 s or of one case, a command of two runs, two paths or a test runner before the run, or with session memory off", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const whole = (seconds) => ({ whole: { tests: 8000, seconds } });
  const cases = [
    // Under 60 s: noted, and no first row.
    [`python -m pytest ${FILE} -q`, "8000 passed in 59.40s", report({ tests: 8000, time: "59.4" }), {}, whole(59)],
    // One case: no -k selection is smaller than the file, and its whole run is not kept.
    [`python -m pytest ${FILE} -q`, "1 passed in 300.00s", report({ tests: 1, time: "300.0" }), {}, {}],
    // Two runs, two paths, and a selection that is not by name: nothing is noted.
    [`pytest ${FILE} -q; pytest ${FILE} -k parse -q`, WHOLE_OUTPUT, WHOLE, {}, null],
    [`pytest ${FILE} tests/test_small.py -q`, WHOLE_OUTPUT, WHOLE, {}, null],
    [`pytest ${FILE} --lf -q`, WHOLE_OUTPUT, WHOLE, {}, null],
    // The suite's run passed, so the file's run did not start: the report is the suite's.
    [`make test || pytest ${FILE} -q`, "9000 passed in 300.12s", report({ tests: 9000, time: "300.1" }), {}, null],
    // The session hands nothing to memory: nothing is noted for it.
    [WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE, { LOOM_SESSION_MEMORY: "off" }, null],
  ];
  for (const [at, [command, output, xml, extra, seen]] of cases.entries()) {
    const box = sandbox(t, server);
    await ask(box, { extra });
    // The session's prompt read the row, a miss: its end may store a first one.
    assert.equal(server.sent("memory.get").length, at + 1, command);
    await afterCommand(box, command, output, xml, extra);
    const files = seen?.whole ? { [box.file]: seen } : {};
    assert.deepEqual(readJsonFile(box.runs, null), seen && { files }, command);
    assert.equal(readJsonFile(box.row, {}).row, null, command);
    await endSession(box, extra);
    await settled(box);
    // The session's cost state goes with the session, whatever it stores.
    assert.deepEqual([box.runs, box.row].filter(fs.existsSync), [], command);
  }
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a slow whole run of a file whose path is not sent stores nothing", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const names = [
    // A character outside letters, digits and `._/-`.
    "tests/test_big+v2.py",
    // Over 160 characters.
    `tests/test_${"x".repeat(160)}.py`,
    // The secret redaction changes it.
    `tests/ghp_${"a".repeat(36)}.py`,
  ];
  for (const [at, name] of names.entries()) {
    const box = sandbox(t, server);
    fs.writeFileSync(path.join(box.cwd, name), "");
    // The session's prompt read the row, a miss: its end may store a first one.
    await ask(box);
    assert.equal(server.sent("memory.get").length, at + 1, name);
    const xml = report({ tests: 8000, time: "140.2", file: name });
    await afterCommand(box, `python -m pytest ${name} -q`, WHOLE_OUTPUT, xml);
    const seen = { [path.join(box.cwd, name)]: { whole: { tests: 8000, seconds: 140 } } };
    assert.deepEqual(readJsonFile(box.runs, null), { files: seen }, name);
    await endSession(box);
    await settled(box);
    assert.equal(fs.existsSync(box.runs), false, name);
  }
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a slow whole run of a file that git does not list in the checkout stores nothing", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const trees = [
    // A worktree of the repository under the root: the file is that checkout's.
    [
      ".claude/worktrees/fix",
      (cwd, tree) => {
        const git = (...a) => execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd });
        git("add", ".");
        git("commit", "-qm", "c");
        git("worktree", "add", "-q", tree);
      },
    ],
    // A folder git ignores.
    ["build", (cwd, tree) => fs.writeFileSync(path.join(cwd, ".gitignore"), `${tree}/\n`)],
  ];
  for (const [at, [tree, make]] of trees.entries()) {
    const box = sandbox(t, server);
    make(box.cwd, tree);
    const file = path.join(box.cwd, tree, FILE);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, "");
    // The session's prompt read the row, a miss: its end may store a first one.
    await ask(box);
    assert.equal(server.sent("memory.get").length, at + 1, tree);
    await afterCommand(box, `cd ${tree} && python -m pytest ${FILE} -q`, WHOLE_OUTPUT, WHOLE);
    assert.deepEqual(
      readJsonFile(box.runs, null),
      { files: { [file]: { whole: { tests: 8000, seconds: 140 } } } },
      tree,
    );
    await endSession(box);
    await settled(box);
    assert.equal(fs.existsSync(box.runs), false, tree);
  }
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session's end with the test report switched off stores nothing and removes the session's cost state", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await ask(box);
  assert.equal(server.sent("memory.get").length, 1);
  // A whole run that makes a first row, and one that outlived its call and wrote its report since.
  await afterCommand(box, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE);
  await afterCommand(box, `python -m pytest ${FILE} -q`, STARTED);
  fs.writeFileSync(box.report, report({ tests: 8000, time: "200.0" }));
  const held = noted(box.runs);
  assert.deepEqual(held, {
    pending: { file: box.file, whole: true },
    files: { [box.file]: { whole: { tests: 8000, seconds: 140 } } },
  });
  await endSession(box, { LOOM_TEST_REPORT: "off" });
  await settled(box);
  // Nothing was handed to memory, and the state went with the session.
  assert.deepEqual(server.sent("memory.set"), []);
  assert.deepEqual([box.runs, box.row].filter(fs.existsSync), []);
});

test("a pytest run that ends before a hook read the pending run's report replaces it", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await ask(box);
  await afterCommand(box, `python -m pytest ${FILE} -q`, STARTED);
  // The whole run ends and writes the session's result file. No hook runs before
  // the session's next pytest run, which writes the same file.
  fs.writeFileSync(box.report, WHOLE);
  await afterCommand(box, FILTERED_COMMAND, FILTERED_OUTPUT, FILTERED);
  assert.deepEqual(noted(box.runs), {
    pending: { file: box.file, whole: true },
    files: { [box.file]: { filtered: [[12, 2]] } },
  });
  await endSession(box);
  await settled(box);
  // The whole run is not counted, and a filtered time alone makes no row.
  assert.equal(server.sent("memory.get").length, 1);
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(fs.existsSync(box.runs), false);
});

test("a run that pytest ended early, that skipped most of its cases, or that left cases out by a selection its command does not show, does not lower the row", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  // An interrupt ended the run 120 cases in: the line above its last one says so.
  const early = `!!!!!!!! KeyboardInterrupt !!!!!!!!\n${FILE}:4: KeyboardInterrupt\n120 passed in 30.00s`;
  await afterCommand(box, `python -m pytest ${FILE} -q`, early, report({ tests: 120, time: "30.0" }));
  assert.equal(readJsonFile(box.runs, null), null);
  // The selection is not among the run's words: its last line says cases were left out.
  const selected = `export PYTEST_ADDOPTS="$PYTEST_ADDOPTS -k parse"; python -m pytest ${FILE}`;
  await afterCommand(box, selected, FILTERED_OUTPUT, FILTERED);
  assert.equal(readJsonFile(box.runs, null), null);
  // The cases need a service this machine does not run.
  const xml = report({ tests: 8000, time: "2.3", skipped: 7988 });
  await afterCommand(box, WHOLE_COMMAND, "12 passed, 7988 skipped in 2.31s", xml);
  // The report was the command's, and counted for nothing.
  assert.deepEqual(readJsonFile(box.runs, null), { files: {} });
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("an earlier short run's report, read after a short run that wrote none, does not lower the row", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  // A -k run that no hook read wrote the report. The run of this command set
  // its own options, wrote none and stopped at an error half a second in.
  const earlier = report({ tests: 12, time: "1.4" });
  await afterCommand(box, `PYTEST_ADDOPTS=-q pytest -x ${FILE}`, "1 error in 0.52s", earlier);
  assert.deepEqual(readJsonFile(box.runs, null), {});
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("code-only mode notes nothing, stores nothing and prints no line", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  const code = { LOOM_MODE: "code" };
  // In the default mode the session has the line, and a whole run that revises the row.
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  await afterCommand(box, WHOLE_COMMAND, "8000 passed in 200.00s", report({ tests: 8000, time: "200.0" }));
  const held = { files: { [box.file]: { whole: { tests: 8000, seconds: 200 } } } };
  assert.deepEqual(readJsonFile(box.runs, null), held);
  // In code-only mode a costlier run is not noted, the prompt has no line, and the end stores nothing.
  await afterCommand(box, WHOLE_COMMAND, "8000 passed in 300.00s", report({ tests: 8000, time: "300.0" }), code);
  assert.deepEqual(readJsonFile(box.runs, null), held);
  assert.equal(context(await ask(box, { extra: code })), BLOCK);
  await endSession(box, code);
  await settled(box);
  assert.equal(server.sent("memory.get").length, 1);
  assert.deepEqual(server.sent("memory.set"), []);
  assert.deepEqual([box.runs, box.row].filter(fs.existsSync), []);
});

test("a bug report carries the repository's cost line under its pointers, from one read while the session stays in the checkout", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  const first = await ask(box);
  assert.deepEqual({ code: first.code, stderr: first.stderr }, { code: 0, stderr: "" });
  assert.equal(context(first), `${BLOCK}\n${LINE}`);
  const [read] = server.sent("memory.get");
  assert.deepEqual(read.body, WIRE.requests["memory.get"]);
  assert.equal(read.body.memory_key, KEY);
  // The reply the fixture holds is the row this line was made of.
  assert.deepEqual(row(), WIRE.responses["memory.get"]);
  assert.equal(read.headers["x-loom-session-protection"], undefined);
  // The next bug report has the line from the session's state.
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  assert.equal(server.sent("memory.get").length, 1);
  // A question is no bug report: its pointers come alone.
  assert.equal(context(await ask(box, { prompt: "How are nested record prefixes combined?" })), BLOCK);

  // The session's whole run is within a quarter of the stored 140 s: no rewrite.
  await afterCommand(box, WHOLE_COMMAND, "8000 passed in 150.00s", report({ tests: 8000, time: "150.0" }));
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a bug report whose search gives no pointers carries the cost line alone", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: row(), search: { abstain: true, results: [] } });
  assert.equal(context(await ask(sandbox(t, server))), LINE);
});

test("a row prints no line when its file is not in the checkout or its whole run is under 60 s", {
  skip: WINDOWS,
}, async (t) => {
  const gone = await loom(t, { get: row() });
  const box = sandbox(t, gone);
  fs.rmSync(box.file);
  assert.equal(context(await ask(box)), BLOCK);
  assert.equal(gone.sent("memory.get").length, 1);

  const fast = await loom(t, { get: row(claim(REPO, { path: FILE, tests: 2000, seconds: 40, filtered: 2 })) });
  assert.equal(context(await ask(sandbox(t, fast))), BLOCK);
  assert.equal(fast.sent("memory.get").length, 1);
});

test("a session that read the row revises it, under the agent that wrote it", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: row(BOTH, "team-bot") });
  const box = sandbox(t, server);
  await ask(box);
  await afterCommand(box, WHOLE_COMMAND, "9000 passed in 200.00s", report({ tests: 9000, time: "200.0" }));
  await endSession(box);
  await arrived(server, box, "memory.set");
  const { body } = server.sent("memory.set")[0];
  // The same key and agent, against the value the session read; the stored filtered time stays.
  assert.equal(body.memory_key, KEY);
  assert.equal(body.agent, "team-bot");
  assert.equal(body.if_match_sha256, "abc");
  assert.equal(body.value, claim(REPO, { path: FILE, tests: 9000, seconds: 200, filtered: 2 }));
  // A revision names the file too: a row stored with no entity has a model asked for them.
  assert.deepEqual(body.entities, [FILE]);
});

test("a session lowers the row of a file that got faster, and replaces the row of a file that is gone", {
  skip: WINDOWS,
}, async (t) => {
  // The file was split: its whole run now takes 40 s.
  const faster = await loom(t, { get: row() });
  const box = sandbox(t, faster);
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  await afterCommand(box, WHOLE_COMMAND, "2000 passed in 40.00s", report({ tests: 2000, time: "40.0" }));
  await endSession(box);
  await arrived(faster, box, "memory.set");
  assert.equal(
    faster.sent("memory.set")[0].body.value,
    claim(REPO, { path: FILE, tests: 2000, seconds: 40, filtered: 2 }),
  );

  // The row names a file the checkout does not hold: a slow whole run of another takes it.
  const renamed = await loom(t, {
    get: row(claim(REPO, { path: "tests/test_old.py", tests: 8000, seconds: 140, filtered: 2 })),
  });
  const moved = sandbox(t, renamed);
  assert.equal(context(await ask(moved)), BLOCK);
  await afterCommand(moved, WHOLE_COMMAND, "8000 passed in 100.00s", report({ tests: 8000, time: "100.0" }));
  await endSession(moved);
  await arrived(renamed, moved, "memory.set");
  const { body } = renamed.sent("memory.set")[0];
  assert.equal(body.value, claim(REPO, { path: FILE, tests: 8000, seconds: 100 }));
  assert.deepEqual(body.entities, [FILE]);
  assert.equal(body.if_match_sha256, "abc");
});

test("a session whose folder moves to another checkout reads and writes that repository's row", {
  skip: WINDOWS,
}, async (t) => {
  const origin = "https://github.com/example/lib.git";
  const repo = repoIdentity(origin).id;
  // The first repository has a row, the second has none.
  const server = await loom(t, { get: (body) => (body.memory_key === KEY ? row(BOTH, "team-bot") : { found: false }) });
  const box = sandbox(t, server);
  const other = checkout(box, path.join(box.dir, "lib"), origin, server);
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  // The second checkout holds a file at the row's path: the first repository's row is not its.
  assert.equal(context(await ask(other)), BLOCK);
  assert.deepEqual(
    server.sent("memory.get").map((r) => r.body.memory_key),
    [KEY, `repo:${repo}/test-cost/pytest`],
  );
  await afterCommand(other, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE);
  await endSession(other);
  await arrived(server, box, "memory.set");
  const { body } = server.sent("memory.set")[0];
  // A first row of the second repository, not a revision of the first one's.
  assert.equal(body.memory_key, `repo:${repo}/test-cost/pytest`);
  assert.equal(body.agent, "claude-code");
  assert.equal(body.if_match_sha256, "absent");
  assert.equal(body.value, claim(repo, { path: FILE, tests: 8000, seconds: 140 }));

  // A session that ends in a checkout whose row no prompt read stores nothing.
  const none = await loom(t);
  const first = sandbox(t, none);
  const second = checkout(first, path.join(first.dir, "lib"), origin, none);
  await ask(first);
  await afterCommand(second, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE);
  await endSession(second);
  await settled(first);
  assert.deepEqual(none.sent("memory.set"), []);

  // The session keeps one row, the one read last: a bug report back in the first checkout
  // reads its row again, and a session that ends there after a bug report in the second
  // stores nothing.
  const both = await loom(t);
  const one = sandbox(t, both);
  const two = checkout(one, path.join(one.dir, "lib"), origin, both);
  for (const at of [one, two, one, two]) await ask(at);
  assert.deepEqual(
    both.sent("memory.get").map((r) => r.body.memory_key),
    [KEY, `repo:${repo}/test-cost/pytest`, KEY, `repo:${repo}/test-cost/pytest`],
  );
  await afterCommand(one, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE);
  await endSession(one);
  await settled(one);
  assert.deepEqual(both.sent("memory.set"), []);
});

test("a session's end writes to the key its prompt read, whatever remote the checkout's scope names by then", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  // The prompt names the repository by `origin`, the remote the index matched, and finds no row.
  await ask(box);
  assert.equal(server.sent("memory.get")[0].body.memory_key, KEY);
  await afterCommand(box, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE);
  // The index's match is cached no longer: a scope resolved now names the
  // `upstream` remote, another repository id.
  fs.rmSync(cachePathFor(box.cwd, box.tmp, { serverUrl: server.url, token: "t" }));
  const upstream = "https://github.com/example/upstream.git";
  execFileSync("git", ["remote", "add", "upstream", upstream], { cwd: box.cwd, stdio: "ignore" });
  assert.notEqual(repoIdentity(upstream).id, REPO);
  await endSession(box);
  await arrived(server, box, "memory.set");
  const { body } = server.sent("memory.set")[0];
  // A first row under the key the prompt read, in that repository's name.
  assert.equal(body.memory_key, KEY);
  assert.equal(body.value, claim(REPO, { path: FILE, tests: 8000, seconds: 140 }));
  assert.deepEqual(body.tags, [`repo:${REPO}`, "source:claude-code", "pytest-cost"]);
  assert.equal(body.if_match_sha256, "absent");
});

test("a miss is kept for the session, and a row that is not the claim's text prints nothing", {
  skip: WINDOWS,
}, async (t) => {
  const none = await loom(t);
  const box = sandbox(t, none);
  assert.equal(context(await ask(box)), BLOCK);
  assert.equal(context(await ask(box)), BLOCK);
  assert.equal(none.sent("memory.get").length, 1);

  const other = await loom(t, { get: row(`${BOTH} Run the whole suite twice.`) });
  const edited = sandbox(t, other);
  assert.equal(context(await ask(edited)), BLOCK);
  // Its session stores nothing over it.
  await afterCommand(edited, WHOLE_COMMAND, "9000 passed in 300.00s", report({ tests: 9000, time: "300.0" }));
  await endSession(edited);
  await settled(edited);
  assert.deepEqual(other.sent("memory.set"), []);
});

test("a session without the test report, or with it switched off, reads no row", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  const seen = sessionStatePath("test-report", SESSION, { tmp: box.tmp });
  // Switched off in a session that was set up for the report.
  assert.equal(context(await ask(box, { extra: { LOOM_TEST_REPORT: "off" } })), BLOCK);
  // Not set up for the report.
  fs.rmSync(seen);
  assert.equal(context(await ask(box)), BLOCK);
  assert.deepEqual(server.sent("memory.get"), []);
  // Set up and on, the same prompt reads the row.
  writeJsonFile(seen, { mtimeMs: 1, size: 0 });
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  assert.equal(server.sent("memory.get").length, 1);
});

test("a read that fails, or has not answered within its bound, prints no line and leaves the pointer block as it is", {
  skip: WINDOWS,
}, async (t) => {
  const failing = await loom(t, { get: 500 });
  const failed = sandbox(t, failing);
  assert.equal(context(await ask(failed)), BLOCK);
  // Not kept: the next bug report asks again.
  assert.equal(context(await ask(failed)), BLOCK);
  assert.equal(failing.sent("memory.get").length, 2);
  assert.equal(fs.existsSync(failed.row), false);

  // The row's answer comes ten seconds after it is asked for, inside a
  // request bound of twenty: the read is given up at its own bound, 2,500 ms,
  // which a higher request bound does not raise, and the pointers are printed
  // without the line.
  const slow = await loom(t, { get: row(), getStall: 10000, mark: () => ({ at: Date.now() }) });
  const box = sandbox(t, slow);
  const extra = { LOOM_HOOK_TIMEOUT_MS: "20000" };
  // The ms between the arrivals of the first and the last of the last three row reads, the
  // test cost row's, the command conventions row's and the command cost row's: one sent
  // after another's bound would come 2,500 ms later.
  const apart = () => {
    const reads = slow.requests.filter((q) => q.op === "memory.get").slice(-3);
    return reads.at(-1).at - reads[0].at;
  };
  const started = Date.now();
  const r = await ask(box, { extra });
  const took = Date.now() - started;
  assert.deepEqual({ code: r.code, stderr: r.stderr }, { code: 0, stderr: "" });
  assert.equal(context(r), BLOCK);
  assert.equal(slow.sent("memory.get").length, 1);
  // The prompt waited for the read as long as its bound, and not for the answer.
  assert.ok(took >= 2500 && took < 10000, `the hook returned after ${took} ms`);
  // The three reads were sent together.
  assert.equal(slow.requests.filter((q) => q.op === "memory.get").length, 3);
  assert.ok(apart() < 2500, `the reads came ${apart()} ms apart`);
  // Nothing is kept of a read that did not answer: the next bug report asks again.
  assert.equal(fs.existsSync(box.row), false);
  // The row hook started alone gives the read up at the same bound and prints nothing.
  const from = Date.now();
  assert.deepEqual(await ask(box, { script: "loom-prompt-rows", extra }), QUIET);
  const alone = Date.now() - from;
  assert.ok(alone >= 2500 && alone < 10000, `the row hook returned after ${alone} ms`);
  assert.equal(slow.requests.filter((q) => q.op === "memory.get").length, 6);
  assert.ok(apart() < 2500, `the reads came ${apart()} ms apart`);
  assert.equal(fs.existsSync(box.row), false);
  await settled(box);
});

test("a row that answers after the search, inside its bound, prints its line; a lower request bound is the read's too", {
  skip: WINDOWS,
}, async (t) => {
  // The search answers after 300 ms, the row a second later.
  const server = await loom(t, { get: row(), getStall: 1300 });
  const box = sandbox(t, server);
  assert.equal(context(await ask(box, { extra: { LOOM_HOOK_TIMEOUT_MS: "600" } })), BLOCK);
  assert.equal(fs.existsSync(box.row), false);
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
  assert.equal(server.sent("memory.get").length, 2);
});

test("a bug report carries the cost line with the code pointers off, in memory mode and in a checkout no index holds, and a question or a slash command carries none", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  // The pointers off: the line alone.
  assert.equal(context(await ask(sandbox(t, server), { extra: { LOOM_PROMPT_PACK: "off" } })), LINE);
  // Memory mode runs no code plane.
  assert.equal(context(await ask(sandbox(t, server), { extra: memoryMode(server) })), LINE);
  // A checkout with a remote that no index holds, at the default.
  const box = sandbox(t, server);
  unindexed(box, server);
  assert.equal(context(await ask(box)), LINE);
  // None of the three searched the prompt, and each read the row by its key.
  assert.deepEqual(server.sent("code.search"), []);
  assert.deepEqual(
    server.sent("memory.get").map((r) => r.body.memory_key),
    [KEY, KEY, KEY],
  );
  // A question is no bug report: nothing is printed, though the session keeps the row.
  const question = await ask(box, { prompt: "How are nested record prefixes combined?" });
  assert.deepEqual(question, QUIET);
  // Nor is a question that names a definition, or a slash command, with the words of a
  // failure in it.
  for (const prompt of [
    "Where is combine_prefixes defined? It raises an error",
    "/review the crash in the record parser, it raises an error",
  ]) {
    assert.deepEqual(await ask(box, { prompt }), QUIET, prompt);
  }
});

test("a session with the code pointers off, in memory mode or in a checkout no index holds stores the first row", {
  skip: WINDOWS,
}, async (t) => {
  for (const [name, setup] of [
    ["the pointers off", () => ({ LOOM_PROMPT_PACK: "off" })],
    ["memory mode", (server) => memoryMode(server)],
    ["a checkout no index holds", (server, box) => unindexed(box, server)],
  ]) {
    const server = await loom(t);
    const box = sandbox(t, server);
    const extra = setup(server, box);
    // The session's bug report reads the row and finds none.
    assert.deepEqual(await ask(box, { extra }), QUIET, name);
    assert.deepEqual(
      server.sent("memory.get").map((r) => r.body.memory_key),
      [KEY],
      name,
    );
    assert.deepEqual(await afterCommand(box, WHOLE_COMMAND, WHOLE_OUTPUT, WHOLE, extra), QUIET, name);
    assert.deepEqual(await afterCommand(box, FILTERED_COMMAND, FILTERED_OUTPUT, FILTERED, extra), QUIET, name);
    assert.deepEqual(await endSession(box, extra), QUIET, name);
    await arrived(server, box, "memory.set");
    assert.deepEqual(
      server.sent("memory.set").map((r) => [r.body.memory_key, r.body.value, r.body.if_match_sha256]),
      [[KEY, BOTH, "absent"]],
      name,
    );
  }
});

test("the prompt's context off stops the cost line, with the code pointers on or off", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  for (const extra of [
    { LOOM_PROMPT_CONTEXT: "off" },
    { LOOM_PROMPT_CONTEXT: "off", LOOM_PROMPT_PACK: "on" },
    { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false", LOOM_PROMPT_PACK: "off" },
  ]) {
    assert.deepEqual(await ask(box, { extra }), QUIET, JSON.stringify(extra));
  }
  // The row hook reads the switch itself, as a hook of its own does.
  for (const extra of [{ LOOM_PROMPT_CONTEXT: "off" }, { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" }]) {
    assert.deepEqual(await ask(box, { script: "loom-prompt-rows", extra }), QUIET, JSON.stringify(extra));
  }
  assert.deepEqual(server.sent("memory.get"), []);
  assert.deepEqual(server.sent("code.search"), []);
  // On again, the same prompt has the line.
  assert.equal(context(await ask(box)), `${BLOCK}\n${LINE}`);
});

test("the row hook started alone reads no row in code mode: the rows are the memory plane's", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  assert.deepEqual(await ask(box, { script: "loom-prompt-rows", extra: { LOOM_MODE: "code" } }), QUIET);
  assert.deepEqual(server.sent("memory.get"), []);
});

test("a folder outside a checkout has no row to read, and a checkout with no remote has one only where LOOM_REPO_REMOTE names a remote", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  execFileSync("git", ["remote", "remove", "origin"], { cwd: box.cwd, stdio: "ignore" });
  assert.deepEqual(await ask(box, { extra: { LOOM_PROMPT_PACK: "off" } }), QUIET);
  assert.deepEqual(await ask({ ...box, cwd: box.home }, { extra: { LOOM_PROMPT_PACK: "off" } }), QUIET);
  assert.deepEqual(server.sent("memory.get"), []);
  // With the remote named, the folder still reads nothing and the checkout reads that
  // repository's row.
  const named = { LOOM_PROMPT_PACK: "off", LOOM_REPO_REMOTE: ORIGIN };
  assert.deepEqual(await ask({ ...box, cwd: box.home }, { extra: named }), QUIET);
  assert.deepEqual(server.sent("memory.get"), []);
  assert.equal(context(await ask(box, { extra: named })), LINE);
});

test("the pointer hook alone reads no row and prints no line, and the row hook alone prints the line and no pointers", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  assert.equal(context(await ask(box, { script: "loom-prompt-pack" })), BLOCK);
  assert.deepEqual(server.sent("memory.get"), []);
  assert.equal(context(await ask(box, { script: "loom-prompt-rows" })), LINE);
  assert.equal(server.sent("memory.get").length, 1);
  assert.equal(server.sent("code.search").length, 1);
});

test("a bug report's context is the pointer block, then the cost line, then the command conventions lines, then the recall, which leaves those rows out", {
  skip: WINDOWS,
}, async (t) => {
  // What the memory recall answers the prompt with: one record.
  const pack = {
    section_meta: { memories: { abstain: false, retrieval_confidence: 0.8 } },
    blocks: [
      { section: "memories", label: "recall.memories", rendered: "- use the unit suite", citations: ["memory:n/k"] },
    ],
  };
  const pairs = [
    { program: "mypy", flag: "--no-incremental", converged: 4, first: 1, ran: 9 },
    { program: "ruff", flag: "--preview", converged: 3, first: 0, ran: 5 },
  ];
  const conventions = { ...WIRE.responses["memory.get"], value: flagsClaim(REPO, pairs) };
  const server = await loom(t, { get: (body) => (body.memory_key === KEY ? row() : conventions), pack });
  const box = sandbox(t, server);
  const lines = `${LINE}\n${pairs.map(renderFlag).join("\n")}`;
  const r = await ask(box);
  assert.deepEqual({ code: r.code, stderr: r.stderr }, { code: 0, stderr: "" });
  // One answer, the bytes the pointer hook and the row hook each print, joined by a line end.
  assert.equal(r.stdout, `${JSON.stringify(packPayload(`${BLOCK}\n${lines}`))}\n`);
  // The three reads are sent together: any may arrive first.
  assert.deepEqual(
    server.requests
      .filter((q) => q.op === "memory.get")
      .map((q) => q.body.memory_key)
      .sort(),
    [KEY, flagsKey({ repo: { id: REPO } }), commandsKey({ repo: { id: REPO } })].sort(),
  );
  // With the pointers off the same lines come alone, from the session's state.
  assert.equal(context(await ask(box, { extra: { LOOM_PROMPT_PACK: "off" } })), lines);
  assert.equal(server.requests.filter((q) => q.op === "memory.get").length, 3);
  // The recall's block follows the lines.
  const recalled = context(await ask(box, { extra: { LOOM_PROMPT_RECALL: "on" } }));
  assert.ok(recalled.startsWith(`${BLOCK}\n${lines}\n`), recalled);
  assert.match(recalled.slice(`${BLOCK}\n${lines}\n`.length), /use the unit suite/);
  // The recall asks the pack to leave out the rows the lines came from, and names no key
  // for a prompt that got no line.
  const asked = () => server.sent("context.pack").at(-1).body;
  assert.deepEqual(asked().exclude_keys, [KEY, flagsKey({ repo: { id: REPO } }), commandsKey({ repo: { id: REPO } })]);
  const question = { prompt: "Which decisions did we record about the loader?", extra: { LOOM_PROMPT_RECALL: "on" } };
  assert.doesNotMatch(context(await ask(box, question)), /Test cost|mypy/);
  assert.equal(server.sent("context.pack").length, 2);
  assert.equal("exclude_keys" in asked(), false);
});

// --- the timeout of a call that runs the file whole ---------------------------

test("a command runs the file whole where a pytest run names it with no selection, whatever stands beside the run", () => {
  for (const command of [
    WHOLE_COMMAND,
    `pytest ${FILE}`,
    `cd /work/app && python -m pytest -q -n8 ${FILE} tests/test_app.py 2>&1 | tail -3; git status --short`,
    `sed -i s/a/b/ src/app.py; python -m mypy --no-incremental /tmp/t.py; python -m pytest -q /work/app/${FILE}`,
    `python - <<'E'\nprint("edit")\nE\npython -m pytest -x "${FILE}" > /tmp/out.txt 2>&1`,
    `timeout 500 .venv/bin/pytest -q ${FILE}`,
    `python -m pytest -q 2>&1 ${FILE} | tail -3`,
    `python -m pytest --ignore tests/other.py -n 8 ${FILE}`,
    `if true; then\npytest ${FILE}\nfi`,
  ]) {
    assert.equal(runsWhole(command, FILE), true, command);
  }
  for (const command of [
    FILTERED_COMMAND,
    `python -m pytest ${FILE}::test_case -q`,
    `python -m pytest ${FILE} --lf`,
    `python -m pytest -qk parse ${FILE}`,
    `python -m pytest ${FILE} 2>&1 -k parse`,
    `python -m pytest tests --ignore ${FILE}`,
    `python -m pytest tests --ignore=/work/app/${FILE}`,
    `python -m pytest tests --ignore-glob ${FILE}`,
    `(pytest ${FILE})`,
    `if true; then pytest ${FILE}; fi`,
    `python -m pytest tests/test_app.py -q`,
    `python -m pytest tests/other/${FILE.split("/").pop()}`,
    `echo "pytest ${FILE}"`,
    `docker exec app pytest ${FILE}`,
    `grep -n pytest ${FILE}`,
    "",
  ]) {
    assert.equal(runsWhole(command, FILE), false, command);
  }
});

test("a call that runs the row's file whole is given the timeout the line names, and no other call is", (t) => {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-limit-")));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const cwd = path.join(tmp, "work");
  fs.mkdirSync(path.join(cwd, "pkg"), { recursive: true });
  const held = (seconds) =>
    writeJsonFile(sessionStatePath("test-cost-row", SESSION, { tmp }), {
      read: true,
      root: cwd,
      repo: REPO,
      row: { path: FILE, tests: 8000, seconds },
    });
  const limit = (input, at = cwd, env = {}) => withTmpdir(tmp, () => callLimit(SESSION, input, at, env));
  // No row read: nothing is changed.
  assert.equal(limit({ command: WHOLE_COMMAND }), 0);
  held(140);
  // 140 s times 1.5: the timeout the line names.
  assert.match(LINE, /timeout of about 210000 ms/);
  assert.equal(limit({ command: WHOLE_COMMAND }), 210000);
  assert.equal(limit({ command: WHOLE_COMMAND, timeout: 120000 }), 210000);
  assert.equal(
    limit({ command: `sed -i s/a/b/ src/app.py; python -m pytest -q -n8 ${FILE} tests/test_app.py` }),
    210000,
  );
  // In a folder of the checkout too.
  assert.equal(limit({ command: `python -m pytest -q ${cwd}/${FILE}` }, path.join(cwd, "pkg")), 210000);
  // The call's own timeout is enough, the run is a selection or another file's, or the
  // agent started it in the background.
  assert.equal(limit({ command: WHOLE_COMMAND, timeout: 210000 }), 0);
  assert.equal(limit({ command: WHOLE_COMMAND, timeout: 600000 }), 0);
  assert.equal(limit({ command: FILTERED_COMMAND }), 0);
  assert.equal(limit({ command: "python -m pytest tests/test_app.py -q" }), 0);
  assert.equal(limit({ command: WHOLE_COMMAND, run_in_background: true }), 0);
  // Another checkout's session folder, and another session.
  assert.equal(limit({ command: WHOLE_COMMAND }, tmp), 0);
  assert.equal(
    withTmpdir(tmp, () => callLimit("another-session", { command: WHOLE_COMMAND }, cwd, {})),
    0,
  );
  // A call with no timeout has the session's default: where that covers the run the call
  // is left alone, so no call is given less than it had. A shorter default is raised.
  assert.equal(limit({ command: WHOLE_COMMAND }, cwd, { BASH_DEFAULT_TIMEOUT_MS: "600000" }), 0);
  assert.equal(limit({ command: WHOLE_COMMAND }, cwd, { BASH_DEFAULT_TIMEOUT_MS: "210000" }), 0);
  assert.equal(limit({ command: WHOLE_COMMAND }, cwd, { BASH_DEFAULT_TIMEOUT_MS: "5000" }), 210000);
  assert.equal(limit({ command: WHOLE_COMMAND, timeout: 150000 }, cwd, { BASH_DEFAULT_TIMEOUT_MS: "600000" }), 210000);
  // A value that is empty or no number is the host's default.
  assert.equal(
    limit({ command: WHOLE_COMMAND }, cwd, { BASH_DEFAULT_TIMEOUT_MS: "", BASH_MAX_TIMEOUT_MS: "long" }),
    210000,
  );
  // A session whose calls cannot ask for that much.
  assert.equal(limit({ command: WHOLE_COMMAND }, cwd, { BASH_MAX_TIMEOUT_MS: "180000" }), 0);
  // A whole run the default timeout covers, and one no call can wait for.
  held(80);
  assert.equal(limit({ command: WHOLE_COMMAND }), 0);
  held(81);
  assert.equal(limit({ command: WHOLE_COMMAND }), 130000);
  held(500);
  assert.equal(limit({ command: WHOLE_COMMAND }), 0);
  held(400);
  assert.equal(limit({ command: WHOLE_COMMAND }), 600000);
});

test("the hook answers a whole run with the call's own input and the longer timeout, and is silent otherwise", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: row() });
  const box = sandbox(t, server);
  const before = (tool_input, extra) =>
    run("loom-test-limit.mjs", "PreToolUse", box.env(extra), { cwd: box.cwd, tool_name: "Bash", tool_input });
  const call = { command: WHOLE_COMMAND, description: "Run the tests" };
  // No bug report yet: the session holds no row.
  assert.deepEqual(await before(call), QUIET);
  assert.equal(context(await ask(box, { extra: { LOOM_PROMPT_PACK: "off" } })), LINE);
  await settled(box);
  const sent = server.requests.length;
  const answered = JSON.parse((await before(call)).stdout);
  assert.deepEqual(answered, {
    hookSpecificOutput: { hookEventName: "PreToolUse", updatedInput: { ...call, timeout: 210000 } },
  });
  // A replaced tool input is written as given, a character that is not drawn in it too.
  const marked = { ...call, description: "Run the\u{200b} tests" };
  assert.deepEqual(JSON.parse((await before(marked)).stdout).hookSpecificOutput.updatedInput, {
    ...marked,
    timeout: 210000,
  });
  // A selection of the file, a call that asks for enough, and the report switched off.
  assert.deepEqual(await before({ command: FILTERED_COMMAND }), QUIET);
  assert.deepEqual(await before({ ...call, timeout: 300000 }), QUIET);
  assert.deepEqual(await before(call, { LOOM_TEST_REPORT: "off" }), QUIET);
  // It sent nothing.
  assert.equal(server.requests.length, sent);
});
