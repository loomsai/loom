// What a whole run of a slow test file costs in this repository, told to a
// session before it chooses how to check a change. A session that does not
// know the cost runs the whole file where a selection of it answers in
// seconds.
//
// The number is in the result file the test report has pytest write
// (lib/test-report.mjs): its first testsuite holds the case count and the
// run's seconds. hooks/loom-test-report.mjs notes them for a command that is
// one pytest run of one test file (`noteCommand`), in the session's private
// state, for a session whose end may store them: for each file, the costliest
// whole run that passed and its latest runs filtered with -k. Other commands
// may stand before the run in its shell call, and may print the last line of
// a run that ended earlier: the report is then the command's only when it was
// written moments before the hook read it (`OWN_REPORT_MS`), as a run that
// ended in the call writes it. A run that outlives its shell call writes the
// file after that call's hook ran: a report read later is its when pytest
// began the run that wrote it before that call returned, and the launcher
// reads the file once more before it removes it at the session's end
// (`settleRun`). The file is one a session: a pytest run that ends before a
// hook read it replaces it, and the session's start after a compaction
// empties it (`startReport`). The run that outlived its call is then not
// counted.
//
// hooks/loom-prompt-rows.mjs reads the repository's one memory row by its key
// at a bug report and prints one line, under the code pointers or alone
// (`costLine`). At the session's end hooks/loom-session-memory.mjs hands the
// row to the flusher (`costPost`), where the session ends in the checkout of
// the row it read last and its runs say something that row does not
// (`revised`), under the key that read named, and removes the session's cost
// state whatever it stores (`endCost`).
//
// The line names the shell call timeout a whole run needs where that is more
// than the default. hooks/loom-test-limit.mjs gives a call that starts such a
// run with a shorter one, or with none, that timeout (`callLimit`): a run
// that reaches its call's timeout is moved to the background, and the session
// then spends model requests waiting for it.
//
// What leaves the machine is the file's path in the checkout, a case count
// and seconds, under the repository's id. A path that holds a character
// outside letters, digits and `._/-`, is over 160 characters or is changed by
// the secret redaction is not sent, and neither is a file git does not list
// in the checkout: one of a worktree or a submodule under it, or one it
// ignores (`measured`).

import path from "node:path";
import { envNumber, git, gitToplevel, isDirectory, pathUnder, redactSecrets } from "./loom-client.mjs";
import { heldRow, rowPost } from "./repo-row.mjs";
import { fileRun, isFile, runsWhole } from "./test-gate.mjs";
import { newReport, runCost, seenReport, testReportOn } from "./test-report.mjs";
import { readSessionState, removeFile, sessionStatePath, writeSessionState } from "./tmp-state.mjs";

// A whole run shorter than this is not worth a line in a prompt.
export const MIN_WHOLE_SECONDS = 60;
// A file of one case has no -k selection smaller than itself.
const MIN_WHOLE_TESTS = 2;
// The default timeout of one shell call under Claude Code, and the longest a
// call can ask for by default.
export const CALL_TIMEOUT_SECONDS = 120;
export const MAX_CALL_TIMEOUT_SECONDS = 600;
// The timeout a whole run needs is its measured seconds times this, rounded
// up to a multiple of ten seconds: pytest's clock leaves out the
// interpreter's start, and a busy machine runs slower.
const TIMEOUT_FACTOR = 1.5;
// A run that skipped a larger share of its cases did not run them.
// The report counts an expected failure (xfail) as skipped, the summary line
// does not: a run that outlived its call has the report's count only.
const MAX_SKIPPED_SHARE = 0.1;
// How long before its shell call's hook a run that ended in the call wrote
// its report: pytest writes it when its run ends (`pytest_sessionfinish`),
// before it prints its summary, and the hook starts when the call returns.
const OWN_REPORT_MS = 10_000;
const MAX_PATH = 160;
// The files whose runs a session's state holds, and the filtered runs of each.
const MAX_FILES = 8;
const MAX_SAMPLES = 15;

// The session's runs: `{ pending, dropped, files }`, by each file's absolute
// path. `dropped` is the time by which a run that lost its place as the
// pending one had begun.
const RUNS = "test-cost";
// The repository's row as the session read it last, in the checkout at
// `root`: `{ read, root, repo, asked, row }`, with the repository's id and
// the identity the read named (`heldRow`), which the session's end writes
// to. It is one row: a read in another checkout takes its place. It is
// written at that read alone, and the sweep of day-old state files
// (`sweepStaleStateFiles`) removes it like any other: a session with no
// bug report after that stores nothing.
const ROW = "test-cost-row";

