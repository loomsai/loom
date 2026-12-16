#!/usr/bin/env node
// loom-test-gate — PostToolUse (Bash|PowerShell) and Stop.
//
// PostToolUse, unless LOOM_TEST_GATE says block or off: after a shell command
// that changed files in a loom-indexed repo, ask `code.test_gate` about each
// one and attach a line for a file that has a test of its own: the one
// tracked test file named after it, a test a coverage run measured executing
// the change, or the file itself when it is a test. The line gives that
// test's command, a pytest one written the way the checkout runs pytest
// (`pytestOptions` in lib/test-gate.mjs), and what the index knows of it;
// once per file and once per test per session. It rides the tool result, so
// it costs no model request.
// It is sent only for a runner the checkout configures (`provenRuns` in
// lib/test-gate.mjs), with an interpreter found for pytest, and not after a
// prompt that ends by ruling a test run out; a file with no such test gets
// no line.
// A command that only reads (`readsOnly` in lib/shell-command.mjs) wrote no
// file, so it starts no git process and asks nothing: a file changed out of
// the hooks' sight (a formatter run that names no file) gets its line on the
// next command that names it and may have written, not on a read of it. An
// edit tool's call gets the same line from loom-blast-radius, the one script
// run after those tools.
//
// Stop, only where the install opts in (the `stop_test_gate` option, or
// LOOM_TEST_GATE=stop): if the working tree has uncommitted changes THIS
// SESSION made in a loom-indexed repo, ask `code.test_gate` for the change's
// obligations
// (tests to run, touched definitions measured unexecuted) and block the stop ONCE per
// distinct change with a reason that names them. "This session's" is read
// from the transcript: dirty paths an edit tool targeted or a shell command
// named, written since the session began (by the file's modification time);
// a tree left dirty before the session does not gate a turn that changed
// nothing. Any test run since the session's last code change
// lets the stop pass, whatever it ran and however it went (`testedSince`,
// `lastCodeChange` in lib/test-gate.mjs): the stop is held for a session
// that ran no test since its last code change, and nothing is asked of the
// server for one that ran some. A documentation file changed after the run
// holds nothing. The reason names tests as the edit-time line does: a
// command only for a runner the checkout configures. By default no stop is
// held and nothing is asked at Stop: a held stop costs the session at least
// one more model request.
//
// With LOOM_TEST_GATE=block nothing is named at edit time, and the stop
// passes only when a Claude Code transcript shows the named tests ran on the
// tree as it stands (`runAnswered`); a Codex rollout answers nothing there,
// so its stop blocks. Its reason names the command the stop is held for,
// whatever the checkout configures.
//
// Fail-open everywhere: no token, not an indexed repo, clean tree, nothing
// of the tree touched this session, server down, second stop on the same
// change — the agent stops as normal. Without a transcript path
// LOOM_TEST_GATE=stop holds no stop, and LOOM_TEST_GATE=block takes the whole
// dirty tree as the change.
// LOOM_TEST_GATE=off disables both; LOOM_TEST_GATE_DEPTH (1-3) sets the hops.

