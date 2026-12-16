// The test report: why a pytest run failed, for a session that cut the run's
// output. A session pipes pytest into `tail` and sees the totals without the
// exception text, then spends a model request on running the same tests again
// to read it. So the SessionStart hook has pytest write a result file on every
// run of the session, through the option added to PYTEST_ADDOPTS in the
// session's shell, and hooks/loom-test-report.mjs adds a digest of that file
// to the result of the command that wrote it.
//
// The digest sends nothing to the server. The result file is the session's
// own, owner-only, in the temp folder the hooks keep their state in. What a
// run cost is read from the file's head (`runCost`); lib/test-cost.mjs keeps
// it for the session and hands it to memory at the session's end.

import fs from "node:fs";
import path from "node:path";

import { appendEnvLine } from "./env-file.mjs";
import { hookClient } from "./hook-client.mjs";
import {
  agentMode,
  envSwitch,
  gitToplevel,
  pathUnder,
  planeEnabled,
  promptContextOn,
  resolveToken,
} from "./loom-client.mjs";
import { configuresPytest, pytestAddopts } from "./test-gate.mjs";
import { readSessionState, removeFile, sessionStatePath, writePrivateFile, writeSessionState } from "./tmp-state.mjs";

/** What marks the line the plugin wrote in the session's shell file. */
const MARKER = "# loom test report";
// A larger report is not read past its head: a hook's read is bounded.
const MAX_REPORT_BYTES = 2 * 1024 * 1024;
// The head holds the first testsuite's tag and the first testcase's.
const HEAD_BYTES = 4096;
const MAX_GROUPS = 3;
const MAX_REASON = 200;
const MAX_ID = 160;
// How much of a failure's message is made into its one line.
const MESSAGE_HEAD = 4000;
// How much of a failure's text is read for its last frames, and how many of
// them are looked up in the checkout.
const TEXT_TAIL = 64 * 1024;
const MAX_FRAMES = 24;

/** Whether the session gets the test report: LOOM_TEST_REPORT, else the
 *  `test_report` option, else on. */
export function testReportOn(env = process.env) {
  return envSwitch("LOOM_TEST_REPORT", envSwitch("CLAUDE_PLUGIN_OPTION_TEST_REPORT", true, env), env);
}

/** Whether the session is told its repository's command conventions
 *  (lib/command-flags.mjs) and command cost (lib/command-cost.mjs): the test
 *  report's switch is on, the client is Claude Code, whose launcher reads
 *  the shell commands, and the host is not
 *  Windows, where a `cd` names a folder by a path that library does not
 *  resolve. */
export const conventionsOn = () => testReportOn() && hookClient() === "claude-code" && process.platform !== "win32";

/** Whether a session's shell commands are counted for them: it is told them,
 *  a prompt of it can read the row (the prompt's context is not off), its end
 *  stores the row (the memory plane runs and session memory is not switched
 *  off) and it has a credential. The session's start and the launcher both
 *  ask this. */
export const countsRuns = () =>
  conventionsOn() &&
  promptContextOn() &&
  planeEnabled("memory") &&
  envSwitch("LOOM_SESSION_MEMORY", true) &&
  Boolean(agentMode() || resolveToken());

/** The result file pytest writes for the session. */
export function reportPath(sessionId, opts = {}) {
  return sessionStatePath("pytest-report", sessionId, { ...opts, ext: ".xml" });
}

/** The line for the session's shell that has every pytest run write `file`.
 *  It adds the options to the ones the session has, and only where the
 *  command can write the file and the file is this user's own and no link: a
 *  sandboxed command cannot write it, pytest ends in an error on a result
 *  file it cannot write, and it would write through a link another user left
 *  at the name. `junit_family=xunit1` is the family pytest's `record_property`
 *  and `record_xml_attribute` fixtures accept: with a result file in the
 *  default one they warn, and a checkout that turns warnings into errors
 *  fails the test. */
export function envLine(file) {
  const own = `[ -w "${file}" ] && [ -O "${file}" ] && [ ! -L "${file}" ]`;
  return `if ${own}; then export PYTEST_ADDOPTS="\${PYTEST_ADDOPTS:+$PYTEST_ADDOPTS }--junitxml=${file} -o junit_family=xunit1"; fi  ${MARKER}`;
}