/** `file`, a path in the checkout, when it may be sent, else "". */
function sendable(file) {
  const p = String(file || "");
  const plain = p.length <= MAX_PATH && /^(?!\/)[\w./-]+\.py$/.test(p) && !p.split("/").includes("..");
  return plain && redactSecrets(p) === p ? p : "";
}

/** Two measures of one thing, in whole seconds, differ by more than a
 *  quarter of the stored one, and by more than their rounding. */
export const apart = (seen, stored) => Math.abs(seen - stored) > Math.max(stored / 4, 2);

/** `run` (`fileRun`) with `file`, the absolute path of the file it names, or
 *  null where the command names none that is there. The payload's `cwd` is
 *  the session's folder before the command or after it, so the run's own
 *  `cd` is tried first and then left out. A run is none either when a word
 *  after a long flag names a folder there: pytest ran it too, where the flag
 *  takes no value. */
function located(run, cwd) {
  if (!run) return null;
  const from = [path.resolve(cwd, run.dir), path.resolve(cwd)].find((dir) => isFile(path.resolve(dir, run.path)));
  if (!from || run.values.some((word) => isDirectory(path.resolve(from, word)))) return null;
  return { ...run, file: path.resolve(from, run.path) };
}

/** Whether the report of `cost` (`runCost`) is one a run of `run`'s file
 *  wrote: its first case is in that file. pytest names the file from its
 *  root, a folder at or above the file's. A case that a data-driven suite
 *  reads from a data file names that file, which is no Python file: the
 *  report is then the file's when the case's class is under the file's
 *  module, which pytest names from its root too. A case pytest collected
 *  from a data file itself has that file's path as its class, with `/`
 *  turned into `.` (`tests.test_big.cases.yaml`, `tests/test_big/cases.yaml`):
 *  it is not taken for one the test file read. Nor is any data file where a
 *  folder of the test file's name, less `.py`, stands beside it: a test file
 *  in it has its classes under the same module. */
function ofFile(run, cost) {
  const file = run.file.split(path.sep).join("/");
  if (!cost.file) return false;
  if (cost.file.endsWith(".py")) return file.endsWith(`/${cost.file}`);
  if (isDirectory(run.file.replace(/\.py$/, ""))) return false;
  const klass = `${cost.classname}.`;
  if (klass.startsWith(`${cost.file.replaceAll("/", ".")}.`)) return false;
  const parts = file.replace(/\.py$/, "").split("/");
  return parts.some((_, at) => klass.startsWith(`${parts.slice(at).join(".")}.`));
}

/** Add what `run` cost to `state`: `cost` is `runCost` of the head of the
 *  report it wrote. A report whose first case is in another file is another
 *  run's (`ofFile`). A run counts when no more than `MAX_SKIPPED_SHARE` of
 *  its cases were skipped, and a whole run when no case failed either and
 *  it ran `MIN_WHOLE_TESTS` cases or more: one that ran where its cases
 *  skip, or stopped at a failure, took less. The file is put last, and the
 *  bound drops the one least recently run that is not the one with the
 *  costliest whole run: that run is what the session's end stores. */
function add(state, run, cost) {
  if (!ofFile(run, cost)) return;
  const { [run.file]: seen = {}, ...files } = state.files || {};
  const ran = cost.skipped <= cost.tests * MAX_SKIPPED_SHARE;
  const counts = run.whole && ran && !cost.failed && cost.tests >= MIN_WHOLE_TESTS;
  const whole = counts && cost.seconds > (seen.whole?.seconds ?? -1);
  const next = {
    ...seen,
    ...(whole ? { whole: { tests: cost.tests, seconds: cost.seconds } } : {}),
    ...(run.whole || !ran
      ? {}
      : { filtered: [...(seen.filtered || []), [cost.tests, cost.seconds]].slice(-MAX_SAMPLES) }),
  };
  if (next.whole || next.filtered) files[run.file] = next;
  const held = Object.entries(files);
  const slowest = held.reduce(
    (top, entry) => ((entry[1].whole?.seconds ?? -1) > (top?.[1].whole.seconds ?? -1) ? entry : top),
    null,
  );
  const dropped = held.length > MAX_FILES ? held.find((entry) => entry !== slowest) : null;
  state.files = Object.fromEntries(held.filter((entry) => entry !== dropped));
}