import crypto from "node:crypto";
import {
  gateMode,
  git,
  gitToplevel,
  planeEnabled,
  postBounded,
  readStdinJson,
  DIFF_ARGS,
  diffHeaders,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { cachedUnindexed, resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { offView } from "../lib/session-switches.mjs";
import { commandText, normalizeToolName, readsOnly } from "../lib/shell-command.mjs";
import { readSessionState, writeSessionState } from "../lib/tmp-state.mjs";
import { readAllLines } from "../lib/transcript.mjs";
import {
  adviceFiles,
  adviceLines,
  advicePayload,
  checkoutPython,
  commentOnlyDiff,
  decideBlock,
  gateDepth,
  gatePayload,
  gateSignature,
  lastCodeChange,
  newestChange,
  provenRuns,
  renderGate,
  runAnswered,
  sessionScope,
  sessionStart,
  testedSince,
  testsIn,
  writtenSince,
} from "../lib/test-gate.mjs";

const MODE = planeEnabled("code") ? gateMode() : "off";
const DEPTH = gateDepth();
const AFTER_TOOL = process.argv[2] === "PostToolUse";

/** After a shell command: the line for the files it changed, or null. */
async function advise(payload, token) {
  const tool = normalizeToolName(payload.tool_name);
  if (tool !== "Bash" && tool !== "PowerShell") return null;
  const cwd = payload.cwd || process.cwd();
  // This runs after every shell command: one that only reads wrote no file, and
  // a checkout already known to have no index has no tests to name. Neither costs a git call.
  if (readsOnly(commandText(payload.tool_input)) || cachedUnindexed(cwd)) return null;
  const { root, files } = adviceFiles(payload, { cwd });
  if (!files.length) return null;
  const repo = await resolveIndexedRepo(root, { consumer: "claude-code-testgate" });
  if (!repo.indexed) return null;
  const lines = await adviceLines(payload, files, { root, repo, token, depth: DEPTH });
  return advicePayload(lines.map((l) => l.text).join("\n"));
}

async function main() {
  // After a tool call only a mode that names tests has work; at Stop only one that holds stops.
  if (MODE === "off" || (AFTER_TOOL ? MODE === "block" : MODE === "advise")) {
    scheduleExit(0);
    return;
  }
  const token = resolveToken();
  if (!token) {
    scheduleExit(0);
    return;
  }
  const payload = await readStdinJson();
  // Off the record: no lookup (Codex starts this hook itself).
  if (offView(payload).off) {
    scheduleExit(0);
    return;
  }
  if (AFTER_TOOL) {
    const advice = await advise(payload, token);
    scheduleExit(0);
    return advice;
  }
  // A Stop fired by our own block must never block again.
  if (payload.stop_hook_active) {
    scheduleExit(0);
    return;
  }

  const cwd = payload.cwd || process.cwd();
  const root = gitToplevel(cwd);
  if (!root) {
    scheduleExit(0);
    return;
  }
  // -z: paths as the file system names them, where git would quote one.
  const dirty = git(["diff", "--name-only", "-z", "HEAD"], root, { timeoutMs: 2000, raw: true })
    .split("\0")
    .filter(Boolean);
  if (!dirty.length) {
    scheduleExit(0);
    return;
  }
  // Only what this session touched; no transcript → the whole dirty tree.
  const transcript = payload.transcript_path || "";
  const rows = transcript ? readAllLines(transcript) : [];
  const changed = transcript ? writtenSince(root, sessionScope(dirty, rows, { root, cwd }), sessionStart(rows)) : dirty;
  if (!changed.length) {
    scheduleExit(0);
    return;
  }
  // `stop` holds the stop of a session whose transcript shows no test run since its last code change.
  if (MODE === "stop" && (!transcript || testedSince(rows, lastCodeChange(root, changed)))) {
    scheduleExit(0);
    return;
  }
  const repo = await resolveIndexedRepo(root, { consumer: "claude-code-testgate" });
  if (!repo.indexed) {
    scheduleExit(0);
    return;
  }

  const diff = git(["diff", ...DIFF_ARGS, "--unified=0", "HEAD", "--", ...changed], root, {
    timeoutMs: 2000,
    raw: true,
  });
  // A comment- or whitespace-only change owes no test.
  if (commentOnlyDiff(diff)) {
    scheduleExit(0);
    return;
  }
  const diffHash = crypto.createHash("sha1").update(diff).digest("hex").slice(0, 16);
  const decision = decideBlock(readSessionState("testgate", payload.session_id), gateSignature(changed, diffHash));
  if (!decision.block) {
    scheduleExit(0);
    return;
  }

  const gate = await postBounded(
    "code.test_gate",
    {
      org: repo.org,
      namespace: repo.namespace,
      files: changed.slice(0, 50),
      diff: diffHeaders(diff, 200_000),
      depth: DEPTH,
      consumer: "claude-code-testgate",
    },
    { token, serverUrl: resolveServerUrl() },
  );
  const testExists = testsIn(root);
  // The newest file time among the uncommitted and untracked files.
  const lastModified = () => {
    const untracked = git(["ls-files", "-z", "--others", "--exclude-standard"], root, {
      timeoutMs: 2000,
      raw: true,
      fallback: null,
    });
    return newestChange(root, untracked === null ? null : [...dirty, ...untracked.split("\0").filter(Boolean)]);
  };
  if (runAnswered(gate, rows, { root, cwd, testExists, lastModified })) {
    scheduleExit(0);
    return;
  }
  // An answered stop returned above, so it keeps the change's one block.
  writeSessionState("testgate", payload.session_id, decision.cache);
  // The reason names a command only for a runner the checkout configures, except
  // where the stop passes on that command alone: `block` holds for the run it names.
  const named = gate && MODE !== "block" ? { ...gate, tests: provenRuns(gate.tests, root) } : gate;
  const needsPython = (named?.tests || []).some((t) => /^pytest(\s|$)/.test(String(t?.run || "")));
  scheduleExit(0);
  return gatePayload(renderGate(named, { python: needsPython ? checkoutPython(root) : undefined, testExists }));
}

runHookMain(main);