/** Whether a session in the checkout at `root` gets the option that writes
 *  `file`: the switch is on, the client names a file for the session's shell
 *  (Claude Code's CLAUDE_ENV_FILE), which a POSIX shell reads, the checkout
 *  configures pytest at its root or in its tests folder, neither its
 *  `addopts` nor the session's PYTEST_ADDOPTS names a result file or turns
 *  the plugin that writes one off, and the path needs no quoting. */
export function wantsReport({ root, env = process.env, platform = process.platform, file }) {
  if (!testReportOn(env) || platform === "win32" || !env.CLAUDE_ENV_FILE) return false;
  if (!/^[A-Za-z0-9_./-]+$/.test(String(file || ""))) return false;
  // A name in the folder pytest reads its settings for: the root's, and the tests folder's.
  const folders = ["x", "tests/x", "test/x"];
  if (!folders.some((p) => configuresPytest(root, p))) return false;
  const options = [env.PYTEST_ADDOPTS || "", ...folders.map((p) => pytestAddopts(root, p))];
  return !options.some((text) => /junit-?xml/.test(text));
}

/** Set the session of `payload` up for the report, where it gets one
 *  (`wantsReport`) and its pytest has not refused the option: create the
 *  result file, owner-only, add the line to the file the client names for the
 *  session's shell unless it holds it (the hook also runs at a resume and
 *  after a compaction), and note the empty file as the one the session has
 *  seen. True when the session is set up; any failure leaves it without the
 *  report. */
export function startReport(payload, { env = process.env, platform = process.platform } = {}) {
  try {
    const sessionId = payload?.session_id;
    // Before the checkout is looked up: a client that names no file gets no git call.
    if (!sessionId || !env.CLAUDE_ENV_FILE) return false;
    if (readSessionState("test-report", sessionId).refused) return false;
    const cwd = payload.cwd || process.cwd();
    const file = reportPath(sessionId);
    if (!wantsReport({ root: gitToplevel(cwd) || cwd, env, platform, file })) return false;
    writePrivateFile(file, "");
    if (!appendEnvLine(env.CLAUDE_ENV_FILE, envLine(file))) return false;
    const st = fs.statSync(file);
    return writeSessionState("test-report", sessionId, { mtimeMs: st.mtimeMs, size: st.size });
  } catch {
    return false;
  }
}

/** The result file the session last saw, `{ mtimeMs, size }`; null for a
 *  session that was not set up for the report, whose pytest refused the
 *  option, or whose report has ended. */
export function seenReport(sessionId) {
  const seen = readSessionState("test-report", sessionId);
  return typeof seen.mtimeMs === "number" ? seen : null;
}

/** The session's report when a run wrote it since the session saw it as
 *  `seen`: `{ xml, head, mtimeMs }`, with "" as `xml` for a report over the
 *  read bound, its first `HEAD_BYTES` as `head` and the time it was written,
 *  and the file noted as seen. null when no run wrote it, or the file is not
 *  this user's regular file. */
export function newReport(sessionId, seen) {
  let fd;
  try {
    const c = fs.constants;
    fd = fs.openSync(reportPath(sessionId), c.O_RDONLY | (c.O_NOFOLLOW ?? 0) | (c.O_NONBLOCK ?? 0));
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.nlink !== 1) return null;
    if (typeof process.getuid === "function" && st.uid !== process.getuid()) return null;
    if (st.mtimeMs === seen.mtimeMs && st.size === seen.size) return null;
    writeSessionState("test-report", sessionId, { mtimeMs: st.mtimeMs, size: st.size });
    const large = st.size > MAX_REPORT_BYTES;
    const buf = Buffer.alloc(large ? HEAD_BYTES : st.size);
    const text = buf.toString("utf8", 0, fs.readSync(fd, buf, 0, buf.length, 0));
    return { xml: large ? "" : text, head: text.slice(0, HEAD_BYTES), mtimeMs: st.mtimeMs };
  } catch {
    return null;
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
  }
}

