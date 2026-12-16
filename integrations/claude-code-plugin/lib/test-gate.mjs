// Helpers for the loom-test-gate hook (unit-tested).
//
// The gate names the tests a change obliges, from `code.test_gate`. It names
// one when the file is edited: the tool call that changed a file carries the
// command of one test of it and what the index knows of that test, once per
// file per session (`adviceFiles`, `adviceLines`). A line is sent only when
// each of these holds, and nothing is said about tests otherwise:
//
//   - the test is the one tracked file named after the edited file
//     (`sameStemTest`), a test a coverage run measured executing the change,
//     or the edited test file itself;
//   - the checkout proves it uses the command's runner (`provenRuns`), or
//     its root holds a tox, nox or make file (`otherRunner`) and the line
//     names the test by its path, with no command (`renderNamed`);
//   - an interpreter was found for a pytest command, and the command is at
//     most `MAX_COMMAND` characters;
//   - the person's latest prompt does not end by ruling a test run out.
//
// A prompt whose index pointers name a definition the prompt names gets the
// same line with the pointers, before any edit (`promptCheck`, from
// loom-prompt-pack); the test it names is not named again at edit time.
//
// A command is named only for a runner the checkout proves it uses: the
// index derives `pytest <path>` from a test file's name alone, and a
// repository with its own runner fails that command at set-up. Where the
// checkout configures no pytest the edit-time line gives no command: it
// names the test by its path where the root holds a tox, nox or make file
// (`otherRunner`, `renderNamed`), and is not sent where it holds none. A
// held stop names the test files without a command (`provenRuns`).
//
// A pytest command is written the way the checkout runs pytest
// (`pytestOptions`): `-q -rf` only where the checkout's pytest settings set
// no `addopts`, and the `-n` form the repository's own instructions run
// pytest with, where pytest-xdist is installed for the interpreter. Each is
// read from the file system, nothing is started, and a read that finds
// nothing leaves `pytest -q -rf <path>`.
//
// At Stop it holds nothing unless the install opts in (`gateMode` in
// lib/loom-client.mjs: the `stop_test_gate` option, LOOM_TEST_GATE=stop). A
// held stop costs the session at least one more model request, so it is the
// person's choice. Opted in, it holds a session that ran no test since its
// last code change. When the agent is about to stop with uncommitted changes
// in a loom-indexed repo, it asks
// `code.test_gate` what the change obliges: the tests to run
// (evidence-ordered, with a run command when derivable) and the touched
// definitions a coverage run measured unexecuted. If either list is non-empty
// and this exact change has not been gated yet this session, block the stop
// ONCE with a reason that names them: the tests are named before "done", not
// discovered in review. A touched definition the index links no test to is
// named beside the tests and asks for nothing by itself: a call graph cannot
// show that no test runs it. The second stop on the
// same change passes: the agent has seen the obligation and either ran the
// tests or chose not to, and a gate that nags is a gate that gets disabled.
// Any test run since the last write to a changed code file lets the stop pass
// before anything is asked (`testedSince`, `lastCodeChange`): which tests it
// ran and how they went is the agent's to
// judge, and a hook that reads shell text to decide it blocks sessions that
// ran them. With LOOM_TEST_GATE=block nothing is named at edit time and the
// stop passes only when the transcript shows the named tests ran on the tree
// as it stands (`runAnswered`).
//
// The change is the session's, not the tree's: `sessionScope` keeps only
// the dirty paths the transcript shows this session edited or named in a
// shell command, and `writtenSince` drops the ones last written before the
// session began, so a tree left dirty before the session (a branch parked
// mid-change, a teammate's edits) does not gate a turn that changed nothing,
// even one that read or ran those files.

import fs from "node:fs";
import path from "node:path";
import {
  contentText,
  DIFF_ARGS,
  diffHeaders,
  extractFiles,
  git,
  gitToplevel,
  pathUnder,
  postBounded,
  resolveServerUrl,
  userRowText,
} from "./loom-client.mjs";
import { commandText, normalizeToolName } from "./shell-command.mjs";
import { readSessionState, writeSessionState } from "./tmp-state.mjs";
import { parseLines, readAllLines, readRange } from "./transcript.mjs";

const EDIT_TOOLS = new Set(["Edit", "Write", "MultiEdit", "NotebookEdit", "str_replace_editor", "apply_patch"]);

/** The hops `code.test_gate` follows: LOOM_TEST_GATE_DEPTH, 1 to 3. */
export function gateDepth(env = process.env) {
  return Math.min(3, Math.max(1, Number(env.LOOM_TEST_GATE_DEPTH || 2)));
}

/** Stable signature of the change: sorted changed paths + the diff's hash. */
export function gateSignature(changedPaths, diffHash) {
  const paths = (changedPaths || []).map(String).filter(Boolean).sort();
  return `${paths.join(",")}|${String(diffHash || "")}`;
}

/** Block only the first time this signature is seen in the session. */
export function decideBlock(cache, signature) {
  const seen = { ...((cache && cache.seen) || {}) };
  if (seen[signature]) return { block: false, cache: { seen } };
  seen[signature] = Date.now();
  const keys = Object.keys(seen);
  if (keys.length > 100) keys.slice(0, keys.length - 100).forEach((k) => delete seen[k]);
  return { block: true, cache: { seen } };
}

function short(qname) {
  const parts = String(qname || "").split("::");
  return parts.length > 2 ? parts.slice(-2).join("::") : String(qname || "");
}

/** `names` as a bounded list: the first `max`, then how many more of `total`. */
function listed(names, max, total = names.length) {
  const shown = names.slice(0, max);
  return `${shown.join(", ")}${total > shown.length ? ` (+${total - shown.length})` : ""}`;
}

/**
 * Render the obligation text, or "" when there is nothing to say.
 * Runnable commands first (deduped), then tests with no derivable command,
 * then the definitions the index links no test to and the ones a coverage
 * run measured unexecuted. Bounded: maxRuns commands, maxNames names.
 */
export function renderGate(gate, { maxRuns = 4, maxNames = 4, python, testExists } = {}) {
  if (!gate || !gate.obligations) return "";
  const indexed = Array.isArray(gate.tests) ? gate.tests : [];
  // A test map may retain a deleted path, or the checkout may differ from
  // the indexed revision. Never prescribe a command whose target is absent.
  // Keep that evidence visible: an unavailable test is not a green test.
  const missing = testExists
    ? [...new Set(indexed.map((t) => String(t.test_path || "")).filter((p) => p && !testExists(p)))]
    : [];
  const absent = new Set(missing);
  const tests = indexed.filter((t) => !absent.has(String(t.test_path || "")));
  const { raw, text: runs } = runList(tests, { maxRuns, python });
  const unknown = tests
    .filter((t) => !t.run)
    .map((t) => String(t.test_path || ""))
    .filter(Boolean);
  // A measurement names its run: a row without a commit is no coverage result.
  const untested = (Array.isArray(gate.untested) ? gate.untested : []).filter((u) => u && u.commit);
  const parts = [];
  if (runs) parts.push(`run: ${runs}`);
  if (unknown.length) parts.push(`also reached (no known runner): ${listed(unknown, maxNames)}`);
  if (missing.length) parts.push(`indexed tests not present in this checkout: ${listed(missing, maxNames)}`);
  const unlinked = unlinkedNames(gate, maxNames);
  if (unlinked.list) {
    // A statement about the index, never about the tests: a test that
    // reaches the definition through a fixture or an entry point leaves no
    // edge in the graph.
    const hedge =
      runs || unknown.length ? ` (the tests named here may still reach ${unlinked.total > 1 ? "them" : "it"})` : "";
    parts.push(`the index links no test to: ${unlinked.list}${hedge}`);
  }
  if (untested.length) {
    const names = [...new Set(untested.map((u) => short(u.qualified_name)))].filter(Boolean);
    const commits = [...new Set(untested.map((u) => String(u.commit).slice(0, 10)))];
    const at = commits.length === 1 ? ` at ${commits[0]}` : "";
    parts.push(`measured unexecuted${at}: ${listed(names, maxNames, gate.untested_total || names.length)}`);
  }
  if (!parts.length) return "";
  const floor = gate.counts_floor ? " (graph is a floor)" : "";
  // Nothing to run is not "run the tests" — a session told
  // that went hunting for a runner. Say what the obligation actually is.
  const add = untested.length ? "Add a test that runs the unexecuted code, or say why none is needed." : "";
  const tail = missing.length
    ? "Run the available tests and check the missing paths against the indexed revision (deleted, renamed or different checkout); use current equivalent tests or say why not. Missing tests are not passes."
    : runs || unknown.length
      ? "Run the tests before finishing, or say why not."
      : "";
  const env =
    python === "" && raw.some(isPytest)
      ? " No Python was found for this checkout (no .venv, venv or VIRTUAL_ENV, no python3 or python on PATH): name the test you would run instead of searching for one."
      : "";
  return `Loom test gate${floor}: ${parts.join(" · ")}. ${[tail, add].filter(Boolean).join(" ")}${env}`.trimEnd();
}

const isPytest = (run) => /^pytest(\s|$)/.test(String(run || ""));

// The files pytest reads its settings from, in the order it takes them in one
// folder, with the section it reads in each (its own files need none).
const PYTEST_SETTINGS = [
  ["pytest.toml", null],
  [".pytest.toml", null],
  ["pytest.ini", null],
  [".pytest.ini", null],
  ["pyproject.toml", /^\s*\[tool\.pytest(?:\.ini_options)?\]/m],
  ["tox.ini", /^\s*\[pytest\]/m],
  ["setup.cfg", /^\s*\[tool:pytest\]/m],
];
// The files that show a checkout runs pytest: its settings files and a
// `conftest.py`, which only pytest loads: a repository that runs pytest on its
// defaults has no settings file.
const PYTEST_CONFIG = [...PYTEST_SETTINGS, ["conftest.py", null]];
// How much of a settings or an instruction file is read.
const FILE_HEAD = 256 * 1024;

/** The first value other than undefined that `find` gives for the folder of
 *  `testPath` or one above it up to `root`, which is where pytest looks for
 *  its files; undefined when none does or the test lies outside `root`. */
function upFrom(root, testPath, find) {
  const top = path.resolve(root);
  let dir = path.dirname(path.resolve(top, String(testPath || "")));
  if (!pathUnder(top, dir) && dir !== top) return undefined;
  for (;;) {
    const found = find(dir);
    if (found !== undefined) return found;
    if (dir === top || dir === path.dirname(dir)) return undefined;
    dir = path.dirname(dir);
  }
}

/** What pytest reads from settings file `name` of `dir`: the text of its
 *  section, up to the next one, or the whole of a file that needs none;
 *  undefined when the file is absent or lacks the section. */
function pytestSection(dir, [name, section]) {
  const file = path.join(dir, name);
  if (!isFile(file)) return undefined;
  const text = readRange(file, 0, FILE_HEAD).toString();
  if (!section) return text;
  const at = section.exec(text);
  if (!at) return undefined;
  const body = text.slice(at.index + at[0].length);
  const next = /^[ \t]*\[\[?[^\]\n]*\]\]?[ \t]*(?:#.*)?$/m.exec(body);
  return next ? body.slice(0, next.index) : body;
}

/** Whether the checkout at `root` configures pytest for `testPath`: one of
 *  pytest's settings files, with its section, or a `conftest.py`, in the
 *  test's folder or one above it up to the root. */
