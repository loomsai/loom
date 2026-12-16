// The test report: the option the SessionStart hook adds to the session's
// shell, the digest of the result file pytest writes through it, and the hook
// that adds the digest to a test command's result.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { assertMode, hostEnv } from "./host-env.mjs";
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { runIdEnvLine } from "../lib/session-env.mjs";
import { waitedScripts } from "../hooks/loom-record.mjs";
import {
  digest,
  envLine,
  rejectsOption,
  reportPath,
  shownAlready,
  testReportOn,
  wantsReport,
} from "../lib/test-report.mjs";
import {
  STALE_STATE_MS,
  sessionStatePath,
  sweepStaleStateFiles,
  writeJsonFile,
  writePrivateFile,
} from "../lib/tmp-state.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const WINDOWS = process.platform === "win32";

/** A folder removed after the test, as the file system names it. */
function folder(t, prefix = "loom-test-report-") {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** A checkout that configures pytest, with `files` (path: text) in it. */
function checkout(t, files = { "pytest.ini": "[pytest]\n" }) {
  const dir = folder(t);
  for (const [name, text] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(dir, name)), { recursive: true });
    fs.writeFileSync(path.join(dir, name), text);
  }
  return dir;
}

const esc = (s) =>
  String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/\n/g, "&#10;");

/** One `<testcase>` as pytest writes it in the family the line sets
 *  (`xunit1`, which names the test's file and line): `fail` is {message,
 *  text, kind}. */