/** End the session's report: the line adds the option only where the result
 *  file can be written, so with the file gone no later command gets it. The
 *  note of a refusal stays for a resume of the session, until the stale
 *  sweep. */
export function endReport(sessionId) {
  if (!sessionId) return;
  removeFile(reportPath(sessionId));
  if (!readSessionState("test-report", sessionId).refused) removeFile(sessionStatePath("test-report", sessionId));
}

/** End the report of a session whose pytest refused the option, and note the
 *  refusal: no later start of the session sets the report up again. */
export function refuseReport(sessionId) {
  removeFile(reportPath(sessionId));
  writeSessionState("test-report", sessionId, { refused: true });
}

/** True when the visible output of a test command names a failure's reason:
 *  one of pytest's error lines, or short-summary lines with their messages,
 *  none of them cut. pytest cuts a summary line's message to the terminal's
 *  width, 80 columns in a pipe, and ends a cut one with `...`. */
export function shownAlready(output) {
  const text = String(output ?? "");
  if (/^E\s/m.test(text)) return true;
  const reasons = text.match(/^(?:FAILED|ERROR) \S+ - .*$/gm) || [];
  return reasons.length > 0 && !reasons.some((line) => line.trimEnd().endsWith("..."));
}

/** What the session saw of the shell command of `payload`: its output
 *  streams, and the error text of a call that failed. */
export function visibleOutput(payload) {
  const r = payload.tool_response;
  const parts = typeof r === "string" ? [r] : r && typeof r === "object" ? [r.stdout, r.stderr, r.output] : [];
  return [...parts, payload.error].filter((part) => typeof part === "string").join("\n");
}

/** True when `output` shows a pytest refusing the option that writes `file`. */
export function showsRefusal(output, file) {
  const text = String(output ?? "");
  return text.includes("unrecognized arguments:") && text.includes(`--junitxml=${file}`);
}

/** True when the pytest of `command` refuses the option that writes `file`:
 *  the command turns off the pytest plugin that takes it (`-p no:junitxml`,
 *  read as that option's value and not where the command only mentions it),
 *  which is all that tells where the refusal's text was cut, or `output`
 *  shows the refusal. */