/** Count `report` (`newReport`) for the session's pending run, and say
 *  whether it was that run's: its first case is in the run's file (`ofFile`)
 *  and the run that wrote it began before the pending run's command
 *  returned. pytest began it at the time the file was written less the
 *  suite's seconds. A command that came later, whatever it is and whether or
 *  not a hook saw it, began its run after that. A run of the file that
 *  something else started while the pending run was in its call began before
 *  it too: its report, read with a command that is not that run, is taken
 *  for the pending run's. So did the pytest of a command that stands before
 *  the pending run in its call and ended after the call returned
 *  (`./check.sh; pytest <file>`, where the call times out in the script):
 *  `OWN_REPORT_MS` bounds a report read with its command, not this one. And
 *  so did a run that an earlier call left going and that is no file run
 *  (two paths, a node id, a mark), which left no state: where its first
 *  case is in the file, the pending run is counted with the cases and
 *  seconds of what it ran. A run that began by the time an earlier pending
 *  run had (`dropped`) may be that run, whose report is no later run's. The
 *  pending run is then settled; any other report leaves it pending. */
function settle(state, report) {
  const cost = report ? runCost(report.head) : null;
  const pending = state.pending;
  if (!cost || !pending || !ofFile(pending, cost)) return false;
  const began = report.mtimeMs - cost.time * 1000;
  if (began > pending.at || began <= (state.dropped ?? 0)) return false;
  add(state, pending, cost);
  state.pending = undefined;
  return true;
}

/**
 * Note a shell command the test report was read for: its text, its visible
 * `output`, the `report` when a run wrote it since the session's last read
 * (`newReport`, else null), and the payload's `cwd`.
 *
 * The report is the command's when the command is one pytest run of one test
 * file (`fileRun`) and its output shows pytest's summary with the cases, the
 * failures and the seconds the report holds: a run the option did not reach
 * writes no report, and the one read after it is an earlier run's. The
 * seconds alone do not tell two short runs apart. Nor does the summary where
 * a command before the run printed it (`run.afterSetUpOnly` is false): one
 * that reads the output an earlier run saved (`tail -5 out.txt; pytest
 * <file>`) shows that run's last line, and where its own run outlives the
 * call, the report read is that run's too. That report was written before
 * the command's own run began, and a run that ended in the call wrote its
 * report when it ended (`pytest_sessionfinish`), before it printed the
 * summary: the report of such a command is its own only when it was written
 * no more than `OWN_REPORT_MS` before this read. A report that a command
 * before the run wrote within that time is not told apart from the run's, nor
 * is one an earlier run wrote that shortly before the call returned. Any
 * other report is the pending run's when it is of that run's file and its run
 * began by the time the run's command returned (`settle`), and no run's
 * otherwise. So a run that was put in the background before pytest began is
 * not counted.
 *
 * A run whose output shows no summary may not have ended: it is kept as the
 * session's pending run, with the time its command returned. It is taken
 * to have ended where the report read with it is of its file and no pending
 * run's: the run wrote it in its call, so a command that cut the summary
 * (`| head -30`, `| grep FAILED`) leaves nothing pending. That report is
 * counted for no run, and where an earlier run of the file left it unread
 * the run may still be open, and is then not counted. An open run takes the
 * place of a pending run of another file, whose report is then no run's. An
 * open run of the other kind of the pending run's file drops both: the
 * pending run's report would be counted as the later run's. A run that lost
 * its place may still write its report, so the state keeps the time by which
 * it had begun (`dropped`): the time the replaced run's command returned, or
 * this one's where both are dropped. A report of a run that began by then is
 * no later pending run's (`settle`).
 */
