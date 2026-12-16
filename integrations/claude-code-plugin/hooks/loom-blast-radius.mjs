#!/usr/bin/env node
// loom-blast-radius — PostToolUse (Edit|Write|MultiEdit).
//
// After the agent edits a file in a loom-indexed repository, diff that file
// against HEAD, ask `code.impact` (diff shape, depth 1) what the touched
// symbols reach, and inject ONE line: callers, tests reaching the change, and
// the co-change partners this session has not touched. The line lands while
// the agent is still in the edit, which is when a missed sibling file is
// cheap to fix.
//
// The test gate's edit-time line rides the same context: the first edit of a
// file this session also asks `code.test_gate` for the file's tests and, when
// one of them is the file's own test with a runner the checkout configures,
// names its command (lib/test-gate.mjs), in place of the radius's own count
// of tests. This script is the only one run after an edit tool, so an edit
// gets one line.
// LOOM_TEST_GATE=block or off leaves the radius alone.
//
// The same diff outline goes to run.intent, which records the symbols the
// edit touches and the files that call them under the session's run, and
// answers the other active runs that change a symbol this edit changes or one
// this file calls, or edit a file that calls a symbol this edit changes: each
// such overlap is told once per run, after the line (lib/run-intent.mjs).
// The runs on the same file were told before the edit. That part is the run
// ledger's: it runs with LOOM_BLAST_RADIUS=off too, while the server
// advertises run intents, and waits at most 800 ms. Once the session went
// off the record it sends nothing: the file's diff against HEAD can hold a
// change made while it was off, which run.intent would store. The run's
// report step records the file's path alone then.
//
// Fail-open everywhere: no token, not an indexed repo, untracked file, empty
// diff, server slow → nothing is printed. Each request is bounded (3 s) and
// they go out together. The same touched-symbol set for a file is reported
// once per session.
//
//   LOOM_BLAST_RADIUS=off        disable the radius; the test line stays
//   LOOM_BLAST_MAX_NAMES=5       callers named inline
//   LOOM_BLAST_DEPTH=1           impact depth (1 or 2)
//   LOOM_BLAST_PER_HOP=50        impacted rows requested per hop (counts stay exact)

import fs from "node:fs";
import path from "node:path";
import {
  gateAdvises,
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
  envSwitch,
} from "../lib/loom-client.mjs";
import { relativeForLookup, targetPath } from "../lib/file-context.mjs";
import { resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { readRunFlags } from "../lib/run-flags.mjs";
import { runLedgerEnabled } from "../lib/run-hook.mjs";
import { radiusWarning } from "../lib/run-intent.mjs";
import { readSessionState, writeSessionState } from "../lib/tmp-state.mjs";
import { blastPayload, blastSignature, decideEmit, impactBody, renderBlast } from "../lib/blast-radius.mjs";
import { offView } from "../lib/session-switches.mjs";
import { adviceFiles, adviceLines } from "../lib/test-gate.mjs";

const CODE = planeEnabled("code");
const ENABLED = CODE && envSwitch("LOOM_BLAST_RADIUS", true);
const ADVISE = CODE && gateAdvises();
// The edit's run.intent is the run ledger's, in an indexed checkout.
const INTENT = CODE && planeEnabled("ledger") && runLedgerEnabled();
const MAX_NAMES = Number(process.env.LOOM_BLAST_MAX_NAMES || 5);
const DEPTH = Math.min(2, Math.max(1, Number(process.env.LOOM_BLAST_DEPTH || 1)));
const PER_HOP = Math.min(500, Math.max(1, Number(process.env.LOOM_BLAST_PER_HOP || 50)));
const TOOLS = new Set(["Edit", "Write", "MultiEdit", "apply_patch"]);

async function main() {
  if (!ENABLED && !ADVISE && !INTENT) {
    scheduleExit(0);
    return;
  }
  const token = resolveToken();
  if (!token) {
    scheduleExit(0);
    return;
  }
  const serverUrl = resolveServerUrl();
  // The intent part has nothing to do against a server that does not serve
  // run.intent: one small file read, before any git call.
  const intent = INTENT && readRunFlags(serverUrl).intent.served;
  if (!ENABLED && !ADVISE && !intent) {
    scheduleExit(0);
    return;
  }

  const payload = await readStdinJson();
  // Off the record: no lookup (Codex starts this hook itself). Once the
  // session went off, no diff goes to run.intent (see the header).
  const view = offView(payload);
  const diffIntent = intent && !view.everOff;
  if (!TOOLS.has(String(payload.tool_name || "")) || view.off || (!ENABLED && !ADVISE && !diffIntent)) {
    scheduleExit(0);
    return;
  }
  const file = targetPath(payload.tool_name, payload.tool_input);
  if (!file) {
    scheduleExit(0);
    return;
  }

  const cwd = payload.cwd || process.cwd();
  const root = gitToplevel(cwd);
  if (!root) {
    scheduleExit(0);
    return;
  }
  const rel = relativeForLookup(root, file, cwd);
  if (!rel || (rel === path.basename(file) && !fs.existsSync(path.join(root, rel)))) {
    scheduleExit(0);
    return;
  }

  const repo = await resolveIndexedRepo(root, { consumer: "claude-code-blast" });
  if (!repo.indexed) {
    scheduleExit(0);
    return;
  }

  // The session's edits to this file, as the index will see them: post-image
  // line numbers, no context lines to subtract. Untracked = nothing depends
  // on it yet; empty = the edit was a no-op or already committed. The outline is
  // sent in its place; with no `+++` path in it (a mode-only change, a binary file,
  // a header dropped for a line end) the server has nothing to read.
  const diff =
    ENABLED || diffIntent
      ? git(["diff", ...DIFF_ARGS, "--unified=0", "HEAD", "--", rel], root, { timeoutMs: 2000, raw: true })
      : "";
  const outline = diffHeaders(diff, 200_000);
  const changed = /^\+\+\+ /m.test(outline);
  const files = ADVISE ? adviceFiles(payload, { root, cwd }).files : [];
  const [impact, advice, overlaps] = await Promise.all([
    ENABLED && changed
      ? postBounded("code.impact", impactBody(repo, outline, { depth: DEPTH, perHop: PER_HOP }), { token, serverUrl })
      : null,
    files.length ? adviceLines(payload, files, { root, repo, token }) : [],
    diffIntent && changed ? radiusWarning(payload, { file, rel, outline, root, token, serverUrl }) : "",
  ]);

  let blast = "";
  if (impact) {
    const touchedPaths = git(["diff", "--name-only", "HEAD"], root, { timeoutMs: 2000 })
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);
    const decision = decideEmit(readSessionState("blast", payload.session_id), rel, blastSignature(rel, impact));
    writeSessionState("blast", payload.session_id, decision.cache);
    // A test line for this file names a command, so the radius does not count tests too.
    const named = advice.some((a) => a.rel === rel);
    if (decision.emit) blast = renderBlast(rel, impact, { maxNames: MAX_NAMES, touchedPaths, tests: !named });
  }
  const line = [blast, advice.map((a) => a.text).join("\n")].filter(Boolean).join(" ");
  const text = [line, overlaps].filter(Boolean).join("\n");
  scheduleExit(0);
  return text ? blastPayload(text) : undefined;
}

runHookMain(main);