export function rejectsOption(command, output, file) {
  return /(?<![\w-])-p\s*["']?no:junitxml\b/.test(String(command ?? "")) || showsRefusal(output, file);
}

/** The hook's answer after a tool call of `payload`'s event: additional
 *  context only, never a decision; null for no text. */
export function reportContext(payload, text) {
  const event = payload.hook_event_name === "PostToolUseFailure" ? "PostToolUseFailure" : "PostToolUse";
  return text ? { hookSpecificOutput: { hookEventName: event, additionalContext: text } } : null;
}

// --- the digest ---------------------------------------------------------------

const ENTITIES = { quot: '"', apos: "'", lt: "<", gt: ">", amp: "&" };

function decode(text) {
  return text.replace(/&(#x[0-9a-f]+|#\d+|quot|apos|lt|gt|amp);/gi, (all, name) => {
    if (name[0] !== "#") return ENTITIES[name.toLowerCase()];
    const code = /^#x/i.test(name) ? parseInt(name.slice(2), 16) : parseInt(name.slice(1), 10);
    return code <= 0x10ffff ? String.fromCodePoint(code) : all;
  });
}

// The scan reads each character of the file once and stops at a tag that
// does not end, so its time is in proportion to the file's size whatever the
// file holds: a test can write the file, and a hook cannot be interrupted.

/** The start tags named `name` in `xml`, in order: `{ attrs, end }`, the
 *  text between the name and the closing `>` and the index after it. A quoted
 *  value may hold `>`. Throws at a tag that does not end. */
function* startTags(xml, name) {
  const open = `<${name}`;
  let pos = 0;
  for (let at = xml.indexOf(open); at >= 0; at = xml.indexOf(open, pos)) {
    const start = at + open.length;
    pos = start;
    // `<testsuites` is no `<testsuite`.
    if (!/[\s/>]/.test(xml[start] || "")) continue;
    let quote = "";
    let end = start;
    for (; end < xml.length; end++) {
      const ch = xml[end];
      if (quote) quote = ch === quote ? "" : quote;
      else if (ch === '"' || ch === "'") quote = ch;
      else if (ch === ">") break;
    }
    if (end >= xml.length) throw new Error("a tag does not end");
    pos = end + 1;
    yield { attrs: xml.slice(start, end), end: pos };
  }
}

/** The attributes of a start tag, decoded, by name. A name starts only where
 *  no name character is before it, so a long run that no `=` follows is read
 *  once, not once from each of its characters. */
function attributes(attrs) {
  const out = {};
  const pair = /(?<![\w:.-])([\w:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  for (const m of attrs.matchAll(pair)) out[m[1]] ??= decode(m[2] ?? m[3]);
  return out;
}

/** The totals and the failed testcases of result file `xml`, in its order;
 *  null for text that is no result file. Throws on one that ends early. */
function scan(xml) {
  if (!/<\/testsuites?>\s*$/.test(xml.slice(-64))) return null;
  const totals = { tests: 0, failures: 0, errors: 0, skipped: 0 };
  let suites = 0;
  for (const { attrs } of startTags(xml, "testsuite")) {
    const has = attributes(attrs);
    for (const name of Object.keys(totals)) totals[name] += Number(has[name]) || 0;
    suites += 1;
  }
  if (!suites) return null;
  const failed = [];
  let from = 0;
  for (const test of startTags(xml, "testcase")) {
    // A test's tag inside the last test's element is none of the file's.
    if (test.end <= from || test.attrs.endsWith("/")) continue;
    from = xml.indexOf("</testcase>", test.end);
    if (from < 0) throw new Error("a testcase does not end");
    // The element's own text: each of the two searches reads it once.
    const body = xml.slice(test.end, from);
    const found = ["failure", "error"]
      .map((kind) => ({ kind, tag: startTags(body, kind).next().value }))
      .filter(({ tag }) => tag)
      .sort((a, b) => a.tag.end - b.tag.end)[0];
    if (!found) continue;
    const close = body.indexOf(`</${found.kind}>`, found.tag.end);
    const has = attributes(test.attrs);
    failed.push({
      id: [has.classname, has.name].filter(Boolean).join("::"),
      error: found.kind === "error",
      message: attributes(found.tag.attrs).message || "",
      text: found.tag.attrs.endsWith("/") || close < 0 ? "" : body.slice(found.tag.end, close),
    });
  }
  return { totals, failed };
}

/** What the run that wrote a result file cost, from the file's `head`: the
 *  first testsuite's case count, its seconds to the nearest one and as
 *  written (`time`), how many cases failed or ended in an error, how many
 *  were skipped (pytest counts them as cases, and an expected failure among
 *  the skipped), and the file and the class of its first testcase ("" where
 *  the head holds none). pytest names the file in the family the option sets:
 *  where the case is defined, which for a case a suite reads from a data file
 *  is that file. The class starts with the module of the test file that
 *  collected the case. null for a head with no whole testsuite tag, no case or
 *  no time. */
export function runCost(head) {
  const first = (text, name) => {
    try {
      return startTags(text, name).next().value;
    } catch {
      return undefined;
    }
  };
  const xml = String(head ?? "");
  const suite = first(xml, "testsuite");
  if (!suite) return null;
  const has = attributes(suite.attrs);
  const tests = Number(has.tests);
  const seconds = Number(has.time);
  if (!Number.isInteger(tests) || tests < 1 || !has.time || !Number.isFinite(seconds) || seconds < 0) return null;
  const testcase = first(xml.slice(suite.end), "testcase");
  const named = testcase ? attributes(testcase.attrs) : {};
  return {
    tests,
    seconds: Math.round(seconds),
    time: seconds,
    failed: (Number(has.failures) || 0) + (Number(has.errors) || 0),
    skipped: Number(has.skipped) || 0,
    file: named.file || "",
    classname: named.classname || "",
  };
}

/** `text` as one line: its lines trimmed and joined by `; `, by a space after
 *  one that ends in a colon. */
function oneLine(text) {
  return String(text)
    .slice(0, MESSAGE_HEAD)
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .reduce((all, line) => (all ? `${all}${all.endsWith(":") ? " " : "; "}${line}` : line), "");
}

/** Why testcase `f` failed, as one line: its message, and for an error at
 *  collection, whose message names no cause, the last of pytest's error lines
 *  in its text, else the text's first line. */
function reason(f) {
  if (!f.error || f.message !== "collection failure")
    return oneLine(f.message) || oneLine(decode(f.text).split("\n")[0]);
  const lines = decode(f.text).split("\n");
  const cause = lines.findLast((line) => /^E\s+\S/.test(line));
  return `error at collection: ${oneLine(cause ? cause.replace(/^E\s+/, "") : lines[0])}`;
}

/** `path:line` of the last frame of failure text `text` whose file is one of
 *  the checkout at `root` and no installed package's; "" when there is none.
 *  pytest names a path from the folder it ran in. */
function raisedIn(text, root, cwd) {
  const frames = [...text.slice(-TEXT_TAIL).matchAll(/^([^\s:][^\n:]*):(\d+):(?: |$)/gm)].slice(-MAX_FRAMES).reverse();
  for (const [, file, line] of frames) {
    for (const base of new Set([cwd, root])) {
      const rel = pathUnder(root, path.resolve(base, file));
      if (!rel || /(?:^|\/)(?:site|dist)-packages\//.test(rel)) continue;
      if (fs.statSync(path.join(root, rel), { throwIfNoEntry: false })?.isFile()) return `${rel}:${line}`;
    }
  }
  return "";
}

const cut = (text, max) => (text.length <= max ? text : `${text.slice(0, max - 1)}…`);
const more = (n) => `and ${n} more distinct failure${n === 1 ? "" : "s"}`;

/** The totals line: what pytest's own summary counts, in its order. */
function totalsLine({ tests, failures, errors, skipped }) {
  const parts = [
    [failures, "failed"],
    [tests - failures - errors - skipped, "passed"],
    [skipped, "skipped"],
    [errors, errors === 1 ? "error" : "errors"],
  ];
  return parts
    .filter(([n]) => n > 0)
    .map(([n, word]) => `${n} ${word}`)
    .join(", ");
}

/**
 * What a session that cut a test run's output needs from result file `xml`
 * (JUnit XML, as pytest writes it): the totals of the run, named as the
 * session's last since a hook cannot tell which command started it, then the
 * failures grouped by reason, the most frequent first, each with its first
 * test and, for a file of the checkout at `root`, where it was raised. At
 * most `max` characters and three groups; the others are counted. `redact`
 * is applied to what is shown before it is cut. "" for a run with no failure,
 * for text that is no whole result file, and for anything that goes wrong.
 */
export function digest(xml, { root = "", cwd = root, max = 700, redact = (text) => text } = {}) {
  try {
    const run = scan(String(xml ?? ""));
    if (!run?.failed.length) return "";
    const groups = new Map();
    for (const f of run.failed) {
      const why = reason(f);
      const group = groups.get(why) || { why, first: f, count: 0 };
      group.count += 1;
      groups.set(why, group);
    }
    const ordered = [...groups.values()].sort((a, b) => b.count - a.count);
    const counted = run.failed.length > 1;
    let text = `Loom test report, the session's last pytest run: ${totalsLine(run.totals)}.`;
    const places = new Set();
    let shown = 0;
    for (const group of ordered.slice(0, MAX_GROUPS)) {
      const left = ordered.length - shown - 1;
      const room = max - text.length - (left ? more(left).length + 1 : 0);
      const place = root ? raisedIn(decode(group.first.text), root, cwd) : "";
      const lines =
        `\n- ${counted ? `${group.count}x ` : ""}${cut(redact(group.why), MAX_REASON)}` +
        `\n  first: ${cut(redact(group.first.id), MAX_ID)}`;
      if (lines.length > room) break;
      text += lines;
      // A place is named once, and only where it fits.
      if (place && !places.has(place) && lines.length + place.length + 14 <= room) {
        text += `\n  raised in ${place}`;
        places.add(place);
      }
      shown += 1;
    }
    if (shown < ordered.length) text += `\n${more(ordered.length - shown)}`;
    return text.slice(0, max);
  } catch {
    return "";
  }
}