export function noteCommand(sessionId, { command, output, report, cwd }) {
  try {
    const run = located(fileRun(command, output), cwd);
    const state = readSessionState(RUNS, sessionId);
    if (!run && !state.pending) return;
    const cost = report ? runCost(report.head) : null;
    const open = Boolean(run && run.seconds === null);
    // The summary's seconds and the report's are two clocks on one run.
    const own =
      run &&
      !open &&
      cost &&
      (run.afterSetUpOnly || Date.now() - report.mtimeMs <= OWN_REPORT_MS) &&
      run.cases === cost.tests &&
      run.failed === cost.failed &&
      Math.abs(run.seconds - cost.time) <= Math.max(1, run.seconds / 20);
    // The summary counts the skipped cases apart from the expected failures.
    if (own) add(state, run, { ...cost, skipped: run.skipped });
    const settled = !own && settle(state, report);
    // An open run is kept, but for one whose report is read with it: a report
    // of its file that no pending run took says the run ended in its call.
    if (open && (!cost || settled || !ofFile(run, cost))) {
      const pending = state.pending;
      const other = pending && pending.file === run.file && pending.whole !== run.whole;
      if (other) state.dropped = Date.now();
      else if (pending && pending.file !== run.file) state.dropped = pending.at;
      state.pending = other ? undefined : { file: run.file, whole: run.whole, at: Date.now() };
    }
    writeSessionState(RUNS, sessionId, state);
  } catch {
    /* nothing noted */
  }
}

/** At the session's end, before its report is removed: a report written
 *  since the session's last read is counted for the pending run (`settle`).
 *  One bounded read of the session's own file, and no token is read. */
export function settleRun(sessionId) {
  try {
    const state = readSessionState(RUNS, sessionId);
    if (!state.pending) return;
    const seen = seenReport(sessionId);
    settle(state, seen && newReport(sessionId, seen));
    state.pending = undefined;
    writeSessionState(RUNS, sessionId, state);
  } catch {
    /* nothing noted */
  }
}

/** The row's value for the repository whose id is `repo`: one plain-text
 *  claim. It names the repository by the tag a session is told at its start,
 *  so recall in another repository of the namespace does not serve it as
 *  that repository's. */
export function claim(repo, { path: file, tests, seconds, filtered }) {
  const whole = `In the repository tagged repo:${repo}, a whole run of ${file} collects about ${tests} cases and takes about ${seconds} s`;
  return filtered ? `${whole}; a run of it filtered with -k takes about ${filtered} s.` : `${whole}.`;
}

const CLAIM =
  /^In the repository tagged repo:(\w+), a whole run of ([\w./-]+\.py) collects about (\d{1,9}) cases and takes about (\d{1,6}) s(?:; a run of it filtered with -k takes about (\d{1,6}) s)?\.$/;

/** What a row's value claims of the repository whose id is `repo`,
 *  `{ path, tests, seconds, filtered? }`; null for a value that is not
 *  `claim`'s text. */
export function parseClaim(repo, value) {
  const found = typeof value === "string" ? CLAIM.exec(value) : null;
  if (!found || found[1] !== repo || !sendable(found[2])) return null;
  const filtered = found[5] ? { filtered: Number(found[5]) } : {};
  return { path: found[2], tests: Number(found[3]), seconds: Number(found[4]), ...filtered };
}

/** The timeout, in seconds, of a shell call that runs a file whole whose run
 *  was measured at `seconds`. */
export const neededSeconds = (seconds) => Math.ceil((seconds * TIMEOUT_FACTOR) / 10) * 10;

/**
 * The timeout, in ms, to give the shell call of `input` (a Bash tool's input)
 * in the session's folder `cwd`, or 0 to leave the call as it is. A call is
 * given one when each of these holds:
 *
 *   - the session read its repository's row at a bug report (`costLine`), in
 *     the checkout `cwd` is in, and the row's whole run needs a timeout the
 *     line names: more than 120 s and no more than 600 s;
 *   - the command starts a pytest run of the row's file with no selection
 *     (`runsWhole`), in the foreground;
 *   - the call has less than the run needs: its own `timeout`, or with none
 *     the session's default (`BASH_DEFAULT_TIMEOUT_MS`, else 120 s), so a
 *     call is never given a shorter timeout than it had;
 *   - a call can ask for that much (`BASH_MAX_TIMEOUT_MS`, else 600 s).
 *
 * The timeout is the one the line names. A run that names more files, or
 * stands after another command, may still outlast it: the call is then
 * moved to the background at that timeout.
 */