function testcase(classname, name, fail) {
  const file = `${classname.replace(/\./g, "/")}.py`;
  const open = `<testcase classname="${esc(classname)}" name="${esc(name)}" file="${esc(file)}" line="3" time="0.001"`;
  if (!fail) return `${open} />`;
  const kind = fail.kind || "failure";
  const text = String(fail.text || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
  return `${open}><${kind} message="${esc(fail.message)}">${text}</${kind}></testcase>`;
}

/** A result file of `cases`, with pytest's totals. */
function report(cases, { tests, failures, errors = 0, skipped = 0 }) {
  return (
    `<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest" ` +
    `errors="${errors}" failures="${failures}" skipped="${skipped}" tests="${tests}" time="0.5" ` +
    `timestamp="2000-01-01T00:00:00" hostname="h">${cases.join("")}</testsuite></testsuites>`
  );
}

const ZARR = (na) => `ValueError: Zarr data type resolution from StringDType(na_object=${na}) failed.`;
const ONE_FAILED = report(
  [
    testcase("tests.test_app", "test_ok"),
    testcase("tests.test_app", "test_bad", {
      message: "assert 1 == 2",
      text: "def test_bad():\n>       assert 1 == 2\nE       assert 1 == 2\n\ntests/test_app.py:5: AssertionError",
    }),
  ],
  { tests: 2, failures: 1 },
);

test("the report is a private file of the session, and the line adds its option where that file can be written", () => {
  const file = reportPath("session-1", { tmp: "/tmp" });
  assert.equal(path.dirname(file), path.normalize("/tmp"));
  assert.match(path.basename(file), /^loom-pytest-report-[0-9a-f]{12}\.xml$/);
  assert.equal(reportPath("session-1", { tmp: "/tmp" }), file);
  assert.notEqual(reportPath("session-2", { tmp: "/tmp" }), file);
  // `junit_family=xunit1`: with a result file in pytest's default family the
  // `record_property` fixture warns, and a test that takes it fails where
  // warnings are errors.
  assert.equal(
    envLine("/tmp/r.xml"),
    'if [ -w "/tmp/r.xml" ] && [ -O "/tmp/r.xml" ] && [ ! -L "/tmp/r.xml" ]; then export PYTEST_ADDOPTS="${PYTEST_ADDOPTS:+$PYTEST_ADDOPTS }--junitxml=/tmp/r.xml -o junit_family=xunit1"; fi  # loom test report',
  );
});

test("the switch is LOOM_TEST_REPORT, else the test_report option, else on", () => {
  assert.equal(testReportOn({}), true);
  assert.equal(testReportOn({ LOOM_TEST_REPORT: "off" }), false);
  assert.equal(testReportOn({ CLAUDE_PLUGIN_OPTION_TEST_REPORT: "false" }), false);
  // The variable outranks the option.
  assert.equal(testReportOn({ CLAUDE_PLUGIN_OPTION_TEST_REPORT: "false", LOOM_TEST_REPORT: "on" }), true);
  assert.equal(testReportOn({ CLAUDE_PLUGIN_OPTION_TEST_REPORT: "true", LOOM_TEST_REPORT: "off" }), false);
});

test("a report is wanted in a checkout that configures pytest, and nowhere the option could not be added", (t) => {
  const file = "/tmp/loom-pytest-report-0123456789ab.xml";
  const env = { CLAUDE_ENV_FILE: "/tmp/env.sh" };
  const wants = (dir, more = {}) => wantsReport({ root: dir, env, platform: "linux", file, ...more });
  const configured = checkout(t);
  assert.equal(wants(configured), true);
  // pytest's settings in the tests folder, or a conftest.py alone, configure it too.
  assert.equal(wants(checkout(t, { "tests/conftest.py": "" })), true);
  assert.equal(wants(checkout(t, { "pyproject.toml": "[tool.pytest.ini_options]\nminversion = '7'\n" })), true);
  assert.equal(wants(configured, { env: { ...env, LOOM_TEST_REPORT: "off" } }), false);
  assert.equal(wants(configured, { env: { ...env, CLAUDE_PLUGIN_OPTION_TEST_REPORT: "false" } }), false);
  assert.equal(wants(configured, { platform: "win32" }), false);
  assert.equal(wants(configured, { env: {} }), false);
  assert.equal(wants(checkout(t, { "README.md": "no tests\n" })), false);
  // The project writes a result file of its own, or turned the plugin that writes one off.
  assert.equal(wants(checkout(t, { "pytest.ini": "[pytest]\naddopts = -q --junitxml=x\n" })), false);
  assert.equal(wants(checkout(t, { "pytest.ini": "[pytest]\naddopts = --junit-xml x\n" })), false);
  assert.equal(wants(checkout(t, { "pytest.ini": "[pytest]\naddopts = -p no:junitxml\n" })), false);
  assert.equal(
    wants(checkout(t, { "pytest.ini": "[pytest]\n", "tests/pytest.ini": "[pytest]\naddopts = --junitxml=x\n" })),
    false,
  );
  assert.equal(wants(configured, { env: { ...env, PYTEST_ADDOPTS: "-x --junitxml=mine.xml" } }), false);
  // Other options of the session's own stay, and the line adds to them.
  assert.equal(wants(configured, { env: { ...env, PYTEST_ADDOPTS: "-x" } }), true);
  // A path the line would have to quote.
  assert.equal(wants(configured, { file: "/tmp/with space/loom-pytest-report-0123456789ab.xml" }), false);
  assert.equal(wants(configured, { file: "/tmp/$HOME/r.xml" }), false);
});

test("failures with one reason are one group, with its count and first test, within the limit", () => {
  const cases = [];
  for (let i = 0; i < 8; i++) cases.push(testcase("pkg.tests.TestZarr", `test_ok[${i}]`));
  for (let i = 0; i < 16; i++) {
    const na = i % 2 ? "None" : "''";
    cases.push(
      testcase("pkg.tests.TestZarr", `test_roundtrip_nulls[${i}]`, {
        message: ZARR(na),
        text: `>       resolve(x)\n\ntests/test_z.py:9: \n_ _ _\n>   raise ValueError()\nE   ${ZARR(na)}\n\npkg/zarr.py:412: ValueError`,
      }),
    );
  }
  const text = digest(report(cases, { tests: 24, failures: 16 }));
  assert.equal(
    text,
    [
      "Loom test report, the session's last pytest run: 16 failed, 8 passed.",
      `- 8x ${ZARR("''")}`,
      "  first: pkg.tests.TestZarr::test_roundtrip_nulls[0]",
      `- 8x ${ZARR("None")}`,
      "  first: pkg.tests.TestZarr::test_roundtrip_nulls[1]",
    ].join("\n"),
  );
  assert.ok(text.length <= 700);
});

test("groups are ordered by count, three at most, and the rest are counted", () => {
  const cases = [];
  const fail = (name, message) => cases.push(testcase("t.test_m", name, { message, text: "" }));
  fail("test_a", "KeyError: 'a'");
  for (let i = 0; i < 3; i++) fail(`test_b[${i}]`, "TypeError: b");
  for (let i = 0; i < 2; i++) fail(`test_c[${i}]`, "OSError: c");
  fail("test_d", "IndexError: d");
  fail("test_e", "ZeroDivisionError: e");
  const text = digest(report(cases, { tests: 8, failures: 8 }));
  assert.deepEqual(text.split("\n"), [
    "Loom test report, the session's last pytest run: 8 failed.",
    "- 3x TypeError: b",
    "  first: t.test_m::test_b[0]",
    "- 2x OSError: c",
    "  first: t.test_m::test_c[0]",
    "- 1x KeyError: 'a'",
    "  first: t.test_m::test_a",
    "and 2 more distinct failures",
  ]);
  // Long reasons and ids are cut, and the whole stays within the limit.
  const long = [];
  for (let i = 0; i < 5; i++) {
    long.push(
      testcase("t.test_long", `test_${i}[${"p".repeat(400)}]`, { message: `E${i}: ${"m".repeat(900)}`, text: "" }),
    );
  }
  const cut = digest(report(long, { tests: 5, failures: 5 }));
  assert.ok(cut.length <= 700, `${cut.length} characters`);
  assert.match(cut, /^- 1x E0: m{195}…$/m);
  assert.match(cut, /\nand \d more distinct failures$/);
  assert.ok(digest(report(long, { tests: 5, failures: 5 }), { max: 300 }).length <= 300);
});

test("one failure has no count, and a message of several lines is one line", () => {
  const message =
    'AssertionError: Wrong message(s) raised for "unnecessary_lambda.py":\n\nUnexpected in testdata:\n' +
    "  90: mixed-line-endings (times 1)\n  92: redefined-outer-name (times 1)";
  const xml = report(
    [
      testcase("tests.test_functional", "test_ok"),
      testcase("tests.test_functional", "test_functional[unnecessary_lambda]", { message, text: "" }),
    ],
    { tests: 2, failures: 1 },
  );
  // The entities of an attribute: quotes and line ends.
  assert.match(xml, /&quot;unnecessary_lambda.py&quot;:&#10;&#10;Unexpected/);
  assert.equal(
    digest(xml),
    [
      "Loom test report, the session's last pytest run: 1 failed, 1 passed.",
      '- AssertionError: Wrong message(s) raised for "unnecessary_lambda.py": Unexpected in testdata: 90: mixed-line-endings (times 1); 92: redefined-outer-name (times 1)',
      "  first: tests.test_functional::test_functional[unnecessary_lambda]",
    ].join("\n"),
  );
});

test("a collection error and a set-up error are groups: the cause of the first, the message of the second", () => {
  const collection = {
    kind: "error",
    message: "collection failure",
    text:
      "ImportError while importing test module '/work/tests/test_collect.py'.\nHint: make sure your test modules/packages have valid Python names.\n" +
      "Traceback:\ntests/test_collect.py:1: in <module>\n    import nope\nE   ModuleNotFoundError: No module named 'nope'",
  };
  const setup = { kind: "error", message: 'failed on setup with "RuntimeError: fixture <broke> & died"', text: "" };
  const xml = report(
    [
      testcase("", "tests.test_collect", collection),
      testcase("tests.test_core", "test_ok"),
      testcase("tests.test_core", "test_setup", setup),
      testcase("tests.test_core", "test_skipped", null).replace(" />", '><skipped message="why" /></testcase>'),
    ],
    { tests: 4, failures: 0, errors: 2, skipped: 1 },
  );
  assert.deepEqual(digest(xml).split("\n"), [
    "Loom test report, the session's last pytest run: 1 passed, 1 skipped, 2 errors.",
    "- 1x error at collection: ModuleNotFoundError: No module named 'nope'",
    "  first: tests.test_collect",
    '- 1x failed on setup with "RuntimeError: fixture <broke> & died"',
    "  first: tests.test_core::test_setup",
  ]);
  // With no cause line, the first line of the error's text.
  const bare = { kind: "error", message: "collection failure", text: "SyntaxError in conftest\nmore" };
  assert.match(
    digest(report([testcase("", "tests.test_x", bare)], { tests: 1, failures: 0, errors: 1 })),
    /^- error at collection: SyntaxError in conftest$/m,
  );
});

test("a passing run, a cut-off file and text that is no result file give no digest", () => {
  const passed = report([testcase("t", "test_a"), testcase("t", "test_b")], { tests: 2, failures: 0 });
  assert.equal(digest(passed), "");
  for (const cut of [10, 150, ONE_FAILED.length - 60, ONE_FAILED.length - 25, ONE_FAILED.length - 5]) {
    assert.equal(digest(ONE_FAILED.slice(0, cut)), "", `cut at ${cut}`);
  }
  for (const other of ["", "not xml", "<html><body>1 failed</body></html>", null, undefined, 7, {}]) {
    assert.equal(digest(other), "");
  }
  assert.notEqual(digest(ONE_FAILED), "");
});

test("the scan's time is in proportion to the file's size, whatever a test wrote into it", () => {
  const timed = (xml) => {
    const from = process.cpuUsage();
    digest(xml);
    const used = process.cpuUsage(from);
    return (used.user + used.system) / 1000;
  };
  const size = 2 * 1024 * 1024;
  const fill = (unit) => unit.repeat(Math.ceil(size / unit.length)).slice(0, size);
  const whole = (body) => `<testsuite tests="1" failures="1">${body}</testsuite>`;
  // Tags that never end, quotes that never close, elements with no failure in them,
  // and names and character references as long as the file.
  for (const body of [
    fill("<testcase "),
    fill('<testcase name="'),
    fill("<testcase a='"),
    fill("<testcase><skipped/></testcase>"),
    fill("<testcase><failure "),
    fill("<testsuite "),
    `<testcase ${"a".repeat(size)}><failure message="m">x</failure></testcase>`,
    `<testcase name="t"><failure ${"a ".repeat(size / 2)}>x</failure></testcase>`,
    `<testcase name="t"><failure message="${"&#x41".repeat(size / 5)}">x</failure></testcase>`,
  ]) {
    const ms = timed(whole(body));
    assert.ok(ms < 2000, `${body.slice(0, 24)}: ${Math.round(ms)} ms`);
  }
});

test("entities are decoded, and a character reference that names no character is left as written", () => {
  const message = 'assert \'<a href="x">\' == "it\'s & more"\nnext';
  const xml = report([testcase("t", "test_e", { message, text: "" })], { tests: 1, failures: 1 }).replace(
    "next",
    "&#x41;&#66;&apos;&#1114112;",
  );
  assert.match(xml, /&lt;a href=&quot;x&quot;&gt;.*&amp; more&quot;&#10;&#x41;/);
  assert.match(digest(xml), /^- assert '<a href="x">' == "it's & more"; AB'&#1114112;$/m);
});

test("a failure names where it was raised only for a file of the checkout", (t) => {
  const dir = checkout(t, {
    "pytest.ini": "[pytest]\n",
    "pkg/core.py": "x = 1\n",
    "tests/test_core.py": "y = 1\n",
    ".venv/lib/python3/site-packages/dep/mod.py": "z = 1\n",
  });
  const fail = (name, message, text) => testcase("tests.test_core", name, { message, text });
  const inPkg =
    "tests/test_core.py:11: \n_ _ _\n>   raise ValueError()\nE   ValueError: a\n\npkg/core.py:3: ValueError";
  const inDep = `tests/test_core.py:16: \n_ _ _\nE   KeyError: b\n\n.venv/lib/python3/site-packages/dep/mod.py:7: KeyError`;
  const outside = "/usr/lib/python3/json/decoder.py:355: JSONDecodeError";
  const xml = report(
    [
      fail("test_a", "ValueError: a", inPkg),
      fail("test_b", "KeyError: b", inDep),
      fail("test_c", "JSONDecodeError: c", outside),
    ],
    { tests: 3, failures: 3 },
  );
  assert.deepEqual(digest(xml, { root: dir }).split("\n"), [
    "Loom test report, the session's last pytest run: 3 failed.",
    "- 1x ValueError: a",
    "  first: tests.test_core::test_a",
    "  raised in pkg/core.py:3",
    // The last frame is a dependency's: the last one in the checkout is the test's.
    "- 1x KeyError: b",
    "  first: tests.test_core::test_b",
    "  raised in tests/test_core.py:16",
    "- 1x JSONDecodeError: c",
    "  first: tests.test_core::test_c",
  ]);
  // pytest names a path from the folder it ran in.
  const sub = fail("test_a", "ValueError: a", "core.py:3: ValueError");
  assert.match(
    digest(report([sub], { tests: 1, failures: 1 }), { root: dir, cwd: path.join(dir, "pkg") }),
    /\n {2}raised in pkg\/core\.py:3$/,
  );
  // A place two groups share is named once, and with no checkout none is.
  const twice = report([fail("test_a", "ValueError: a", inPkg), fail("test_d", "ValueError: d", inPkg)], {
    tests: 2,
    failures: 2,
  });
  assert.equal(digest(twice, { root: dir }).match(/raised in/g).length, 1);
  assert.doesNotMatch(digest(xml), /raised in/);
});

test("what the digest shows is redacted before it is cut", () => {
  const secret = "ghp_" + "a1B2".repeat(9);
  const xml = report(
    [testcase("t", `test_s[${secret}]`, { message: `ValueError: token ${secret} refused`, text: "" })],
    {
      tests: 1,
      failures: 1,
    },
  );
  assert.ok(digest(xml).includes(secret));
  const redacted = digest(xml, { redact: (s) => s.split(secret).join("[redacted]") });
  assert.ok(!redacted.includes(secret));
  assert.match(redacted, /ValueError: token \[redacted\] refused/);
});

test("output that names a failure's reason needs no digest", () => {
  assert.equal(shownAlready("1 failed, 1 passed in 0.5s"), false);
  assert.equal(shownAlready("FAILED tests/test_a.py::test_a\n1 failed in 0.5s"), false);
  assert.equal(shownAlready("ERROR tests/test_collect.py\n1 error in 0.1s"), false);
  assert.equal(shownAlready(">       assert 1 == 2\nE       assert 1 == 2\n\n1 failed in 0.5s"), true);
  assert.equal(shownAlready("E   ValueError: x"), true);
  assert.equal(shownAlready("FAILED tests/test_a.py::test_a - assert 1 == 2\n1 failed in 0.5s"), true);
  assert.equal(shownAlready("ERROR tests/test_a.py::test_s - RuntimeError: died\n1 error in 0.5s"), true);
  // pytest cuts a summary line's message to the terminal's width, 80 columns in a pipe: a cut reason is not shown.
  const cut = "FAILED tests/test_core.py::test_refund - ValueError: quantity must not be neg...";
  assert.equal(shownAlready(`${cut}\n1 failed, 1 passed in 0.02s`), false);
  assert.equal(shownAlready(`FAILED tests/test_a.py::test_a - assert 1 == 2\n${cut}\n2 failed in 0.02s`), false);
  assert.equal(shownAlready(`E   ValueError: x\n${cut}\n1 failed in 0.02s`), true);
  assert.equal(shownAlready(""), false);
  assert.equal(shownAlready(undefined), false);
});

test("a pytest refuses the option where its output says so about the session's report, or its command turns the plugin off", () => {
  const file = "/tmp/loom-pytest-report-0123456789ab.xml";
  const refused = `__main__.py: error: unrecognized arguments: --junitxml=${file}\n  inifile: None`;
  assert.equal(rejectsOption("pytest -q", refused, file), true);
  assert.equal(rejectsOption("pytest -q", `error: unrecognized arguments: --cov --junitxml=${file}`, file), true);
  // Another file's option is the command's own.
  assert.equal(rejectsOption("pytest -q", "error: unrecognized arguments: --junitxml=mine.xml", file), false);
  assert.equal(rejectsOption("pytest -q", "1 failed in 0.1s", file), false);
  // The refusal's text ends in a blank line, so a cut output shows none of it: the command tells.
  for (const command of [
    "pytest -p no:junitxml -q 2>&1 | tail -1",
    "python -m pytest -pno:junitxml tests >/dev/null 2>&1",
    'pytest -p "no:junitxml" -q | tail -1',
    'PYTEST_ADDOPTS="-p no:junitxml" pytest -q | tail -1',
  ]) {
    assert.equal(rejectsOption(command, "", file), true, command);
  }
  // A command that only mentions the plugin's name turns nothing off.
  for (const command of [
    "pytest -p no:junitxmlish -q | tail -1",
    'pytest tests -q 2>&1 | grep -v "no:junitxml" | tail -3',
    'git grep -n "no:junitxml"; pytest -q | tail -1',
    'pytest -q -k "no:junitxml" | tail -1',
  ]) {
    assert.equal(rejectsOption(command, "", file), false, command);
  }
});

// --- the hooks, started as the host starts them ----------------------------

const SESSION = "report-session-1";
const COMMAND = "python -m pytest tests -q 2>&1 | tail -3";

function sandbox(t) {
  const dir = folder(t, "loom-test-report-hook-");
  const box = { home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of [box.home, box.tmp, box.cwd]) fs.mkdirSync(d);
  fs.writeFileSync(path.join(box.cwd, "pytest.ini"), "[pytest]\n");
  box.report = reportPath(SESSION, { tmp: box.tmp });
  box.state = sessionStatePath("test-report", SESSION, { tmp: box.tmp });
  return box;
}

function env(box, extra = {}) {
  return hostEnv({
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    // Nothing answers there: the report needs no server.
    LOOM_BASE_URL: "http://127.0.0.1:9",
    LOOM_AUTO_SIGNUP: "off",
    LOOM_HOOK_DEBUG: "on",
    ...extra,
  });
}

function run(script, args, hookEnv, payload) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(root, "hooks", script), ...args], {
      env: hookEnv,
      cwd: os.tmpdir(),
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
    child.stdin.end(JSON.stringify(payload));
  });
}

/** The launcher after a shell command of the session, as the host runs it. */
function afterCommand(box, { output = "1 failed, 1 passed in 0.58s", command = COMMAND, extra = {} } = {}) {
  return run("loom-record.mjs", ["PostToolUse"], env(box, extra), {
    hook_event_name: "PostToolUse",
    session_id: SESSION,
    cwd: box.cwd,
    tool_name: "Bash",
    tool_input: { command },
    tool_response: { stdout: output, stderr: "" },
  });
}

/** The session's report as the SessionStart hook leaves it, then `xml` as a run writes it. */
function written(box, xml) {
  writePrivateFile(box.report, "");
  writeJsonFile(box.state, { mtimeMs: 1, size: 0 });
  if (xml !== undefined) fs.writeFileSync(box.report, xml);
}

const context = (r) => JSON.parse(r.stdout).hookSpecificOutput.additionalContext;
const ONE_FAILED_DIGEST = [
  "Loom test report, the session's last pytest run: 1 failed, 1 passed.",
  "- assert 1 == 2",
  "  first: tests.test_app::test_bad",
].join("\n");

test("after a test command whose output was cut, the hook adds the report's digest once", {
  skip: WINDOWS,
}, async (t) => {
  const box = sandbox(t);
  written(box, ONE_FAILED);
  const first = await afterCommand(box);
  assert.deepEqual({ code: first.code, stderr: first.stderr }, { code: 0, stderr: "" });
  assert.equal(JSON.parse(first.stdout).hookSpecificOutput.hookEventName, "PostToolUse");
  assert.equal(context(first), ONE_FAILED_DIGEST);
  // The same report again: this command ran no pytest.
  assert.deepEqual(await afterCommand(box), { code: 0, stdout: "", stderr: "" });
  // A later run's report is new.
  fs.writeFileSync(box.report, ONE_FAILED.replace("assert 1 == 2", "assert 1 == 3"));
  assert.match(context(await afterCommand(box)), /^- assert 1 == 3$/m);
});

test("an invalid MCP endpoint adds no option and no digest: the hooks stop before the report", {
  skip: WINDOWS,
}, async (t) => {
  const box = sandbox(t);
  const envFile = path.join(box.tmp, "session-env.sh");
  fs.writeFileSync(envFile, "export OTHER=1\n");
  // An origin, not the complete endpoint, under Claude Code's plugin.
  const invalid = { CLAUDE_PLUGIN_ROOT: root, CLAUDE_PLUGIN_OPTION_SERVER_URL: "http://127.0.0.1:9" };
  const start = await startSession(box, { CLAUDE_ENV_FILE: envFile, ...invalid });
  assert.deepEqual([start.code, start.stderr], [0, ""]);
  assert.equal(fs.readFileSync(envFile, "utf8"), "export OTHER=1\n");
  assert.equal(fs.existsSync(box.report), false);
  // A report left from a valid start gets no digest either.
  written(box, ONE_FAILED);
  assert.deepEqual(await afterCommand(box, { extra: invalid }), { code: 0, stdout: "", stderr: "" });
});

test("the hook names a file of the checkout where the failure was raised", { skip: WINDOWS }, async (t) => {
  const box = sandbox(t);
  fs.mkdirSync(path.join(box.cwd, "tests"));
  fs.writeFileSync(path.join(box.cwd, "tests", "test_app.py"), "\n");
  written(box, ONE_FAILED);
  assert.equal(context(await afterCommand(box)), `${ONE_FAILED_DIGEST}\n  raised in tests/test_app.py:5`);
});

test("the hook adds nothing where the output names the reason, the run passed or the switch is off", {
  skip: WINDOWS,
}, async (t) => {
  const quiet = { code: 0, stdout: "", stderr: "" };
  const shown = sandbox(t);
  written(shown, ONE_FAILED);
  assert.deepEqual(await afterCommand(shown, { output: "E       assert 1 == 2\n1 failed, 1 passed in 0.58s" }), quiet);
  // That report was this command's: the next command, which ran no pytest, gets nothing either.
  assert.deepEqual(await afterCommand(shown), quiet);

  const passed = sandbox(t);
  written(passed, report([testcase("t", "test_a")], { tests: 1, failures: 0 }));
  assert.deepEqual(await afterCommand(passed, { output: "1 passed in 0.10s" }), quiet);

  for (const off of [{ LOOM_TEST_REPORT: "off" }, { CLAUDE_PLUGIN_OPTION_TEST_REPORT: "false" }]) {
    const box = sandbox(t);
    written(box, ONE_FAILED);
    assert.deepEqual(await afterCommand(box, { extra: off }), quiet);
  }

  // A session whose start added no option has no report to read.
  const unarmed = sandbox(t);
  fs.writeFileSync(unarmed.report, ONE_FAILED);
  assert.deepEqual(await afterCommand(unarmed), quiet);

  // A report over the read bound, and one that is not this user's regular file.
  const big = sandbox(t);
  written(big, ONE_FAILED.replace("</testsuite>", `<!--${"x".repeat(2 * 1024 * 1024)}--></testsuite>`));
  assert.deepEqual(await afterCommand(big), quiet);
  const linked = sandbox(t);
  written(linked);
  fs.rmSync(linked.report);
  fs.writeFileSync(path.join(linked.tmp, "elsewhere.xml"), ONE_FAILED);
  fs.symlinkSync(path.join(linked.tmp, "elsewhere.xml"), linked.report);
  assert.deepEqual(await afterCommand(linked), quiet);
});

test("the digest the hook prints is redacted", { skip: WINDOWS }, async (t) => {
  const box = sandbox(t);
  const secret = "ghp_" + "a1B2".repeat(9);
  written(box, ONE_FAILED.replace("assert 1 == 2", `ValueError: token ${secret} refused`));
  const r = await afterCommand(box);
  assert.ok(!r.stdout.includes(secret));
  assert.match(context(r), /^- ValueError: token \[redacted\] refused$/m);
});

const REFUSED =
  "Loom: this command's pytest does not accept the report option Loom added (`--junitxml`), and a run that got it ended with `unrecognized arguments`. The option is removed for the rest of this session: run the command again if it ended that way.";

test("a pytest that refuses the option loses it for the rest of the session, and the session is told once", {
  skip: WINDOWS,
}, async (t) => {
  const quiet = { code: 0, stdout: "", stderr: "" };
  const box = sandbox(t);
  const envFile = path.join(box.tmp, "session-env.sh");
  assert.deepEqual(await startSession(box, { CLAUDE_ENV_FILE: envFile }), quiet);
  const output = `ERROR: usage: __main__.py [options]\n__main__.py: error: unrecognized arguments: --junitxml=${box.report}\n  inifile: None`;
  const r = await afterCommand(box, { output });
  assert.equal(context(r), REFUSED);
  // The line adds the option only where the report can be written: the file is gone.
  assert.equal(fs.existsSync(box.report), false);
  assert.deepEqual(await afterCommand(box, { output }), quiet);
  // A compaction starts the hook again, and so does a resume after the session's end: neither brings the file back.
  assert.deepEqual(await startSession(box, { CLAUDE_ENV_FILE: envFile }, { source: "compact" }), quiet);
  assert.equal(fs.existsSync(box.report), false);
  await run("loom-record.mjs", ["SessionEnd"], env(box), {
    hook_event_name: "SessionEnd",
    session_id: SESSION,
    cwd: box.cwd,
    reason: "exit",
  });
  assert.deepEqual(await startSession(box, { CLAUDE_ENV_FILE: envFile }, { source: "resume" }), quiet);
  assert.equal(fs.existsSync(box.report), false);
  assert.deepEqual(loomLines(envFile), [envLine(box.report)]);
  assert.deepEqual(await afterCommand(box, { output }), quiet);
});

test("a refusal whose text the command cut is seen in the command", { skip: WINDOWS }, async (t) => {
  // pytest ends the refusal with a blank line: `tail -1` shows nothing, `tail -2` its `rootdir:` line.
  for (const [tail, output] of [
    ["tail -1", ""],
    ["tail -2", "  rootdir: /work\n"],
  ]) {
    const box = sandbox(t);
    written(box);
    const command = `python -m pytest -p no:junitxml tests -q 2>&1 | ${tail}`;
    assert.equal(context(await afterCommand(box, { output, command })), REFUSED, tail);
    assert.equal(fs.existsSync(box.report), false, tail);
    assert.deepEqual(await afterCommand(box, { output, command }), { code: 0, stdout: "", stderr: "" }, tail);
  }
});

test("a refusal that a wrapper's output shows is read after a command that starts no test runner", {
  skip: WINDOWS,
}, async (t) => {
  const quiet = { code: 0, stdout: "", stderr: "" };
  const box = sandbox(t);
  written(box);
  const output = `python -m pytest: error: unrecognized arguments: --junitxml=${box.report}\n  inifile: None`;
  // Without the refusal in its output the command loads no script and ends nothing.
  assert.deepEqual(await afterCommand(box, { command: "just test", output: "error: recipe failed" }), quiet);
  assert.equal(fs.existsSync(box.report), true);
  assert.equal(context(await afterCommand(box, { command: "just test", output })), REFUSED);
  assert.equal(fs.existsSync(box.report), false);
  assert.deepEqual(await afterCommand(box, { command: "just test", output }), quiet);
});

/** The launcher after a shell command of the session that exited non-zero. */
function afterFailedCommand(box, error, command = "python -m pytest tests -q") {
  return run("loom-record.mjs", ["PostToolUseFailure"], env(box), {
    hook_event_name: "PostToolUseFailure",
    session_id: SESSION,
    cwd: box.cwd,
    tool_name: "Bash",
    tool_input: { command },
    error,
  });
}

test("a test command that exits non-zero has its report read, so no later command gets its digest", {
  skip: WINDOWS,
}, async (t) => {
  const quiet = { code: 0, stdout: "", stderr: "" };
  // Its whole output is in the error text: the reason is shown, and the report is seen.
  const shown = sandbox(t);
  written(shown, ONE_FAILED);
  const whole = "Exit code 1\n>       assert 1 == 2\nE       assert 1 == 2\n1 failed, 1 passed in 0.58s";
  assert.deepEqual(await afterFailedCommand(shown, whole), quiet);
  // A later command of another runner wrote no report: the earlier run's failure is not its own.
  assert.deepEqual(
    await afterCommand(shown, { command: "python -m unittest tests.test_app 2>&1 | tail -1", output: "OK" }),
    quiet,
  );

  // A failed command whose output was cut gets the digest, as its event's answer.
  const cut = sandbox(t);
  written(cut, ONE_FAILED);
  const r = await afterFailedCommand(cut, "Exit code 1\n1 failed, 1 passed in 0.58s", `${COMMAND}; exit 1`);
  assert.deepEqual({ code: r.code, stderr: r.stderr }, { code: 0, stderr: "" });
  assert.equal(JSON.parse(r.stdout).hookSpecificOutput.hookEventName, "PostToolUseFailure");
  assert.equal(context(r), ONE_FAILED_DIGEST);
  assert.deepEqual(await afterCommand(cut), quiet);
});

test("the launcher loads the report's script for a command that starts a test runner, in every mode", () => {
  const after = (command, mode, more = {}, event = "PostToolUse") =>
    waitedScripts(event, { tool_name: "Bash", tool_input: { command } }, { LOOM_MODE: mode, ...more });
  for (const mode of ["both", "memory", "code"]) {
    // After a command that exited non-zero it is the one script loaded.
    assert.deepEqual(after("pytest -q tests", mode, {}, "PostToolUseFailure"), ["loom-test-report"], mode);
    assert.deepEqual(after("git status", mode, {}, "PostToolUseFailure"), [], mode);
    assert.deepEqual(after(COMMAND, mode, { LOOM_TEST_REPORT: "off" }, "PostToolUseFailure"), [], mode);
    assert.ok(after(COMMAND, mode).includes("loom-test-report"), mode);
    assert.ok(after("uv run pytest -q -k lambda 2>&1 | tail -5", mode).includes("loom-test-report"), mode);
    for (const other of [
      "git status",
      "cat tests/test_app.py | head",
      "sed -i s/1/2/ src/app.py",
      "pip install pytest",
    ]) {
      assert.ok(!after(other, mode).includes("loom-test-report"), `${mode}: ${other}`);
    }
    assert.ok(!after(COMMAND, mode, { LOOM_TEST_REPORT: "off" }).includes("loom-test-report"), mode);
    assert.ok(!after(COMMAND, mode, { CLAUDE_PLUGIN_OPTION_TEST_REPORT: "false" }).includes("loom-test-report"), mode);
  }
  // A command that starts no runner loads it only where its output shows the refusal of the session's option.
  const refusal = (file) => `error: unrecognized arguments: --junitxml=${file}`;
  const shown = (text, event) =>
    waitedScripts(
      event,
      {
        session_id: SESSION,
        tool_name: "Bash",
        tool_input: { command: "./ci.sh" },
        ...(event === "PostToolUse" ? { tool_response: { stdout: text, stderr: "" } } : { error: text }),
      },
      { LOOM_MODE: "code" },
    );
  for (const event of ["PostToolUse", "PostToolUseFailure"]) {
    assert.ok(shown(refusal(reportPath(SESSION)), event).includes("loom-test-report"), event);
    assert.ok(!shown(refusal("mine.xml"), event).includes("loom-test-report"), event);
    assert.ok(!shown("error: unrecognized arguments: --cov", event).includes("loom-test-report"), event);
  }
  // Wired for the shell tool whose commands the option reaches.
  assert.ok(
    !waitedScripts("PostToolUse", { tool_name: "PowerShell", tool_input: { command: COMMAND } }, {}).includes(
      "loom-test-report",
    ),
  );
});

/** The SessionStart hook with the primer off: it returns once the report is set up. */
function startSession(box, extra = {}, payload = {}) {
  return run("loom-session-start.mjs", ["SessionStart"], env(box, { LOOM_INJECT_CONTEXT: "false", ...extra }), {
    hook_event_name: "SessionStart",
    session_id: SESSION,
    cwd: box.cwd,
    source: "startup",
    ...payload,
  });
}

const loomLines = (file) =>
  fs.existsSync(file)
    ? fs
        .readFileSync(file, "utf8")
        .split("\n")
        .filter((line) => line.includes("# loom test report"))
    : [];

test("a session's start adds the option to the session's shell once, and creates the private report", {
  skip: WINDOWS,
}, async (t) => {
  const box = sandbox(t);
  const envFile = path.join(box.tmp, "session-env.sh");
  fs.writeFileSync(envFile, "export OTHER=1");
  const quiet = { code: 0, stdout: "", stderr: "" };
  assert.deepEqual(await startSession(box, { CLAUDE_ENV_FILE: envFile }), quiet);
  // A resume and a compaction start the hook again.
  assert.deepEqual(await startSession(box, { CLAUDE_ENV_FILE: envFile }, { source: "compact" }), quiet);
  assert.deepEqual(loomLines(envFile), [envLine(box.report)]);
  // What the file held stays, on a line of its own; the session's run id follows (lib/session-env.mjs).
  assert.equal(
    fs.readFileSync(envFile, "utf8"),
    `export OTHER=1\n${envLine(box.report)}\n${runIdEnvLine(`cc-${SESSION}`)}\n`,
  );
  assert.equal(fs.readFileSync(box.report, "utf8"), "");
  assertMode(box.report, 0o600);
  // The empty report is the one the session has seen: a command that ran no pytest prints nothing.
  assert.deepEqual(await afterCommand(box), quiet);
  // The line is one a shell runs: with the report there the option is added to the session's own.
  const shell = (command) =>
    new Promise((resolve) => {
      const child = spawn("sh", ["-c", `. "${envFile}"; ${command}`], {
        env: { PATH: process.env.PATH, PYTEST_ADDOPTS: "-x" },
      });
      let out = "";
      child.stdout.on("data", (c) => (out += c));
      child.on("close", (code) => resolve({ code, out: out.trim() }));
    });
  const added = (file) => `-x --junitxml=${file} -o junit_family=xunit1`;
  assert.deepEqual(await shell('echo "$PYTEST_ADDOPTS"'), { code: 0, out: added(box.report) });
  fs.rmSync(box.report);
  assert.deepEqual(await shell('echo "$PYTEST_ADDOPTS"'), { code: 0, out: "-x" });
  // A link left at the name, to a file this user can write: pytest would write through it.
  fs.writeFileSync(path.join(box.tmp, "target.txt"), "");
  fs.symlinkSync(path.join(box.tmp, "target.txt"), box.report);
  assert.deepEqual(await shell('echo "$PYTEST_ADDOPTS"'), { code: 0, out: "-x" });
  fs.rmSync(box.report);
  // A session that starts on a file that holds an ended session's line gets its own.
  const next = "report-session-2";
  const nextReport = reportPath(next, { tmp: box.tmp });
  assert.deepEqual(await startSession(box, { CLAUDE_ENV_FILE: envFile }, { session_id: next }), quiet);
  assert.deepEqual(loomLines(envFile), [envLine(box.report), envLine(nextReport)]);
  assert.deepEqual(await shell('echo "$PYTEST_ADDOPTS"'), { code: 0, out: added(nextReport) });
});

test("a session that starts off the record still gets the option, for when it goes back on", {
  skip: WINDOWS,
}, async (t) => {
  const box = sandbox(t);
  writeDurable(durablePath("sessions", SESSION, { env: { HOME: box.home } }), {
    ...newRecord({ session_id: SESSION }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  const envFile = path.join(box.tmp, "session-env.sh");
  const r = await startSession(box, { CLAUDE_ENV_FILE: envFile });
  assert.match(r.stdout, /still off the record/);
  assert.deepEqual(loomLines(envFile), [envLine(box.report)]);
  assert.equal(fs.existsSync(box.report), true);
});

test("a session's start adds no option without pytest's configuration, with the switch off or under another client", {
  skip: WINDOWS,
}, async (t) => {
  const none = (box, envFile) => {
    assert.deepEqual(loomLines(envFile), []);
    assert.equal(fs.existsSync(box.report), false);
    assert.equal(fs.existsSync(box.state), false);
  };
  const plain = sandbox(t);
  fs.rmSync(path.join(plain.cwd, "pytest.ini"));
  const plainEnv = path.join(plain.tmp, "session-env.sh");
  await startSession(plain, { CLAUDE_ENV_FILE: plainEnv });
  none(plain, plainEnv);

  for (const off of [{ LOOM_TEST_REPORT: "off" }, { CLAUDE_PLUGIN_OPTION_TEST_REPORT: "false" }]) {
    const box = sandbox(t);
    const envFile = path.join(box.tmp, "session-env.sh");
    await startSession(box, { CLAUDE_ENV_FILE: envFile, ...off });
    none(box, envFile);
  }

  // A client that names no file for the session's shell: nothing is created.
  const codex = sandbox(t);
  await startSession(codex);
  none(codex, path.join(codex.tmp, "session-env.sh"));
});

test("the session's end removes the report", { skip: WINDOWS }, async (t) => {
  const box = sandbox(t);
  written(box, ONE_FAILED);
  const other = reportPath("another-session", { tmp: box.tmp });
  fs.writeFileSync(other, ONE_FAILED);
  const r = await run("loom-record.mjs", ["SessionEnd"], env(box), {
    hook_event_name: "SessionEnd",
    session_id: SESSION,
    cwd: box.cwd,
    reason: "exit",
  });
  assert.deepEqual(r, { code: 0, stdout: "", stderr: "" });
  assert.equal(fs.existsSync(box.report), false);
  // Only this session's.
  assert.equal(fs.existsSync(other), true);
});

test("a report its session left behind is removed with the other stale state files", (t) => {
  const tmp = folder(t);
  const left = reportPath("gone-session", { tmp });
  const live = reportPath("live-session", { tmp });
  for (const file of [left, live]) fs.writeFileSync(file, ONE_FAILED);
  const old = new Date(Date.now() - STALE_STATE_MS - 60000);
  fs.utimesSync(left, old, old);
  assert.equal(sweepStaleStateFiles({ tmp }), 1);
  assert.deepEqual(fs.readdirSync(tmp), [path.basename(live)]);
});