export function configuresPytest(root, testPath) {
  const has = (dir) =>
    PYTEST_CONFIG.some(([name, section]) =>
      section ? pytestSection(dir, [name, section]) !== undefined : isFile(path.join(dir, name)),
    ) || undefined;
  return upFrom(root, testPath, has) === true;
}

// A value of `addopts` written over several lines: what opens it, what closes it.
const SPANS = [
  ["[", "]"],
  ['"""', '"""'],
  ["'''", "'''"],
];

/** The options the checkout at `root` sets for every pytest run of
 *  `testPath`, as one text: the `addopts` of the settings file pytest reads,
 *  which is the first of `PYTEST_SETTINGS` in the test's folder or one above
 *  it. "" when that file sets none or there is no such file. A TOML list or
 *  string and an ini value may run over several lines, and an ini file may
 *  write the name with `:` for `=`. */
export function pytestAddopts(root, testPath) {
  const [settings, ini] = upFrom(root, testPath, (dir) => {
    for (const entry of PYTEST_SETTINGS) {
      const text = pytestSection(dir, entry);
      if (text !== undefined) return [text, !entry[0].endsWith(".toml")];
    }
    return undefined;
  }) || ["", false];
  const set = (ini ? /^[ \t]*addopts[ \t]*[=:][ \t]*(.*)$/m : /^[ \t]*addopts[ \t]*=[ \t]*(.*)$/m).exec(settings);
  if (!set) return "";
  const after = settings
    .slice(set.index + set[0].length)
    .split("\n")
    .slice(1);
  const first = set[1].trim();
  const span = SPANS.find(([open]) => first.startsWith(open));
  const lines = [first];
  if (span && !first.slice(span[0].length).includes(span[1])) {
    for (const line of after) {
      lines.push(line);
      if (line.includes(span[1])) break;
    }
  } else if (!span && !/^["']/.test(first)) {
    // An ini value continues on the indented lines below it.
    for (const line of after) {
      if (!/^[ \t]+\S/.test(line)) break;
      lines.push(line);
    }
  }
  return lines
    .map((line) => line.replace(/(?:^|\s)#.*$/, ""))
    .join(" ")
    .replace(/["',[\]]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

/** `tests` with no command for a runner the checkout at `root` does not
 *  prove it uses: the index derives `pytest <path>` from a test file's name,
 *  and a repository that runs its tests another way fails that command at
 *  set-up. Such a test is named by its path alone. */
export function provenRuns(tests, root) {
  return (tests || []).map((t) => (isPytest(t?.run) && !configuresPytest(root, t.test_path) ? { ...t, run: "" } : t));
}

// The files at a checkout's root that suggest another program than a bare
// pytest runs its tests: the file, what is looked for in it, and the words
// that say what was found. The words claim no more than the match: a target
// named `testdata` is found too, and no file is read for what it runs. A
// make assignment (`tests := a`, `tests ::= a`) is no target.
const OTHER_RUNNERS = [
  ["tox.ini", /^[ \t]*\[(?:tox|testenv)[\]:]/m, "its tox.ini has a `[tox]` or `[testenv…]` section"],
  ["noxfile.py", null, "it has a noxfile.py"],
  ["Makefile", /^test[\w-]*[ \t]*:(?!:{0,2}=)/m, "its Makefile has a target whose name starts with `test`"],
];

/** What the root of the checkout at `root` holds of tox, nox or make, in
 *  the words of the first of `OTHER_RUNNERS` found there, "" when none is.
 *  Asked for a test whose `pytest <path>` the checkout does not prove
 *  (`provenRuns`): its line then names the test and says this, and gives no
 *  command. */
export function otherRunner(root) {
  for (const [name, shows, found] of OTHER_RUNNERS) {
    const file = path.join(root, name);
    if (isFile(file) && (!shows || shows.test(readRange(file, 0, FILE_HEAD).toString()))) return found;
  }
  return "";
}

/** The definitions of a gate's `unlinked`, by short name: the first
 *  `maxNames` as `list`, with a count of the rest, and how many there are in
 *  `total`. */
function unlinkedNames(gate, maxNames = 4) {
  const unlinked = Array.isArray(gate.unlinked) ? gate.unlinked : [];
  const names = [...new Set(unlinked.map((u) => short(u.qualified_name)))].filter(Boolean);
  const total = gate.unlinked_total || names.length;
  return { list: listed(names, maxNames, total), total };
}

/** The distinct run commands of `tests` (`raw`) and the first `maxRuns` of
 *  them as one text, "" when no test has one. */
function runList(tests, { maxRuns, python }) {
  const raw = [...new Set(tests.map((t) => String(t.run || "")).filter(Boolean))];
  const runs = onePytest(raw.slice(0, maxRuns)).map((r) => withPython(r, python));
  const more = raw.length - maxRuns;
  return { raw, text: runs.length ? `${runs.join(" ; ")}${more > 0 ? ` (+${more} more)` : ""}` : "" };
}

// The longest command a line carries.
const MAX_COMMAND = 200;
// A source file's stem short of this is inside too many other names: `io`, `db`.
const MIN_STEM = 3;

// The names a test file takes after the source file it tests, by the source's
// extension: the shapes the index's built-in run recipes give a command to
// (pytest, `go test`, `cargo test`, vitest).
const NAMED_AFTER = [
  [/\.py$/, (stem) => [`test_${stem}.py`, `${stem}_test.py`]],
  [/\.go$/, (stem) => [`${stem}_test.go`]],
  [/\.rs$/, (stem) => [`${stem}_test.rs`]],
  [/\.(?:ts|tsx|js|jsx|mjs)$/, (stem, ext) => [`${stem}.test${ext}`, `${stem}.spec${ext}`]],
];

/** The file names a test of `rel` takes by its language's convention; none
 *  for a stem under `MIN_STEM` characters, a package's `__init__`, a stem a
 *  git pathspec would read as a pattern, and a language with no such
 *  convention here. */
function namedAfter(rel) {
  const base = String(rel || "").slice(String(rel || "").lastIndexOf("/") + 1);
  const dot = base.lastIndexOf(".");
  const [stem, ext] = dot > 0 ? [base.slice(0, dot), base.slice(dot)] : [base, ""];
  if (stem.length < MIN_STEM || stem === "__init__" || !/^[\w.-]+$/.test(stem)) return [];
  const shape = NAMED_AFTER.find(([re]) => re.test(base));
  return shape ? shape[1](stem, ext) : [];
}

/** The one file of `tracked` (repo-relative paths) named after source file
 *  `rel`: `test_<stem>.py` or `<stem>_test.py` for `<stem>.py`, and the like
 *  for the other languages of `NAMED_AFTER`. "" when no file or more than one
 *  carries such a name: two files named after one module say nothing about
 *  which of them holds its tests. */
export function sameStemTest(rel, tracked) {
  const names = namedAfter(rel);
  const hits = (tracked || []).filter((p) => p !== rel && names.includes(p.slice(p.lastIndexOf("/") + 1)));
  return hits.length === 1 ? hits[0] : "";
}

/** The tracked files of the checkout at `root` that carry a name a test of
 *  `rel` takes: one `git ls-files`, and none for a file with no such name. */
function trackedNamed(root, rel, timeoutMs = 2000) {
  const names = namedAfter(rel);
  if (!names.length) return [];
  return git(["ls-files", "-z", "--", ...names.map((n) => `:(glob)**/${n}`)], root, { timeoutMs, raw: true })
    .split("\0")
    .filter(Boolean);
}

// The command the index derives from a test file's name: pytest and one path.
const PLAIN_PYTEST = /^pytest ([^\s-]\S*)$/;

/** `pytest <path>` as the checkout runs it: with `-q -rf`, the flags that end
 *  its output in what the line says, unless the checkout sets its own options
 *  (`quiet` false); then `parallel`, the repository's `-n` form; then the
 *  path. Any other command is returned as it is. */
export function checkoutRun(run, { quiet = true, parallel = "" } = {}) {
  const plain = PLAIN_PYTEST.exec(String(run || ""));
  if (!plain) return String(run || "");
  return ["pytest", quiet ? "-q -rf" : "", parallel, plain[1]].filter(Boolean).join(" ");
}

// What the index knows of the test a line names, by the row's kind.
const KNOWN = {
  named: "It is the one test file named for that file.",
  coverage: "A coverage run measured it executing code this change touches.",
  changed_test: "It is the test file the change edits.",
};
const QUIET_READS =
  "With -q -rf the last lines are one `FAILED <file>::<test>` line per failing test, then the totals.";

/**
 * The tests of a `code.test_gate` answer about `rel` alone that a line may
 * name, in the answer's order: a row with a command, for a file the checkout
 * has, that is `own` (the one test file named after `rel`, see
 * `sameStemTest`; its `why` becomes `named`), a test a coverage run measured
 * (`coverage`) or the edited test file itself (`changed_test`). A test the
 * index reaches any other way (a call chain, the test map, a neighbour) is
 * not the file's own test and is not named.
 */
export function adviceTests(rel, gate, { testExists, own = "" } = {}) {
  return (gate && Array.isArray(gate.tests) ? gate.tests : [])
    .filter((t) => t && t.test_path && t.run && (!testExists || testExists(String(t.test_path))))
    .map((t) => (own && String(t.test_path) === own ? { ...t, why: "named" } : t))
    .filter((t) => Object.hasOwn(KNOWN, t.why));
}

/**
 * The test line for `rel`: the command of `test` (a row of `adviceTests`) as
 * this checkout runs it, then what the index knows of the test and, for the
 * index's `pytest <path>`, what the checkout proves of the command: what the
 * output ends with under `-q -rf`, and the file that runs pytest with
 * `parallel` (`source`). `quiet`, `parallel` and `source` are
 * `pytestOptions`' answer; without it the command is `pytest -q -rf <path>`.
 * "" for a command over `MAX_COMMAND` characters. The same text for the same
 * file, test, interpreter and options.
 */
export function renderCheck(rel, test, { python, quiet = true, parallel = "", source = "" } = {}) {
  const run = String((test && test.run) || "");
  const plain = PLAIN_PYTEST.test(run);
  const command = withPython(checkoutRun(run, { quiet, parallel }), python);
  if (!command || command.length > MAX_COMMAND || !Object.hasOwn(KNOWN, test.why)) return "";
  const says = [KNOWN[test.why]];
  if (plain && quiet) says.push(QUIET_READS);
  if (plain && parallel) says.push(`${source} runs pytest with ${parallel}.`);
  return `Loom test for ${rel}: ${command}\n${says.join(" ")}`;
}

/**
 * The test line for `rel` where the checkout does not prove the command of
 * `test` (a row of `adviceTests` that `provenRuns` left without one) and
 * its root holds a tox, nox or make file, `found` (`otherRunner`): the
 * test's path, what the index knows of the test, and what was found, with no
 * command. "" with nothing found, and for a path over `MAX_COMMAND`
 * characters or with a character a shell would split or expand.
 */
export function renderNamed(rel, test, found) {
  const named = String((test && test.test_path) || "");
  const plain = /^[\w./-]+$/.test(named) && named.length <= MAX_COMMAND;
  if (!found || !plain || !Object.hasOwn(KNOWN, test.why)) return "";
  return (
    `Loom test for ${rel}: ${named}\n${KNOWN[test.why]} ` +
    `No command is given: the checkout configures no pytest for it, and ${found}.`
  );
}

/** `runs` with every `pytest <path>` folded into the first one: one command to
 *  copy and one process to start. A run with an option or a second word stays
 *  its own command. */
function onePytest(runs) {
  const plain = runs.filter((r) => /^pytest [^\s-]\S*$/.test(r));
  if (plain.length < 2) return runs;
  const merged = `pytest ${plain.map((r) => r.slice(7)).join(" ")}`;
  return runs.flatMap((r) => (r === plain[0] ? [merged] : plain.includes(r) ? [] : [r]));
}

/** `pytest …` as this checkout runs it: `<python> -m pytest …` when a
 *  checkout interpreter was found; unchanged when `python` is unknown
 *  (undefined) or none was found (""). */
export function withPython(run, python) {
  return python && isPytest(run) ? `${python} -m ${run}` : run;
}

// Line-comment markers per extension. A diff whose every changed line is
// blank or one of these changes no behaviour, so it owes no test. A bare
// `*` is not one: `*ptr = 1;` is C, so a block comment's middle lines gate.
const COMMENT_MARKERS = [
  [/\.(py|pyi|sh|bash|rb|pl|r|ya?ml|toml|cfg|ini|conf|mk)$|(^|\/)(Makefile|Dockerfile)$/i, ["#"]],
  [/\.(m?[jt]sx?|cjs|cts|mts|go|rs|java|kt|kts|scala|swift|c|cc|cpp|cxx|h|hh|hpp|cs|php|dart|proto)$/i, ["//", "/*"]],
  [/\.sql$/i, ["--"]],
];

function markersFor(file) {
  for (const [re, marks] of COMMENT_MARKERS) if (re.test(file)) return marks;
  return null;
}

/**
 * True when every added or removed line of a `git diff --unified=0` is
 * blank or a line comment of its file's language: a trailing `# note` in a
 * .py file changes no behaviour and owes no test. A file of an unknown
 * language, a rename or a mode change counts as code; so does an empty diff.
 */
export function commentOnlyDiff(diff) {
  let file = "";
  let marks = null;
  let changedLines = 0;
  for (const line of String(diff || "").split("\n")) {
    if (line.startsWith("diff --git ")) {
      file = "";
      marks = null;
      continue;
    }
    if (line.startsWith("+++ ")) {
      file = line.slice(4).replace(/^b\//, "");
      marks = file === "/dev/null" ? null : markersFor(file);
      continue;
    }
    if (line.startsWith("--- ")) continue;
    if (/^(rename|similarity|new file|deleted file|old mode|new mode|Binary files)/.test(line)) return false;
    if (!(line.startsWith("+") || line.startsWith("-"))) continue;
    changedLines += 1;
    const body = line.slice(1).trim();
    if (!body) continue;
    if (!marks || !marks.some((m) => body.startsWith(m))) return false;
  }
  return changedLines > 0;
}

/** The interpreter of the virtualenv at `dir`: bin/python, or on Windows
 *  Scripts\python.exe. */
export function venvPython(dir, platform = process.platform) {
  return platform === "win32" ? path.win32.join(dir, "Scripts", "python.exe") : path.posix.join(dir, "bin", "python");
}

/** The interpreter that runs this checkout's pytest: its own virtualenv
 *  first, then an active one, then a python3 or python on PATH; "" when there
 *  is none. Nothing is run to check for pytest: a Python started to ask would
 *  run what the checkout puts on its path at startup. */
export function checkoutPython(root, { env = process.env } = {}) {
  const win = process.platform === "win32";
  const cands = [
    venvPython(path.join(root, ".venv")),
    venvPython(path.join(root, "venv")),
    env.VIRTUAL_ENV ? venvPython(env.VIRTUAL_ENV) : "",
  ].filter(Boolean);
  for (const c of cands) {
    if (isFile(c)) return pathUnder(root, c) ?? c;
  }
  // Windows: python first, since python.org installs ship no python3.exe.
  for (const py of win ? ["python", "python3"] : ["python3", "python"]) {
    if (onPath(py, env)) return py;
  }
  return "";
}

/** The file a shell starts for program `name`: the first on PATH, "" when
 *  there is none. On Windows .bat and .cmd count: they are shims such as
 *  pyenv-win's, which the shell runs too. */
function onPath(name, env) {
  const win = process.platform === "win32";
  const dirs = (env.PATH ?? "")
    .split(path.delimiter)
    .map((d) => (win ? d.replace(/^"(.*)"$/, "$1") : d))
    .filter(Boolean);
  for (const d of dirs) {
    for (const e of win ? [".exe", ".bat", ".cmd"] : [""]) {
      if (isProgram(path.join(d, name + e), win)) return path.join(d, name + e);
    }
  }
  return "";
}

/** Whether pytest-xdist is installed for `python`, an interpreter as
 *  `checkoutPython` names it: its package is in the `site-packages` of the
 *  virtualenv that holds the interpreter (the folder with `pyvenv.cfg` two
 *  above it), or of the installation its file resolves to. Read from the
 *  file system: an interpreter started to ask would run what the checkout
 *  puts on its path at startup. False for a layout this does not know (a
 *  shim, a user or a distribution's package folder), which leaves the command
 *  without `-n`. */
export function hasXdist(root, python, { env = process.env } = {}) {
  const exe = /[\\/]/.test(String(python || "")) ? path.resolve(root, python) : onPath(String(python || ""), env);
  if (!exe) return false;
  let home = path.dirname(path.dirname(exe));
  // POSIX keeps the packages under lib/python<version>, Windows under Lib.
  const libs = [];
  try {
    if (!isFile(path.join(home, "pyvenv.cfg"))) home = path.dirname(path.dirname(fs.realpathSync(exe)));
    libs.push(...fs.readdirSync(path.join(home, "lib")).filter((name) => /^python\d/.test(name)));
  } catch {
    // No such folder: Windows, or a layout that is not an installation's.
  }
  return [...libs.map((v) => path.join(home, "lib", v)), path.join(home, "Lib")].some((lib) =>
    isFile(path.join(lib, "site-packages", "xdist", "__init__.py")),
  );
}

// Where a repository says how its tests run, in the order they are read: the
// instructions it gives an agent, then a contributor, then its task files,
// then its CI workflows.
const RUN_FILES = [
  "CLAUDE.md",
  "AGENTS.md",
  "CONTRIBUTING.md",
  "CONTRIBUTING.rst",
  "README.md",
  "README.rst",
  "Makefile",
  "tox.ini",
  "noxfile.py",
  "pyproject.toml",
];
const WORKFLOWS = ".github/workflows";
const MAX_WORKFLOWS = 20;
// A pytest command and what follows it in its simple command, at most 256
// characters on, so a long line costs time in proportion to its length. A
// backtick ends it too: in prose the command's code span ends there.
const PYTEST_RUN = /(?<![\w.-])py\.?test(?![\w.-])(?=([^\n;|&#`]{0,256}))/g;
// xdist's worker option, and the counts every machine takes. A number is the
// count of the machine the command was written for, and one that is an
// expression is not one to copy.
const WORKERS = /^(?:-n|--numprocesses(?:=|$))(.*)$/;
const ANY_MACHINE = /^(auto|logical)(?![\w.-])/;
// A word that rules a command out: "Never use `pytest -n auto`". The `no` of
// an option is none (`--no-cov`, `-p no:cacheprovider`).
const RULED_OUT = String.raw`(?<![\w-])(?:not|never|no|cannot|avoid|without|\w+n['’]t)(?![\w:-])`;
const RULES_OUT = new RegExp(RULED_OUT, "i");
// What stands before a pytest command on its line when the line comments it
// out, by the markers of the files read: `#` at the line's start or after a
// space (an issue's `#12` is none), `<!--`, and at the line's start `;` or
// reStructuredText's `..` (a directive, `.. note::`, is none).
const COMMENTED = /(?:^|\s)#(?!\d)|<!--|^\s*(?:\.\.(?:\s+(?!.*::)|$)|;)/;
// The same word in what a sentence says of the command after its code span,
// up to the next clause: "`pytest -n auto` is not safe here".
const THEN_RULED_OUT = new RegExp(`^\`[^\\n,;:.()|]*${RULED_OUT}`, "i");
// In a file of sentences (`PROSE`) a prohibition also stands on the lines
// above the command, in the command's sentence. Where the text a sentence
// says before a command starts: after the `.`, `!`
// or `?` that ends the sentence before (`e.g.` and `i.e.` end none), after a
// blank line unless the line above it ends in `:` and so introduces what
// follows (a code block), and at a list item's or a heading's marker. The
// split is rough (the `.` of `etc.` ends a sentence), so the command's own
// line is read whole beside it: a prohibition missed there sends a parallel
// command the file forbids, and one read too far only leaves `-n` out.
const SENTENCE_START =
  /(?<!\b(?:e\.g|i\.e))[.!?]["')\]]*\s+|(?<!:[ \t]*)\n[ \t]*\n\s*|\n[ \t]*(?:[-*+]|\d+[.)]|#+)[ \t]+/g;
// The most of a sentence read before a command.
const SENTENCE_MAX = 1024;

/** The worker count `args`, the text after `pytest` in one command, runs
 *  pytest with: `auto` or `logical`, "" for any other count or none. The
 *  words before `-n` have to be pytest's own, so that the `-n` of another
 *  program on the same line is not read (`Run pytest then git log -n 5`): a
 *  word that is no option and has no `/`, `.`, `$` or `{` in it stands only
 *  first or after an option, as its value. */
function workers(args) {
  if (!/^\s/.test(args)) return "";
  const words = args.match(/"[^"]*"|'[^']*'|\S+/g) || [];
  let value = true;
  for (const [i, word] of words.entries()) {
    const set = WORKERS.exec(word);
    if (set) return (ANY_MACHINE.exec(set[1] || words[i + 1] || "") || ["", ""])[1];
    const option = word.startsWith("-");
    if (!option && !value && !/[/.${]/.test(word)) return "";
    value = option;
  }
  return "";
}

/** The `-n` form the repository at `root` runs pytest with, as `{ parallel,
 *  source }`: the first pytest command with `-n auto` or `-n logical`
 *  (`workers`) in `RUN_FILES` at the root, then in at most `MAX_WORKFLOWS`
 *  workflow files by name, each read `FILE_HEAD` bytes deep; `source` is the
 *  file. A command the repository does not run is passed over: one its line
 *  comments out (`COMMENTED`), one a word rules out before it (`RULED_OUT`)
 *  anywhere on its line, and in a Markdown or reStructuredText file also on
 *  the lines above it in its sentence (`SENTENCE_START`, at most
 *  `SENTENCE_MAX` characters back), and one a sentence rules out after its
 *  code span (`THEN_RULED_OUT`, 256 characters far). A prohibition in a
 *  sentence that ended on a line above, or in another list item, is not
 *  read. A name that is no regular file is not opened: a FIFO there would
 *  hold the hook.
 *  `{ parallel: "" }` when none has one. */
export function parallelForm(root) {
  let workflows = [];
  try {
    workflows = fs
      .readdirSync(path.join(root, WORKFLOWS))
      .filter((name) => /^[\w.-]+\.ya?ml$/.test(name))
      .sort()
      .slice(0, MAX_WORKFLOWS)
      .map((name) => `${WORKFLOWS}/${name}`);
  } catch {
    // No workflows.
  }
  for (const source of [...RUN_FILES, ...workflows]) {
    if (!isFile(path.join(root, source))) continue;
    const text = readRange(path.join(root, source), 0, FILE_HEAD).toString();
    const prose = PROSE.test(source);
    const starts = prose ? [...text.matchAll(SENTENCE_START)].map((m) => m.index + m[0].length) : [];
    let next = 0;
    for (const run of text.matchAll(PYTEST_RUN)) {
      const count = workers(run[1]);
      if (!count) continue;
      const end = run.index + run[0].length + run[1].length;
      const before = text.slice(Math.max(0, run.index - 256), run.index);
      const line = before.slice(before.lastIndexOf("\n") + 1);
      while (next < starts.length && starts[next] <= run.index) next += 1;
      const from = Math.max(next ? starts[next - 1] : 0, run.index - SENTENCE_MAX);
      const said = prose ? text.slice(from, run.index) : "";
      const ruledOut = RULES_OUT.test(line) || RULES_OUT.test(said) || THEN_RULED_OUT.test(text.slice(end, end + 256));
      if (COMMENTED.test(line) || ruledOut) continue;
      return { parallel: `-n ${count}`, source };
    }
  }
  return { parallel: "" };
}

/** How the checkout at `root` runs pytest on `testPath` with interpreter
 *  `python`, for `renderCheck`:
 *
 *   - `quiet`: false when the settings file pytest reads for the test sets
 *     `addopts` (`pytestAddopts`), so the line adds no output flag to options
 *     the repository chose;
 *   - `parallel` and `source`: the repository's `-n` form and the file that
 *     has it (`parallelForm`), when pytest-xdist is installed for `python`
 *     (`hasXdist`) and `addopts` does not set the workers itself.
 *
 *  The second is read once per session and checkout and kept in the test
 *  gate's session state, so a session pays its file reads at its first line.
 *  The state is read again after those reads and written with nothing
 *  between, as `remember` does. Whatever is not found leaves the plain form:
 *  `-q -rf`, no `-n`. */
export function pytestOptions(root, testPath, python, { sessionId, env } = {}) {
  const addopts = pytestAddopts(root, testPath);
  const quiet = !addopts;
  if (/(?:^|\s)(?:-n|--numprocesses)/.test(addopts)) return { quiet };
  let known = (readSessionState("testadvice", sessionId).runner || {})[root];
  if (!known) {
    known = hasXdist(root, python, { env }) ? parallelForm(root) : { parallel: "" };
    const state = readSessionState("testadvice", sessionId);
    writeSessionState("testadvice", sessionId, { ...state, runner: { ...state.runner, [root]: known } });
  }
  return { quiet, ...known };
}

export function isFile(p) {
  try {
    return fs.statSync(p).isFile();
  } catch {
    return false;
  }
}

/** A PATH entry a shell would start: executable on POSIX, and not empty, so
 *  the zero-byte Store aliases Windows puts on PATH when no Python is
 *  installed do not count. */
function isProgram(p, win) {
  try {
    const st = fs.statSync(p);
    if (!st.isFile() || st.size === 0) return false;
    if (!win) fs.accessSync(p, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

/** Stop-hook payload: block once with the reason; empty text = no output. */
export function gatePayload(text) {
  return text ? { decision: "block", reason: text } : null;
}

/** PostToolUse payload: additional context only, never a decision. */
export function advicePayload(text) {
  return text ? { hookSpecificOutput: { hookEventName: "PostToolUse", additionalContext: text } } : null;
}

/** A predicate: is `testPath` a file of the checkout at `root`? A stale
 *  index row or another checkout's test is not. */
export function testsIn(root) {
  return (testPath) => {
    const target = path.resolve(root, testPath);
    return Boolean(pathUnder(root, target)) && isFile(target);
  };
}

/** `p` as a repo-relative posix path under `root` (resolved against `cwd`
 *  when relative); "" when it lies outside the repo or `root` is unknown. */
function relativeToRoot(root, p, cwd) {
  const s = String(p || "").trim();
  if (!s || !root) return "";
  const abs = path.isAbsolute(s) ? s : path.resolve(cwd || root, s);
  return pathUnder(root, abs) || "";
}

const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** True when `command` names `rel` (or its absolute form) as a whole path:
 *  `sed -i s/a/b/ src/a.py`, `pytest tests/test_a.py::test_x`, a heredoc
 *  into it. `data.py` does not name `a.py`; `a.pyc` does not name `a.py`. */
function commandNames(command, rel, absPaths) {
  const alts = [rel, ...absPaths].map(escapeRe);
  return new RegExp(`(^|[^A-Za-z0-9_./-])(?:${alts.join("|")})(?![A-Za-z0-9_-])`).test(command);
}

/**
 * The subset of `changed` (repo-relative paths, `git diff --name-only`
 * order) this session touched, read from the transcript's assistant
 * tool_use blocks, or Codex rollout response_item tool calls: the target of
 * an edit tool (Edit, Write, MultiEdit, NotebookEdit, apply_patch), or a path
 * a shell command named — the command text is the evidence for a `sed -i`,
 * a heredoc, a test run.
 * Sidechains are skipped. Edits the transcript cannot see (a script that
 * writes files) are missed: the list is a floor, like the graph counts the
 * gate reports. `root` is the repo top level; `cwd` resolves relative paths.
 */
export function sessionScope(changed, objs, { root, cwd } = {}) {
  const dirty = (changed || []).map(String).filter(Boolean);
  if (!dirty.length) return [];
  const edited = new Set();
  const commands = [];
  for (const o of objs || []) {
    if (o?.type === "response_item") {
      const call = o.payload || {};
      if (
        ["custom_tool_call", "function_call"].includes(call.type) &&
        (rolloutShell(call.name) || call.name === "apply_patch")
      ) {
        const input = call.input ?? call.arguments;
        if (typeof input === "string") commands.push(input);
      }
      continue;
    }
    if (!o || o.type !== "assistant" || o.isSidechain) continue;
    const content = o.message && o.message.content;
    if (!Array.isArray(content)) continue;
    for (const b of content) {
      if (!b || b.type !== "tool_use") continue;
      const name = normalizeToolName(b.name);
      if (EDIT_TOOLS.has(name)) {
        for (const p of extractFiles(b.input)) {
          const rel = relativeToRoot(root, p, cwd);
          if (rel) edited.add(rel);
        }
      } else if (name === "Bash" || name === "PowerShell") {
        // A path a command names reads the same in either shell.
        const text = commandText(b.input);
        if (text) commands.push(text);
      }
    }
  }
  const roots = root ? [root] : [];
  const logical = root ? logicalRoot(root, cwd) : "";
  if (logical && logical !== root) roots.push(logical);
  return dirty.filter((rel) => {
    if (edited.has(rel)) return true;
    const absPaths = roots.flatMap((r) => absoluteForms(path.join(r, rel)));
    return commands.some((c) => commandNames(c, rel, absPaths));
  });
}

/** The time of the session's first transcript row, in epoch ms; 0 when no
 *  row carries one. */
export function sessionStart(objs) {
  for (const o of objs || []) {
    const at = Date.parse((o && o.timestamp) || "");
    if (Number.isFinite(at)) return at;
  }
  return 0;
}

/** `paths` without the files last written before `since` (epoch ms): a file
 *  left dirty before the session that a command of this session only read or
 *  ran is not this session's change. A file that cannot be read (a deleted
 *  one) stays, and so does every path when `since` is unknown. */
export function writtenSince(root, paths, since) {
  if (!since) return paths;
  return paths.filter((rel) => {
    try {
      return fs.statSync(path.join(root, rel)).mtimeMs >= since;
    } catch {
      return true;
    }
  });
}

// How much of a transcript's head is read for the session's first row.
const HEAD_BYTES = 64 * 1024;
// Files asked about for one tool call: a command that names more waits for
// the next call that names them.
const MAX_ADVICE_FILES = 4;

/**
 * The files a PostToolUse payload's tool call changed that this session has
 * not been advised on, with the checkout root: the dirty paths its edit tool
 * targeted or its shell command named, written since the session began. That
 * is `sessionScope` and `writtenSince` over the one call, the rule the
 * blocking gate applies to the whole transcript, so a command that only reads
 * a file left dirty before the session names nothing. The hook runs after
 * every shell command, so a call that cannot name an unasked dirty file (a
 * path is named with its last segment) costs one git call, not two.
 */
export function adviceFiles(payload, { cwd, root = "" } = {}) {
  const dirty = git(["diff", "--name-only", "-z", "HEAD"], root || cwd, { timeoutMs: 2000, raw: true })
    .split("\0")
    .filter(Boolean);
  const seen = dirty.length ? readSessionState("testadvice", payload.session_id).seen || {} : {};
  const text = `${commandText(payload.tool_input)}\n${extractFiles(payload.tool_input).join("\n")}`;
  const unasked = dirty.filter((rel) => !seen[rel] && text.includes(rel.slice(rel.lastIndexOf("/") + 1)));
  const top = unasked.length ? root || gitToplevel(cwd) : "";
  if (!top) return { root, files: [] };
  const call = { type: "tool_use", name: payload.tool_name, input: payload.tool_input };
  const named = sessionScope(unasked, [{ type: "assistant", message: { content: [call] } }], { root: top, cwd });
  const head = named.length && payload.transcript_path ? readRange(payload.transcript_path, 0, HEAD_BYTES) : "";
  const files = writtenSince(top, named, sessionStart(parseLines(head.toString()))).slice(0, MAX_ADVICE_FILES);
  return { root: top, files };
}

/** `map` without its oldest keys beyond `max`. */
function newest(map, max = 300) {
  const keys = Object.keys(map);
  for (const k of keys.slice(0, Math.max(0, keys.length - max))) delete map[k];
  return map;
}

/** Adds `keys` to the session's test-advice map `field` (`seen`: files asked
 *  about; `retried`: files to ask about once more; `named`: tests a line
 *  named, at edit time or with a prompt). The state is read and written here
 *  with nothing between, not locked: two hooks of one session that write in
 *  the same instant (parallel tool calls) keep one's entries, and the other's
 *  file is then asked about twice or its test named twice. */
export function remember(sessionId, field, keys) {
  const state = readSessionState("testadvice", sessionId);
  const map = { ...state[field] };
  for (const key of keys) map[key] = Date.now();
  writeSessionState("testadvice", sessionId, { ...state, [field]: newest(map) });
}

/**
 * The edit-time lines for `files` (from `adviceFiles`), as `{ rel, text,
 * test }` for each file that has one: `test` is the first test of
 * `adviceTests` whose runner the checkout proves, and `text` is
 * `renderCheck`'s line for it; where the checkout proves none, the first
 * test, named without a command where the root holds a tox, nox or make file
 * (`renderNamed`). Each file is
 * asked about once per session, at its first change, so a function changed
 * later in the same file is not asked about. A file the server gave no
 * answer for is asked about once more, at the next call that names it, so a
 * server that is down costs a session two bounded requests per file and not
 * one per tool call. A file whose change is comments only is not asked
 * about and stays unasked: it owes no test until it changes code. A test is
 * named once per session: the test file a session edits after the source
 * file it tests adds no second line with the same command, and neither does
 * a test the prompt's line named. A test the call's
 * own command runs is not named (`runsHere`): the line would arrive on the
 * result of that run. No line is sent where no interpreter was found for a
 * pytest command, or when the person's latest prompt ends by ruling a test
 * run out; the transcript is read for that only when there is a line to
 * send, and the file then stays unasked, so it gets its line at its next
 * change after a prompt that takes that back. Only the diff's paths, hunk
 * ranges and function names are sent
 * (`diffHeaders`).
 */
export async function adviceLines(payload, files, { root, repo, token, depth = gateDepth() } = {}) {
  const asked = files
    .map((rel) => [
      rel,
      git(["diff", ...DIFF_ARGS, "--unified=0", "HEAD", "--", rel], root, { timeoutMs: 2000, raw: true }),
    ])
    .filter(([, diff]) => !commentOnlyDiff(diff));
  if (!asked.length) return [];
  const gates = await Promise.all(
    asked.map(([rel, diff]) =>
      postBounded(
        "code.test_gate",
        {
          org: repo.org,
          namespace: repo.namespace,
          files: [rel],
          diff: diffHeaders(diff, 200_000),
          depth,
          consumer: "claude-code-testgate",
        },
        { token, serverUrl: resolveServerUrl() },
      ),
    ),
  );
  const state = readSessionState("testadvice", payload.session_id);
  const rels = asked.map(([rel]) => rel);
  // No answer (a timeout, a 5xx): the file stays unasked for one more call that names it.
  const again = rels.filter((rel, i) => !gates[i] && !(state.retried || {})[rel]);
  if (again.length) remember(payload.session_id, "retried", again);
  const named = { ...state.named };
  const command = commandText(payload.tool_input);
  const testExists = testsIn(root);
  let python;
  let found;
  const lines = [];
  for (const [i, [rel]] of asked.entries()) {
    const rows = gates[i] && Array.isArray(gates[i].tests) ? gates[i].tests : [];
    const own = rows.length ? sameStemTest(rel, trackedNamed(root, rel)) : "";
    const proven = provenRuns(
      adviceTests(rel, gates[i], { testExists, own }).filter(
        (t) => !named[t.test_path] && !runsHere(command, String(t.run)),
      ),
      root,
    );
    // The first test with a command the checkout proves, else the first one, named without a command.
    const test = proven.find((t) => t.run) || proven[0];
    if (!test) continue;
    if (!test.run) found ??= otherRunner(root);
    if (python === undefined && isPytest(test.run)) python = checkoutPython(root);
    const options =
      isPytest(test.run) && python
        ? pytestOptions(root, test.test_path, python, { sessionId: payload.session_id })
        : {};
    const text = !test.run
      ? renderNamed(rel, test, found)
      : isPytest(test.run) && !python
        ? ""
        : renderCheck(rel, test, { python, ...options });
    if (!text) continue;
    named[test.test_path] = Date.now();
    lines.push({ rel, text, test: test.test_path });
  }
  const declined =
    lines.length > 0 && declinesTests(payload.transcript_path ? readAllLines(payload.transcript_path) : []);
  // A file whose line the prompt ruled out stays unasked: a later prompt may take that back.
  const asking = rels.filter((rel) => !again.includes(rel) && !(declined && lines.some((l) => l.rel === rel)));
  if (asking.length) remember(payload.session_id, "seen", asking);
  if (declined) return [];
  if (lines.length) {
    remember(
      payload.session_id,
      "named",
      lines.map((l) => l.test),
    );
  }
  return lines;
}

/**
 * The test line a prompt carries for `rel`, the source file of an index
 * pointer whose definition the prompt names, as `{ text, test }`; null when
 * any of these fails: `rel` is a Python file of the checkout at `root` with
 * exactly one tracked test file named after it, the session has not been
 * given the test, the checkout configures pytest for that test and an
 * interpreter was found, and the prompt does not end by ruling a test run
 * out. Where the checkout configures no pytest for the test and its root
 * holds a tox, nox or make file, the line names the test without a command
 * (`renderNamed`). Nothing is asked of the server: one `git ls-files`,
 * bounded by `timeoutMs`, and the reads of `configuresPytest`.
 */
export function promptCheck(root, rel, prompt, { sessionId, timeoutMs } = {}) {
  const inCheckout = testsIn(root);
  if (!/\.py$/.test(rel) || !inCheckout(rel) || DECLINES.test(String(prompt || "").trim())) return null;
  const test = sameStemTest(rel, trackedNamed(root, rel, timeoutMs));
  // A path a shell would split or expand is no command to copy.
  if (!test || !/^[\w./-]+$/.test(test) || !inCheckout(test)) return null;
  if ((readSessionState("testadvice", sessionId).named || {})[test]) return null;
  if (!configuresPytest(root, test)) {
    const named = renderNamed(rel, { test_path: test, why: "named" }, otherRunner(root));
    return named ? { text: named, test } : null;
  }
  const python = checkoutPython(root);
  if (!python) return null;
  const options = pytestOptions(root, test, python, { sessionId });
  const text = renderCheck(rel, { test_path: test, run: `pytest ${test}`, why: "named" }, { python, ...options });
  return text ? { text, test } : null;
}

// The prompt's last sentence, whole: "Do not run the test suite.", "Please
// don't run any tests". A sentence that says more (`do not run
// tests/test_slow.py`, "If lint fails, do not run the tests.") or that is not
// the last does not rule the run out.
const DECLINES =
  /(?:^|[.!?]\s+)(?:please\s+)?(?:do\s+not|don['’]?t|never)\s+run\s+(?:(?:the|any)\s+)?(?:tests|test\s+suite)[.!]*$/i;

/** True when the person's latest prompt ends by telling the agent not to run
 *  tests. Only the latest: "now run them" in a later prompt takes the earlier
 *  one back. Tool results and rows the client injected (isMeta: hook
 *  feedback, a skill body) are not the person speaking, nor is a row with
 *  nothing past the client blocks that open a prompt (`userRowText`): a
 *  shell line typed at the prompt, its output or a background task's
 *  notice. A prompt after an IDE's open-file block is read without the
 *  block. */
export function declinesTests(objs) {
  let prompt = "";
  for (const o of objs || []) {
    if (!o || o.type !== "user" || o.isSidechain || o.isMeta || o.isCompactSummary) continue;
    const content = o.message && o.message.content;
    if (Array.isArray(content) && content.some((b) => b && b.type === "tool_result")) continue;
    const text = userRowText(o);
    if (text) prompt = text;
  }
  return DECLINES.test(prompt);
}

// A pytest invocation and its arguments up to the end of the simple command.
// `import pytest` in a heredoc is not one.
const PYTEST = /(?<=^|[\s/])(?<!import\s)py\.?test(?=\s|$)([^\n;|&)]*)/g;
// What may stand between the start of that simple command and pytest when it
// ran in this checkout: variable assignments, env, timeout, a runner, an
// interpreter. `docker exec app pytest` ran elsewhere; so did a script
// handed to one of ELSEWHERE (`ssh host 'cd repo; pytest tests'`).
const LAUNCHER = /^\s*(?:(?:env|-u\s+\w+|\w+=\S*|timeout\s+\S+|(?:uv|poetry)\s+run)\s+)*(?:\S+\s+-m\s+|\S*\/)?$/;
const ELSEWHERE = /\b(?:ssh|docker|podman|kubectl)\s/;
// The options whose value is a path pytest leaves out.
const LEAVES_OUT = ["--ignore", "--ignore-glob"];
// The options with which pytest runs a part of what its paths name, or
// none of it: a name or mark expression, the tests that failed last, a
// stepwise run, a deselected test, a collection or a fixture set-up only, and
// the ones that print what pytest knows and exit (its fixtures, markers,
// cache, help or version).
const PARTIAL =
  /^(?:-[kmhV]|--(?:lf|last-failed|sw|stepwise|deselect|co|collect-only|setup-only|setup-plan|fixtures|fixtures-per-test|markers|cache-show|help|version)\b)/;
/** True when `head`, a command's text up to a pytest run, shows the run
 *  started in this checkout. */
const ranHere = (head) => !ELSEWHERE.test(head) && LAUNCHER.test(head.split(/[;&|(\n]/).pop());
/** True when `command` runs `run`, a test's command, in this checkout: `echo
 *  "pytest tests/test_a.py"` and `docker exec app pytest tests/test_a.py` run
 *  nothing here. The index's `pytest <path>` is run by any pytest command
 *  that names the path, whatever its other options and wherever they stand:
 *  `pytest -q -rf <path>`, `pytest -n auto <path>`, `pytest <path> -x`, the
 *  forms the line itself gives among them. A run of a part of the file is
 *  not a run of it (`pytest <path>::test_one`, a run with one of `PARTIAL`),
 *  and a path that is the value of `--ignore` or `--ignore-glob` is left out,
 *  not run. Any
 *  other runner's command is run when it stands in `command` whole. */
export function runsHere(command, run) {
  const plain = PLAIN_PYTEST.exec(run);
  if (!plain) {
    const at = command.indexOf(run);
    return at >= 0 && /^(?:[\s;|&)]|$)/.test(command.slice(at + run.length)) && ranHere(command.slice(0, at));
  }
  return [...command.matchAll(PYTEST)].some((found) => {
    const words = found[1].trim().split(/\s+/);
    return (
      ranHere(command.slice(0, found.index)) &&
      !words.some((word) => PARTIAL.test(word)) &&
      words.some((word, i) => word === plain[1] && !LEAVES_OUT.includes(words[i - 1]))
    );
  });
}

// A shell command that starts a test runner, wrapped or piped in any way: a
// program `code.test_gate` names a run with or a common other one; a build
// tool with an argument in which `test` or `tests` follows no letter and no
// lower-case letter follows it (`make test-unit`, `npm run test`, `node
// --test`, `gradle :app:test`, `gradlew testDebugUnitTest`); a tool that runs
// a target or a script by its name, with a name that starts with `test`
// (`make testall`, `npm run testci`); or Gradle with a task that ends in
// `Test` after a lower-case letter (`gradlew integrationTest`). `import
// pytest`, `pytest.raises`, `make latest`, `go vet ./internal/testutil/...`,
// `cargo build -p testcontainers` and `gradlew compileTestJava` are not
// runs. A command that only mentions a runner counts: what is read is
// whether the session ran a test at all.
//
// After one of these verbs earlier in the simple command the name is a
// package: `pip install -U pytest`, `npm i -D @types/jest`, `yarn remove
// jest`, `go get github.com/stretchr/testify`. A flag is no verb: `npx
// --no-install jest` and `docker run --rm app pytest` run. A build tool's
// target of a verb's name hides the run after it: `make install test` is
// read as none.
//
// A tool and its argument, and a verb and the name after it, are read up to
// 256 characters apart in one simple command (`SPAN`). With no bound the read
// costs the cube of a line's length, and a Stop hook cannot interrupt it.
const SPAN = String.raw`[^\n;|&]{0,256}`;
const FETCHED = String.raw`\s(?:(?:un)?install|add|i|ci|get|remove|rm|update|upgrade|download|require)\s${SPAN}`;
// What a build tool is told to leave out is no run, for every tool of the
// list: the word after `-x`, where Gradle takes a task to exclude (`gradle
// build -x test`), and `test.skip`, Maven's property (`mvn package
// -Dmaven.test.skip=true`).
const LEFT_OUT = String.raw`\s-x\s+\S*`;
// A build tool and what stands between it and an argument of its simple
// command.
const BUILDS = String.raw`(?:go|cargo|npm|pnpm|yarn|bun|deno|make|mvn|gradle|gradlew|dotnet|swift|bazel|mix|rake|node)\s${SPAN}`;
const RUNNER = new RegExp(
  String.raw`(?<![\w.-])(?:(?<!import\s)(?:py\.?test|unittest|tox|nox|jest|vitest|mocha|nextest|rspec|phpunit|ctest|clickhouse-test)(?![\w.-])(?<!${FETCHED})` +
    String.raw`|${BUILDS}(?<![A-Za-z])tests?(?![a-z]|\.skip)(?<!${FETCHED}|${LEFT_OUT})` +
    String.raw`|(?:make|npm|pnpm|yarn|bun|rake)\s${SPAN}(?<=\s)test[a-z](?<!${FETCHED})` +
    String.raw`|gradlew?\s${SPAN}[a-z]Test(?![A-Za-z])(?<!${LEFT_OUT}))`,
);

// A repository's own runner, started and not read: a script named `runtests`,
// `run_tests` or `run-tests`, or `bin/test`, as the command's first word or
// handed to an interpreter after at most eight flags (`python
// tests/runtests.py app.tests`, `python -W ignore tests/runtests.py`,
// `./runtests.py; echo done`, `bin/test pkg/core`), and a package's own test
// function called inside the quotes of an inline script (`python -c "import
// pkg; pkg.test('pkg/core')"`). The interpreter may be named by its path
// (`.venv/bin/python tests/runtests.py`), as a runner of `RUNNER` may. `head
// tests/runtests.py` starts nothing, `/usr/bin/test -f setup.py` and
// `/bin/test` are the shell's file test, and `x.test(` in a command after the
// inline script is not in it. Only spaces and tabs are read between a
// separator and the script, the script's path 256 characters deep and the
// inline script 600, so a long command, one of blank lines too, costs time in
// proportion to its length.
const STARTED = String.raw`(?:(?:^|[;&|(])[ \t]*|(?<![\w.-])(?:python[\d.]*|sh|bash)\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?){0,8})`;
const ENDS = String.raw`(?=[\s;|&)]|$)`;
const OWN_RUNNER = new RegExp(
  String.raw`${STARTED}(?!\/(?:usr\/)?bin\/test${ENDS})(?:[\w./-]{0,256}\/)?(?:run[_-]?tests(?:\.\w+)?|bin\/test)${ENDS}` +
    String.raw`|(?<![\w.-])python[\d.]*\s+-c\s+(["'])(?:(?!\1)[\s\S]){0,600}?(?<![\w.])[A-Za-z_]\w*\.test\(`,
  "m",
);

/** True when `command` starts a test runner (`RUNNER`, `OWN_RUNNER`), read as
 *  the shell reads it: a backslash at a line's end joins the next line to it. */
export const startsRunner = (command) => {
  const text = command.replace(/\\\n/g, "");
  return RUNNER.test(text) || OWN_RUNNER.test(text);
};

/** True for the name of a Codex rollout's shell tool, under any of the names
 *  `normalizeToolName` folds onto Bash. */
const rolloutShell = (name) => name === "exec" || normalizeToolName(name) === "Bash";

/** The command text of a Codex rollout's shell call: its `arguments` JSON
 *  holds a string or an argv (`["go","test"]`), whose words no space joins. */
function rolloutCommand(call) {
  let input = call.input ?? call.arguments;
  if (typeof input === "string") {
    try {
      input = JSON.parse(input);
    } catch {
      return input;
    }
  }
  return commandText(input) || (typeof input === "string" ? input : "");
}

/**
 * True when the transcript holds a shell command that starts a test runner
 * (`RUNNER`) and finished at or after `since` (epoch ms), or has no dated
 * result: Claude Code rows and Codex rollout calls, sidechains skipped. Its
 * output is not read, so a run that failed or was piped into `grep` counts.
 * So does one between `git stash` and `git stash pop` in the same command; a
 * pop in a later command rewrites the changed files after the run.
 */
export function testedSince(objs, since) {
  const done = new Map();
  const runs = [];
  for (const o of objs || []) {
    const at = Date.parse((o && o.timestamp) || "");
    if (o?.type === "response_item") {
      const call = o.payload || {};
      if (/_output$/.test(call.type)) done.set(call.call_id, at);
      else if (rolloutShell(call.name) && startsRunner(rolloutCommand(call))) {
        runs.push(call.call_id);
      }
      continue;
    }
    const content = o && !o.isSidechain && o.message && o.message.content;
    for (const b of Array.isArray(content) ? content : []) {
      if (o.type === "user" && b?.type === "tool_result") done.set(b.tool_use_id, at);
      else if (
        o.type === "assistant" &&
        b?.type === "tool_use" &&
        ["Bash", "PowerShell"].includes(normalizeToolName(b.name)) &&
        startsRunner(commandText(b.input))
      ) {
        runs.push(b.id);
      }
    }
  }
  return runs.some((id) => !(done.get(id) < since));
}

// Documentation and prose by name: a test run answers no change to one. A
// `.txt` file is code (a requirements file, a build list, a test fixture)
// unless its name or a `docs` directory above it says prose: `CHANGES.txt`,
// `docs/releases/5.2.txt`. A requirements or a constraints file under `docs`
// stays code.
const PROSE = /\.(?:md|mdx|markdown|rst|adoc|asciidoc)$/i;
const CHANGELOG = /(?:^|\/)(?:CHANGELOG|CHANGES|HISTORY|NEWS)$/;
const PROSE_TXT =
  /(?:^|\/)(?:changelog|changes|history|news|readme|license|notice|authors|docs?\/(?!.*(?:requirements|constraints)).*)\.txt$/i;
const isProse = (file) => CHANGELOG.test(file) || PROSE.test(file) || PROSE_TXT.test(file);

/** The newest modification time, in epoch ms, among the code files of
 *  `files` under `root`: a test run that finished since then saw each of
 *  them as it stands. A documentation or prose file (`isProse`) is left out,
 *  so an edit to one after the run holds no stop, and so is a file that
 *  cannot be read (a deleted one). 0 when none is left. */
export function lastCodeChange(root, files) {
  let last = 0;
  for (const file of files) {
    if (isProse(file)) continue;
    try {
      last = Math.max(last, fs.statSync(path.join(root, file)).mtimeMs);
    } catch {
      // A deleted file has no time of its own.
    }
  }
  return last;
}

// pytest's last line, whose order is fixed: failed, passed, skipped,
// deselected, xfailed, xpassed, warnings, errors. A whole line starts at
// "failed" or "passed" and names nothing deselected, so a -k subset is not
// one, and neither is a collection that stopped at an error. --lf leaves
// tests out at collection and prints the line of a full run.
const SUMMARY = /\b\d+ (?:passed|failed|errors?)\b.* in [\d.]+s\b/;
const WHOLE =
  /^=*\s*\d+ (?:failed|passed)(?:, \d+ (?:passed|skipped|xfailed|xpassed|warnings?|errors?))* in [\d.]+s(?: \([\d:]+\))?\s*=*$/;
// pytest flags that end a run at a failure, before the files after it.
const STOPS = /(?:^|\s)(?:-[A-Za-z]*x|--exitfirst|--maxfail)/;
// The line pytest prints above the summary of a run it ended early: at a
// failure limit, at --sw, at a collection error. It shows a limit set in a
// configuration file or in PYTEST_ADDOPTS, which the command does not.
const ENDED = /^!{3,} .*(?:stopping after \d+ failures|Interrupted: ).* !{3,}$/;
// The directory a command moves to before it runs something, and any move.
// Only spaces and tabs are read between a separator and `cd`: a line's end is
// a separator itself, and a run of blank lines is then read once. Nor is a
// line's end read between `cd` and its folder: a `cd` with no folder goes to
// the home folder, and is a move with no directory. Before a blank the word
// counts as a move wherever it stands. Straight before a separator it is one
// where it is a word of its own, `\cd` too, after a keyword or a word the
// shell runs it under (`then cd`, `builtin cd`): the end of a longer argument
// is none (`ls /media/cd; pytest <file>`).
const CD = /(?:^|[;&|(\n])[ \t]*cd[ \t]+([^\s;&|)]+)/g;
const MOVE = /\b(?:cd|pushd|popd)\s|(?<![^\s;&|(\\])cd(?=[;&|)])/g;
// The word of a move wherever it stands, by any spelling (`"cd"`, `/media/cd`).
const MOVE_WORD = /\b(?:cd|pushd|popd)\b/g;
const unquoted = (word) => word.replace(/^["']|["']$/g, "");
// pytest flags known to take no value. The word after any other flag written
// without `=` may be its value (`--cov src`, `--rootdir sub`), not a path
// that ran.
const BARE = /^-[qvxsl]+$/;

/** True when `text` closes a parenthesis it did not open. */
function closesParen(text) {
  let depth = 0;
  for (const ch of text) {
    if (ch === "(") depth += 1;
    else if (ch === ")" && --depth < 0) return true;
  }
  return false;
}
// What a command may hold from its first pytest on: pytest runs, and tail,
// head, grep and echo, with no backquote and no redirect but one between
// descriptors or to /dev/null. Anything else may change a file, and the
// command's result row is later than that change. Quotes are not read, so
// a `|` or `;` inside one ends the simple command there. `runs` is how many
// of the simple commands, from the first, may be a pytest run: `fileRun`
// allows its own and no other, since `PYTEST` does not count a run written
// straight after `;`, `&`, `|` or `(` (`-q;pytest <file>`).
const OUTPUT = /^\s*(?:(?:tail|head|grep|echo)(?=\s|$)|$)/;
const onlyRuns = (tail, runs = Infinity) =>
  tail
    .replace(/\d?>(?:&\d|\s*\/dev\/null(?=[\s;&|)]|$))/g, " ")
    .split(/[;&|()\n]/)
    .every((part, at) => !/[<>`]/.test(part) && (OUTPUT.test(part) || (at < runs && part.match(PYTEST))));
// What a command may hold before the simple command of its pytest run: `cd`,
// `export`, `source` and `.`, with no backquote, joined to the run in any
// way (`cd pkg && pytest <file>`).
const SETS_UP = /^\s*(?:(?:cd|export|source|\.)\s[^`]*)?$/;
const onlySetsUp = (head) =>
  head
    .split(/[;&|(\n]/)
    .slice(0, -1)
    .every((part) => SETS_UP.test(part));
// What ends the shell where a command fails: `exit`, `errexit`, or a `set`
// with `-e` in any of its flag words (`set -u -e`), read within 64 characters
// of the `set` so that a long line costs time in proportion to its length.
const ENDS_SHELL = /\bset[ \t](?:[^;&|\n]{0,64}?[ \t])?-\w*e|errexit|\bexit\b/;
// A line that ends in `&&`, `||`, `&` or a pipe, with or without a comment
// after it: the next line's command waits on what the line's command returns
// (`&&`, `||`), or starts while it runs (`&`, a pipe).
const JOINS = /[&|][ \t]*(?:#[^\n]*)?$/;
// A `#` that starts a word of a shell command, and with it a comment to the
// line's end.
const SHELL_COMMENT = /(?:^|[\s;&|()])#/;
// A build tool with `test` after no letter further on in its simple command,
// inside a word too and whatever stands before it: `RUNNER` reads a test
// target after a target of a verb's name as a package's, and the tool runs it
// (`make install test`), and it reads no `test` before a lower-case letter
// but at a word's start (`make run-testsuite`).
const BUILDS_TEST = new RegExp(String.raw`(?<![\w.-])${BUILDS}(?<![A-Za-z])test`);
// A `&` that puts the command before it in the background: one that is no
// part of `&&`, `&>` or `|&`.
const BACKGROUND = /(?<![&|])&(?![&>])/;
// True where the commands of `head` that are no set-up cannot pass for the
// run `tail` starts with, as a session writes them that edits and then checks
// in one shell call (an inline script, `git diff --stat`, `sed`): none starts
// pytest itself, the one before the run has ended when the run starts, the
// run starts whatever they returned, and no `&` puts it in the background.
// Quotes are not read. `head` is read once from the run backwards and once
// line by line, so a long one costs time in proportion to its length.
const startsNoRun = (head, tail) => {
  // `;` or a line's end stands before the run's simple command: the command
  // before it has ended, and the run starts whatever it returned. After `&&`
  // or `||` the run may not start. After `&` or a pipe it always starts, and
  // that command runs beside it: what it prints and writes may come after
  // the run's. A `(` opens a group, which is not read.
  const start = head.length - head.split(/[;&|(\n]/).pop().length;
  if (!/[;\n]/.test(head[start - 1])) return false;
  // The shell reads that `;`: no backslash stands before it, and no `#` that
  // starts a word stands before the run on its line, where the run is a
  // comment's text (`git diff --stat # then; pytest <file>`). The line is
  // read up to its first quote: a `#` after one may be an argument's (`sed -i
  // '5a\  # note' src/parser.py; pytest <file>`), and a comment that starts
  // there is not told apart.
  if (head[start - 2] === "\\" || SHELL_COMMENT.test(head.slice(head.lastIndexOf("\n") + 1).split(/['"]/, 1)[0]))
    return false;
  // The last line before the run that is no comment, up to the end of its
  // last command: the shell reads past a comment line.
  const lines = head.slice(0, start).split("\n");
  const before = lines.filter((text) => !/^[ \t]*#/.test(text)).join("\n");
  let end = before.length;
  while (end > 0 && /[;\s]/.test(before[end - 1])) end -= 1;
  const line = before.slice(before.lastIndexOf("\n", end - 1) + 1, end);
  return (
    // The command before the run ends in no operator, on the run's line or at
    // the end of an earlier one (`edit &&  # then` above the run). A list that
    // ended before the run decides nothing (`git stash pop || true; pytest
    // <file>`), and a command put in the background earlier is not read
    // (`./check.sh & sleep 1; pytest <file>`).
    !JOINS.test(line) &&
    // Nor does a line that opens a heredoc: the run under the heredoc's text
    // waits on that line's command (`git apply <<'P' &&`, the patch, `P`, the
    // run). Where a heredoc ends is not read, so a line of an inline script's
    // text that holds `<<` counts too. Nor does a line that starts with `#`:
    // it may be the end of a quoted argument that spans lines (`#12" &&`).
    !lines.some((text) => /<<|^[ \t]*#/.test(text) && JOINS.test(text)) &&
    // `head` names no pytest (`pytest.main` in an inline script): a command
    // that starts pytest prints a last line and writes the result file, and
    // both are read as the run's where the run outlives its call.
    !/py\.?test/.test(head) &&
    // Nor anything that ends the shell before the run starts. A shell that
    // ends another way (`exec`) is not told apart.
    !ENDS_SHELL.test(head) &&
    // Nor a test runner, which starts pytest too (`make test`, `tox`, a
    // `run_tests` script). A script that starts it under another name is not
    // told apart.
    !startsRunner(head) &&
    // Nor a build tool's test target that `startsRunner` reads as a package's
    // name (`make install test`).
    !BUILDS_TEST.test(head) &&
    // `tail`, the run and what follows it, closes no parenthesis it did not
    // open: the run is then in a group that may wait on an earlier command
    // (`edit && (git diff; pytest <file>)`).
    !closesParen(tail) &&
    // Nor a quote: the run is then the text of a quoted argument (`git commit
    // -m "fix; pytest <file>"`). `head` is not read for an open parenthesis
    // or quote, since an inline script holds its own.
    !['"', "'"].some((quote) => tail.split(quote).length % 2 === 0) &&
    // Nor does a `&` put the run in the background (`pytest <file> > out.txt
    // 2>&1 &`): its call does not wait for the run, so a last line the output
    // shows may be one a command before the run printed. The `&` of `&&`,
    // `&>` and `|&` puts nothing there.
    !BACKGROUND.test(tail)
  );
};

/** True when the output holds a whole pytest summary for each of `runs`
 *  and no other summary: `| tail -5; echo exit=$?` hides the exit status,
 *  the summary line survives it. Failures count: the session has read
 *  them. No line is whole under pytest's line for a run it ended early,
 *  and one that counts a failure is not whole when a run has a flag that
 *  stops at one: `| tail -1` cuts pytest's line, the flag stays. */
function allRan(output, runs) {
  const all = String(output || "")
    .split(/\r?\n/)
    .map((l) => l.trim());
  const lines = all.filter((l) => l.length < 300 && SUMMARY.test(l));
  const stops = runs.some((run) => STOPS.test(run[1]));
  return (
    !all.some((l) => ENDED.test(l)) &&
    lines.length >= runs.length &&
    lines.every((l) => WHOLE.test(l) && !(stops && /\d (?:failed|error)/.test(l)))
  );
}

// A name expression: the one option with which a run counts as a filtered run
// of its file.
const BY_NAME = /^-k/;
// A cluster of short flags that may hold `-k` or `-m` (`-qk parse`).
const CLUSTER = /^-[A-Za-z]+[km]/;
// A run that names its own result file, or turns the result file off,
// does not write the session's.
const OWN_REPORT = /^(?:--junit-?xml\b|no:junitxml$)/;
// A folder as `cd` is followed to it: letters, digits and `._/-`. A quoted
// or escaped name is cut at its space, an option (`-P`) is no folder, and
// the shell expands `$`, `~` and a pattern.
const PLAIN_FOLDER = /^(?!-)[\w./-]+$/;
// A Python file, or a test in one, as a word of a pytest command.
const PYTHON_FILE = /\.py(?:::|$)/;
// pytest's last line of a run that ended, whatever it counts: a run that
// selected or ran nothing prints `8000 deselected in 1.20s`, `12 skipped in
// 0.31s` or `no tests ran in 0.01s`.
const LAST_LINE =
  /\b(?:\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)|no tests ran)\b.* in [\d.]+s\b/;
// The line pytest prints above the last line of a run it ended before its
// last case, whatever ended it: a failure limit, an error at collection, an
// interrupt, `pytest.exit`. The message stands between two runs of `!`, of
// one each where the message is as wide as the terminal.
const CUT_SHORT = /^!+ .+ !+$/;
// What a pytest told to colour its output (`--color=yes`, `PY_COLORS`) writes
// around each part of those two lines.
const COLOURS = /\x1b\[[\d;]*m/g;
/** The sum of the counts `line` gives for `kinds`, an alternation of the
 *  words of pytest's last line. */
const counted = (line, kinds) =>
  [...line.matchAll(new RegExp(`\\b(\\d+) (?:${kinds})\\b`, "g"))].reduce((sum, found) => sum + Number(found[1]), 0);

/**
 * The pytest run of `command` when it is the command's one pytest run,
 * started in this checkout (`ranHere`), and names one test file and nothing
 * else to run: `{ path, dir, whole, seconds, cases, failed, skipped, values,
 * afterSetUpOnly }`, else null. `path` is the file as the command spells it
 * and `dir` the folder of the one `cd` before the run, "" for none. `whole` is
 * false for a run filtered with `-k`. `afterSetUpOnly` is false where a
 * command that is no set-up stands before the run (`startsNoRun`): it may
 * have printed a line the output shows. A comment line above the run is read
 * as such a command (`onlySetsUp`). `seconds` is what pytest's last line in
 * the visible `output` shows (`LAST_LINE`), read without its colours. `cases`
 * is the cases that line counts, all but the deselected: the result file's
 * `tests`, but for a case whose teardown raised an error, which the line
 * counts twice and the file once. `failed` is the failures and errors among
 * them and `skipped` the skipped ones, apart from the expected failures. All
 * four are null where the output holds no such line: the run did not finish
 * inside the call. A run with no `-k` whose last line counts deselected cases
 * is none: a selection its words do not show left cases out (one in
 * `PYTEST_ADDOPTS` or the settings file). Nor is a run pytest ended before
 * its last case, which the line above its last one says (`CUT_SHORT`): its
 * last line and its result file count the cases it got to. Nor is a run that
 * anything follows in the command but `tail`, `head`, `grep` and `echo`
 * (`onlyRuns`), a redirect to a file aside: a runner started after it (`&&
 * make test`, `; tox`, a second pytest with no space before it, which
 * `PYTEST` does not count) writes the session's result file and prints the
 * last line. Quotes are not read there or in the run's words (`PYTEST`), so a
 * run piped into `grep -E "passed|failed"` is none, and neither is one with
 * `-k "parse and (empty or nested)"`. Nor is a run that a command stands
 * before which may start pytest too, after which the run may not start, or
 * beside which it runs (`make test; pytest <file>`, `python edit.py && pytest
 * <file>`, `sleep 600 & pytest <file>`): the last line and the result file
 * may then be that command's. What may stand before the run is `cd`,
 * `export`, `source` and `.` (`onlySetsUp`), or other commands that cannot
 * pass for it (`startsNoRun`). A run that a `&` puts in the background after
 * such commands is none either (`tail -5 out.txt; pytest <file> &`): its call
 * does not wait for it, and the last line the output shows may be another
 * run's.
 *
 * A run of another part of the file is none: a node id after the path, any
 * other option of `PARTIAL` (a mark, `--lf`, `--sw` and `--deselect` may run
 * every case; the rest run none), or a cluster of short flags that may hold
 * one. Nor is a run that does not write the session's result file
 * (`OWN_REPORT`), or one after a move the reader cannot follow (a second
 * `cd`, `pushd`, a `cd` with no folder, one in a subshell that closed, one
 * to a folder that is not written plainly, `PLAIN_FOLDER`, or, where
 * `afterSetUpOnly` is false, the word `cd`, `pushd` or `popd` anywhere but
 * at the command's start, `MOVE_WORD`). The word after a flag that may take a
 * value is that value and no path (`BARE`); a short flag written with its
 * value (`-rf`, `-kparse`, `-n4`) takes none after it. A long flag may take
 * none (`--no-header`), and the word after it is then a second path: a run
 * with such a word that names a Python file is none, and the others are
 * `values`. The caller drops a run where one of them names a folder
 * (`--no-header tests`, and `--cov src` too): the flag may take no value.
 */
export function fileRun(command, output = "") {
  // A redirect between descriptors is left out: `PYTEST` ends a run's words
  // at its `&`, and a path or a `-k` may stand after it.
  const text = String(command || "")
    .replace(/\\\n/g, "")
    .replace(/\d?>&\d/g, " ");
  const runs = [...text.matchAll(PYTEST)];
  if (runs.length !== 1) return null;
  const head = text.slice(0, runs[0].index);
  const tail = text.slice(runs[0].index);
  const afterSetUpOnly = onlySetsUp(head);
  if (!ranHere(head) || !(afterSetUpOnly || startsNoRun(head, tail))) return null;
  // Only what reads the run's output may follow it. A redirect to a file is
  // the run's own, and is left out of that reading.
  if (!onlyRuns(tail.replace(/\d?>>?\s*[^\s;&|()]+/g, " "), 1)) return null;
  const cd = [...head.matchAll(CD)];
  // After a command that is no set-up, a `cd` is the shell's own where it
  // starts the command, outside a group. Further on it may be the text of a
  // heredoc or of a quoted argument (`cat > run.sh <<'E'`, `cd pkg`, `E`,
  // then the run), which is not read, and neither is the text after the `cd`
  // for the end of a group: an edit holds its own parentheses. The word of a
  // move anywhere else there may be one by a spelling `MOVE` does not read
  // (`"cd"; pytest <file>`).
  const followed =
    cd.length < 2 &&
    (head.match(afterSetUpOnly ? MOVE : MOVE_WORD) || []).length === cd.length &&
    cd.every(
      (m) =>
        PLAIN_FOLDER.test(m[1]) &&
        (afterSetUpOnly
          ? !closesParen(head.slice(m.index + m[0].length))
          : !m[0].startsWith("(") && !head.slice(0, m.index).trim()),
    );
  const words = (runs[0][1].replace(/\d?>>?\s*\S*/g, " ").match(/"[^"]*"|'[^']*'|\S+/g) || []).map(unquoted);
  const named = [];
  const values = [];
  // The flag before a word, where the word may be its value.
  let flag = "";
  for (const word of words) {
    if (word.startsWith("-")) {
      flag = !word.includes("=") && !BARE.test(word) && !/^-[^-]./.test(word) ? word : "";
      continue;
    }
    if (!flag) named.push(word);
    else if (flag.startsWith("--") || PYTHON_FILE.test(word)) values.push(word);
    flag = "";
  }
  const other = (word) => !BY_NAME.test(word) && (PARTIAL.test(word) || CLUSTER.test(word) || OWN_REPORT.test(word));
  if (!followed || named.length !== 1 || !/^[^\s:]+\.py$/.test(named[0]) || words.some(other)) return null;
  if (values.some((word) => PYTHON_FILE.test(word))) return null;
  const lines = String(output || "")
    .replace(COLOURS, "")
    .split(/\r?\n/);
  if (lines.some((line) => CUT_SHORT.test(line.trim()))) return null;
  const summary = lines.findLast((line) => line.length < 300 && LAST_LINE.test(line));
  const whole = !words.some((word) => BY_NAME.test(word));
  if (whole && summary && /\b\d+ deselected\b/.test(summary)) return null;
  return {
    path: named[0],
    dir: cd.length ? cd[0][1] : "",
    whole,
    seconds: summary ? Number(/ in ([\d.]+)s\b/.exec(summary)[1]) : null,
    cases: summary ? counted(summary, "passed|failed|errors?|skipped|xfailed|xpassed") : null,
    failed: summary ? counted(summary, "failed|errors?") : null,
    skipped: summary ? counted(summary, "skipped") : null,
    values,
    afterSetUpOnly,
  };
}

/** True when `command` starts a pytest run in this checkout that names `file`,
 *  a path in the checkout, and runs all of it: no node id after the path, no
 *  option of `PARTIAL` and no cluster of short flags that may hold one.
 *  Unlike `fileRun`, other commands may stand before the run and after it,
 *  and the run may name other files too: the answer says what the command
 *  starts, not whose output it shows. */
export function runsWhole(command, file) {
  // `2>&1` is dropped first, as `fileRun` drops it: its `&` would end the run's words.
  const text = String(command || "")
    .replace(/\\\n/g, "")
    .replace(/\d?>&\d/g, " ");
  return [...text.matchAll(PYTEST)].some((run) => {
    const words = (run[1].replace(/\d?>>?\s*\S*/g, " ").match(/"[^"]*"|'[^']*'|\S+/g) || []).map(unquoted);
    return (
      ranHere(text.slice(0, run.index)) &&
      // The value of `--ignore` or `--ignore-glob` (`--ignore=<path>`, `--ignore <path>`) is not a file the run names.
      words.some(
        (word, i) =>
          (word === file || word.endsWith(`/${file}`)) && !word.startsWith("-") && !LEAVES_OUT.includes(words[i - 1]),
      ) &&
      !words.some((word) => PARTIAL.test(word) || CLUSTER.test(word))
    );
  });
}

/**
 * The repo-relative files and directories pytest ran to its summary on the
 * tree as it stands, read in transcript order (Claude Code rows; sidechains
 * skipped). A run counts when its Bash command finished no earlier than
 * `since`, the newest time of an uncommitted or untracked file, so an edit
 * by a subagent or a script the transcript never shows forgets it. An edit
 * tool or any other shell command after it forgets every earlier run: it
 * may have deleted a file or put one back as HEAD has it, which leaves no
 * newer time. A command may change files and then test them
 * (`cat >> tests/test_a.py <<EOF … EOF; pytest tests`): its runs count from
 * the first one that only runs and output follow (`onlyRuns`), so in
 * `git stash; pytest tests; git stash pop; pytest tests` the second does.
 * A command that holds anything before that run but its launcher forgets
 * every earlier run. A run's paths are read from the directory it ran in:
 * the row's own cwd, moved by at most one `cd` before the first run.
 */
function wholeRuns(objs, { root, cwd, since } = {}) {
  const rows = (objs || []).filter((o) => o && !o.isSidechain && Array.isArray(o.message && o.message.content));
  const results = new Map();
  for (const o of rows) {
    if (o.type !== "user") continue;
    for (const b of o.message.content) {
      if (b && b.type === "tool_result") {
        results.set(b.tool_use_id, { output: contentText(b.content), at: Date.parse(o.timestamp) });
      }
    }
  }
  let whole = [];
  for (const o of rows) {
    if (o.type !== "assistant") continue;
    for (const b of o.message.content) {
      if (!b || b.type !== "tool_use") continue;
      const name = normalizeToolName(b.name);
      if (EDIT_TOOLS.has(name)) whole = [];
      if (name !== "Bash" && name !== "PowerShell") continue;
      const command = commandText(b.input);
      // Bash only: this reader follows no PowerShell move (`Set-Location`).
      const runs = name === "Bash" ? [...command.matchAll(PYTEST)] : [];
      if (!runs.length) {
        whole = [];
        continue;
      }
      const cd = [...command.slice(0, runs[0].index).matchAll(CD)];
      // The runs that tested the tree the command left: the first one that
      // only runs and output follow, and the ones after it.
      const from = runs.findIndex((run) => onlyRuns(command.slice(run.index)));
      const before = from < 0 ? "" : command.slice(0, runs[from].index);
      const result = results.get(b.id) || {};
      // --ignore, --deselect, --lf and --sw leave out tests a summary does
      // not count, and --continue-on-collection-errors counts a named file
      // that failed to import as one error among the tests that ran; a
      // quoted argument may be a flag's value in several words; a move the
      // reader cannot follow (a second `cd`, one between two runs, one in a
      // subshell that closed before the run, one with no folder, `pushd`)
      // leaves the paths unknown.
      const ran =
        from >= 0 &&
        allRan(result.output, runs) &&
        result.at >= since &&
        runs.every((run) => !/["']/.test(run[1]) && ranHere(command.slice(0, run.index))) &&
        cd.length < 2 &&
        (command.match(MOVE) || []).length === cd.length &&
        cd.every((m) => !closesParen(before.slice(m.index + m[0].length))) &&
        !/--(?:ignore|deselect|lf|last-failed|sw|stepwise|continue-on-collection-errors)\b/.test(command);
      if (!ran) {
        whole = [];
        continue;
      }
      // What the command did before that run may have changed the tree the
      // earlier runs tested, with no newer file time to show it.
      if (!LAUNCHER.test(before)) whole = [];
      const dir = o.cwd || cwd;
      const base = cd.length ? path.resolve(dir || root || "", unquoted(cd[0][1])) : dir;
      for (const run of runs.slice(from)) {
        let value = false;
        for (const word of run[1].split(/\s+/)) {
          const flag = word.startsWith("-");
          const rel = flag || value ? "" : relativeToRoot(root, word, base);
          if (rel) whole.push(rel);
          value = flag && !word.includes("=") && !BARE.test(word);
        }
      }
    }
  }
  return whole;
}

/**
 * True when the gate's ask is to run tests this checkout has and the
 * transcript already answers it: the person's latest prompt ends by saying
 * not to run tests, or `wholeRuns` holds every named test (its file, or a
 * directory above it); `lastModified()` is the tree's newest file time in
 * epoch ms. The stop then names no unexecuted definition either. A
 * gate that names a test missing from the checkout, or only unexecuted
 * definitions, still asks; so does one whose tests another runner runs,
 * unless the person ruled the run out. A Codex rollout answers nothing, so
 * its stop blocks.
 */
export function runAnswered(gate, objs, { root, cwd, testExists, lastModified } = {}) {
  const tests = gate && Array.isArray(gate.tests) ? gate.tests : [];
  const paths = [...new Set(tests.map((t) => String(t.test_path || "")))];
  if (!paths.length || !paths.every((p) => p && testExists(p))) return false;
  if (declinesTests(objs)) return true;
  if (!tests.every((t) => isPytest(t.run))) return false;
  const whole = wholeRuns(objs, { root, cwd, since: lastModified() });
  return paths.every((p) => whole.some((c) => p === c || p.startsWith(`${c}/`)));
}

/** The newest modification time, in epoch ms, of `files` under `root`.
 *  Infinity when the list is unknown (null) or a file cannot be read (a
 *  deleted tracked file), so that no test run counts as later. */
export function newestChange(root, files) {
  if (!files) return Infinity;
  let last = 0;
  try {
    for (const file of files) last = Math.max(last, fs.statSync(path.join(root, file)).mtimeMs);
  } catch {
    return Infinity;
  }
  return last;
}

/** The checkout root as `cwd` spells it, when that differs from git's: a
 *  session started in /Users/me/link/src, where link points at the
 *  checkout, names its files /Users/me/link/... in its commands. "" when
 *  `cwd` is outside `root`. */
function logicalRoot(root, cwd) {
  const rel = cwd ? pathUnder(root, cwd) : null;
  if (rel == null) return "";
  const abs = path.resolve(cwd);
  const tail = rel ? path.join(...rel.split("/")) : "";
  if (!tail) return abs;
  return abs.endsWith(path.sep + tail) ? abs.slice(0, -tail.length - 1) : "";
}

/** The spellings a shell command may use for absolute path `abs`: as given,
 *  and on Windows with forward slashes (C:/x), with either drive-letter case,
 *  and as Git Bash writes it (/c/x). */
function absoluteForms(abs) {
  const forms = new Set([abs, abs.split(path.sep).join("/")]);
  const drive = /^([A-Za-z]):[\\/]/.exec(abs);
  if (drive) {
    const rest = abs.slice(3);
    for (const d of [drive[1].toUpperCase(), drive[1].toLowerCase()]) {
      forms.add(`${d}:\\${rest.split("/").join("\\")}`);
      forms.add(`${d}:/${rest.split(path.sep).join("/")}`);
    }
    forms.add(`/${drive[1].toLowerCase()}/${rest.split(path.sep).join("/")}`);
  }
  return [...forms];
}