export function callLimit(sessionId, input, cwd, env = process.env) {
  const held = readSessionState(ROW, sessionId);
  const row = held.row;
  if (!row?.path || pathUnder(held.root, cwd) === null || input.run_in_background) return 0;
  const needed = neededSeconds(row.seconds) * 1000;
  const most = envNumber("BASH_MAX_TIMEOUT_MS", MAX_CALL_TIMEOUT_SECONDS * 1000, { min: 1, env });
  if (!(needed > CALL_TIMEOUT_SECONDS * 1000 && needed <= Math.min(most, MAX_CALL_TIMEOUT_SECONDS * 1000))) return 0;
  const has =
    Number(input.timeout) || envNumber("BASH_DEFAULT_TIMEOUT_MS", CALL_TIMEOUT_SECONDS * 1000, { min: 1, env });
  return has < needed && runsWhole(input.command, row.path) ? needed : 0;
}

/** The line a prompt carries. It is made of the claim's parts and never of
 *  the stored text, so a row written by another hand adds no sentence. */
export function renderCost({ path: file, tests, seconds, filtered }) {
  const timeoutSeconds = neededSeconds(seconds);
  const limit =
    timeoutSeconds <= MAX_CALL_TIMEOUT_SECONDS
      ? `the default ${CALL_TIMEOUT_SECONDS * 1000} ms`
      : `the longest a call can ask for, ${MAX_CALL_TIMEOUT_SECONDS * 1000} ms`;
  const closing =
    timeoutSeconds > CALL_TIMEOUT_SECONDS
      ? ` A whole run needs a shell call timeout of about ${timeoutSeconds * 1000} ms, more than ${limit}.`
      : "";
  return (
    `Test cost in this repository (measured in earlier sessions): a whole run of ${file} collects about ${tests} ` +
    `cases and takes about ${seconds} s.` +
    (filtered ? ` A run filtered with -k takes about ${filtered} s.` : "") +
    " Check a change with -k selections of the cases it affects." +
    closing
  );
}

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`, the runner as the id. */
export const costKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/test-cost/pytest` : "");

/**
 * The line for a prompt of a session that has the test report and has not
 * switched it off, in the checkout at `root`, or "": the repository's row,
 * read with `memory.get` by key (bounded by `options.timeoutMs`) and kept in
 * the session's state, a miss too, with the agent that wrote it, the
 * identity the read named and the checkout it was read in. The state keeps
 * one row, the one read last, and a prompt in its checkout sends no read: a
 * session whose folder moved to another checkout reads that one's row in
 * its place, and one whose folder moved back reads the first one's again.
 * `scopeOf()` is asked only for that read, before it is sent:
 * where the process has not resolved the checkout's scope yet, its git
 * calls run then, in the caller's thread. An answer that does not come and
 * an error give no line, and a later prompt asks again. A row gives none
 * whose value is not `claim`'s text, whose whole run is under
 * `MIN_WHOLE_SECONDS`, or whose file the checkout does not hold.
 */
export async function costLine(sessionId, root, scopeOf, options) {
  try {
    if (!testReportOn() || !seenReport(sessionId)) return "";
    const held = await heldRow(ROW, sessionId, root, scopeOf, costKey, parseClaim, options);
    const row = held?.row;
    const printed = row?.path && row.seconds >= MIN_WHOLE_SECONDS && isFile(path.join(root, row.path));
    return printed ? renderCost(row) : "";
  } catch {
    return "";
  }
}

/** The middle of the seconds of the `samples` (`[tests, seconds]`) that ran
 *  fewer cases than the `tests` of the whole file, a second at least;
 *  undefined for none. A -k run that left no case out is no selection. */
function median(samples, tests) {
  const sorted = (samples || [])
    .filter((sample) => sample[0] < tests)
    .map((sample) => sample[1])
    .sort((a, b) => a - b);
  if (!sorted.length) return undefined;
  return Math.max(1, Math.round((sorted[(sorted.length - 1) >> 1] + sorted[sorted.length >> 1]) / 2));
}

/**
 * The claim to store after a session, or null for none. `runs` holds what
 * the session measured, by each file's path in the checkout: `{ whole,
 * filtered }`. `row` is the repository's row: null for none, `{ sha }` for a
 * value that is not `claim`'s text, which is left as it is, and a claim with
 * `gone` set where the checkout no longer holds its file, which any slow
 * whole run then replaces.
 *
 * The row's own file is revised by the session's runs of it: its whole run,
 * where that is more than a quarter and two seconds away from the stored
 * seconds (`apart`), down as well as up, and the middle of its filtered
 * runs, where the row has none or one that far away. Another file takes the
 * row with a whole run of `MIN_WHOLE_SECONDS` or more that is over a quarter
 * longer than the row's file takes.
 */
export function revised(runs, row) {
  if (row && !row.path) return null;
  const stored = row && !row.gone ? row : null;
  let next = null;
  if (stored) {
    const own = runs[stored.path] || {};
    const whole = own.whole && apart(own.whole.seconds, stored.seconds) ? own.whole : stored;
    const filtered = median(own.filtered, whole.tests);
    const kept = filtered && (!stored.filtered || apart(filtered, stored.filtered)) ? filtered : stored.filtered;
    next = { path: stored.path, tests: whole.tests, seconds: whole.seconds, ...(kept ? { filtered: kept } : {}) };
  }
  const [file, seen] =
    Object.entries(runs)
      .filter(([other, run]) => other !== stored?.path && run.whole)
      .sort((a, b) => b[1].whole.seconds - a[1].whole.seconds)[0] || [];
  if (seen && seen.whole.seconds >= MIN_WHOLE_SECONDS && !(next && seen.whole.seconds <= next.seconds * 1.25)) {
    const filtered = median(seen.filtered, seen.whole.tests);
    next = { path: file, ...seen.whole, ...(filtered ? { filtered } : {}) };
  }
  const same = stored && ["path", "tests", "seconds", "filtered"].every((part) => next[part] === stored[part]);
  return same ? null : next;
}

/** What the session measured, by each file's path in the checkout at
 *  `root`, for the files that are still there, may be sent and are the
 *  checkout's own: the ones git lists there, tracked or untracked (one
 *  bounded `git ls-files` for all of them). A file of another checkout under
 *  the root (a worktree, a submodule) and one git ignores are not listed. A
 *  git call that fails keeps none. */
function measured(state, root) {
  const runs = {};
  for (const [file, seen] of Object.entries(state.files || {})) {
    const rel = isFile(file) ? sendable(pathUnder(root, file)) : "";
    if (rel) runs[rel] = seen;
  }
  const paths = Object.keys(runs);
  if (!paths.length) return runs;
  const listed = git(
    ["--literal-pathspecs", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ...paths],
    root,
    { timeoutMs: 1000, raw: true },
  ).split("\0");
  return Object.fromEntries(paths.filter((rel) => listed.includes(rel)).map((rel) => [rel, runs[rel]]));
}

/**
 * The flusher's post that stores what the session measured, or null. Only a
 * session that keeps the row of the checkout of `cwd` stores, a miss
 * included: it knows what it replaces, and where no prompt can read the row
 * no session writes one. The row kept is the one a prompt read last
 * (`costLine`): a session that ends in a checkout whose row it read before
 * the row of another one stores nothing. One `memory.set` follows where
 * `revised` has a claim: a revision of the row as read (`if_match_sha256`,
 * under the row's agent), else a first row (`absent`). It names the key and
 * the repository of that read, from the session's state: a scope resolved
 * again here may name another remote of the checkout, whose key no prompt
 * reads. The value names no file to the server (`files: []`), and its class
 * says a tool measured it. The tag of its kind is `pytest-cost`: the mentor
 * takes a tag with the word `test` in it for a write about tests, and would
 * advise the session's agent to ask the tracker (`tracker_unused`).
 */
export function costPost(sessionId, cwd) {
  try {
    const state = readSessionState(RUNS, sessionId);
    const held = readSessionState(ROW, sessionId);
    const root = held.read && state.files ? gitToplevel(cwd) : "";
    const runs = root && held.root === root ? measured(state, root) : {};
    if (!Object.keys(runs).length) return null;
    const row = held.row?.path ? { ...held.row, gone: !isFile(path.join(root, held.row.path)) } : held.row;
    const next = revised(runs, row);
    if (!next) return null;
    return rowPost(held, claim(held.repo, next), "pytest-cost", [next.path]);
  } catch {
    return null;
  }
}

/** Remove the session's cost state. It goes with the session, as its report
 *  does, whatever the session stores: a resumed session reads the row again. */
export function endCost(sessionId) {
  for (const kind of [RUNS, ROW]) removeFile(sessionStatePath(kind, sessionId));
}
