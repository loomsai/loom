import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { noteHookRan, notePromptUnrecorded, noteToolRan, untrustedHooks } from "../lib/hook-trust.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { sessionStatePath, sweepStaleStateFiles } from "../lib/tmp-state.mjs";
import { hostEnv } from "./host-env.mjs";

const CODEX_HOOKS = JSON.parse(
  fs.readFileSync(fileURLToPath(new URL("../../codex-plugin/hooks/hooks.json", import.meta.url)), "utf8"),
);
const PROMPT_SCRIPTS = ["loom-session-switch.mjs", "loom-run.mjs", "loom-prompt-recall.mjs", "loom-prompt-pack.mjs"];
const HOUR = 3600 * 1000;

function home(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-trust-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return { HOME: dir };
}

const marker = (env, script, event = "UserPromptSubmit") => durablePath("hooks", `codex-${script}-${event}`, { env });
const ranAt = (env, script, ms, event = "UserPromptSubmit") => {
  noteHookRan(script, event, "codex", { env, now: ms });
  fs.utimesSync(marker(env, script, event), new Date(ms), new Date(ms));
};

test("only a Codex hook leaves a marker, touched at most every ten minutes", (t) => {
  const env = home(t);
  noteHookRan("loom-run.mjs", "SessionEnd", "claude-code", { env });
  assert.equal(fs.existsSync(marker(env, "loom-run.mjs", "SessionEnd")), false);
  const now = Date.now();
  noteHookRan("loom-run.mjs", "SessionEnd", "codex", { env, now });
  const file = marker(env, "loom-run.mjs", "SessionEnd");
  assert.equal(fs.readFileSync(file, "utf8"), "");
  assert.equal(fs.existsSync(marker(env, "loom-run.mjs")), false, "one marker per event");
  const old = new Date(now - 5 * 60 * 1000);
  fs.utimesSync(file, old, old);
  noteHookRan("loom-run.mjs", "SessionEnd", "codex", { env, now });
  assert.ok(Math.abs(fs.statSync(file).mtimeMs - old.getTime()) < 2, "touched five minutes ago: left alone");
  noteHookRan("loom-run.mjs", "SessionEnd", "codex", { env, now: now + 20 * 60 * 1000 });
  assert.ok(fs.statSync(file).mtimeMs > old.getTime() + 1000);
});

test("a prompt hook that has not run since its neighbours is named", (t) => {
  const env = home(t);
  const now = Date.now();
  for (const script of PROMPT_SCRIPTS.slice(1)) ranAt(env, script, now - HOUR / 2);
  ranAt(env, "loom-session-switch.mjs", now - 30 * HOUR);
  const row = untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now, codexRoot: true });
  assert.equal(row.grade, "WARN");
  assert.equal(
    row.detail,
    "Codex has not run 1 Loom hook(s) here: loom-session-switch. Trust them in /hooks; until then a loom: switch may not take effect.",
  );
});

test("every wired hook run recently passes; old markers or another client say nothing", (t) => {
  const env = home(t);
  const now = Date.now();
  for (const script of PROMPT_SCRIPTS) ranAt(env, script, now - HOUR / 2);
  assert.deepEqual(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now }), {
    grade: "PASS",
    detail: "every wired Loom hook has run recently",
  });
  assert.equal(untrustedHooks({ client: "claude-code", wiring: CODEX_HOOKS, env, now }), null);
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now: now + 30 * 24 * HOUR }), null);
});

test("no marker at all warns only from the Codex plugin", (t) => {
  const env = home(t);
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, codexRoot: true }).grade, "WARN");
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, codexRoot: false }), null);
});

test("a Loom tool call the tool hold did not run before names the hold", (t) => {
  const env = home(t);
  const now = Date.now();
  for (const script of PROMPT_SCRIPTS) ranAt(env, script, now - HOUR / 2);
  const call = marker(env, "loom-tool-call", "PostToolUse");
  // Only a PostToolUse of a Loom tool under Codex marks a call.
  noteToolRan("PostToolUse", "mcp__loom__memory_set", "claude-code", { env, now });
  noteToolRan("PreToolUse", "mcp__loom__memory_set", "codex", { env, now });
  noteToolRan("PostToolUse", "Bash", "codex", { env, now });
  assert.equal(fs.existsSync(call), false);
  noteToolRan("PostToolUse", "mcp__loom__memory_set", "codex", { env, now });
  assert.equal(fs.existsSync(call), true);
  fs.utimesSync(call, new Date(now - HOUR / 2), new Date(now - HOUR / 2));
  const row = untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now });
  assert.equal(row.grade, "WARN");
  assert.match(row.detail, /Codex has not run 1 Loom hook\(s\) here: loom-tool-hold\./);
  // The hold ran with the call: nothing is wrong.
  ranAt(env, "loom-tool-hold.mjs", now - HOUR / 2, "PreToolUse");
  assert.equal(untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now }).grade, "PASS");
});

test("only a Codex prompt of a session with no record marks it, once a session", (t) => {
  const env = home(t);
  const opts = { env, now: Date.now(), tmp: env.HOME };
  const mark = marker(env, "loom-session-unrecorded");
  writeDurable(durablePath("sessions", "started", { env }), newRecord({ session_id: "started" }, opts.now, "codex"));
  // A record it cannot read is no sign that the start hook did not run.
  fs.writeFileSync(durablePath("sessions", "torn", { env }), "{");
  notePromptUnrecorded("UserPromptSubmit", "unstarted", "claude-code", opts);
  notePromptUnrecorded("PostToolUse", "unstarted", "codex", opts);
  for (const sid of ["started", "torn", ""]) notePromptUnrecorded("UserPromptSubmit", sid, "codex", opts);
  assert.equal(fs.existsSync(mark), false);
  notePromptUnrecorded("UserPromptSubmit", "unstarted", "codex", opts);
  assert.equal(fs.existsSync(mark), true);
  const old = new Date(opts.now - 2 * HOUR);
  fs.utimesSync(mark, old, old);
  notePromptUnrecorded("UserPromptSubmit", "unstarted", "codex", opts);
  assert.ok(Math.abs(fs.statSync(mark).mtimeMs - old.getTime()) < 2, "a later prompt of the session leaves the mark");
  // Each later prompt touches the session's flag, so the stale-state sweep keeps it.
  const flag = sessionStatePath("unrecorded", "unstarted", { ext: "", tmp: env.HOME });
  const stale = new Date(opts.now - 48 * HOUR);
  fs.utimesSync(flag, stale, stale);
  notePromptUnrecorded("UserPromptSubmit", "unstarted", "codex", opts);
  assert.ok(fs.statSync(flag).mtimeMs > stale.getTime() + HOUR, "a later prompt touches the flag");
  sweepStaleStateFiles({ tmp: env.HOME, now: opts.now });
  assert.equal(fs.existsSync(flag), true, "the sweep keeps a flag a prompt touched");
  assert.ok(Math.abs(fs.statSync(mark).mtimeMs - old.getTime()) < 2, "the touch leaves the mark");
  notePromptUnrecorded("UserPromptSubmit", "other", "codex", opts);
  assert.ok(fs.statSync(mark).mtimeMs > old.getTime(), "another session's first prompt moves it");
});

test("the start hook is named when it has not run since a session's first prompt with no record", (t) => {
  const env = home(t);
  const now = Date.now();
  const opts = { env, now, tmp: env.HOME };
  for (const script of PROMPT_SCRIPTS) ranAt(env, script, now - HOUR / 2);
  const row = () => untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env, now });
  notePromptUnrecorded("UserPromptSubmit", "early", "codex", opts);
  const mark = marker(env, "loom-session-unrecorded");
  fs.utimesSync(mark, new Date(now - 3 * HOUR), new Date(now - 3 * HOUR));
  // Trusted once and untrusted by a plugin update: its old marker stays.
  ranAt(env, "loom-session-start.mjs", now - 5 * HOUR, "SessionStart");
  assert.equal(
    row().detail,
    "Codex has not run 1 Loom hook(s) here: loom-session-start. Trust them in /hooks; until then a loom: switch may not take effect.",
  );
  // It ran with that prompt, within the skew: nothing is wrong.
  ranAt(env, "loom-session-start.mjs", now - 3.5 * HOUR, "SessionStart");
  assert.equal(row().grade, "PASS");
  // Trusted since: the session, started before, prompts again with no record.
  ranAt(env, "loom-session-start.mjs", now - 2 * HOUR, "SessionStart");
  notePromptUnrecorded("UserPromptSubmit", "early", "codex", opts);
  assert.equal(row().grade, "PASS");
});

/** Run hook `script` as Codex starts it for `event`, with `payload`, under
 *  `env`'s home, with no server. */
function codexHook(env, script, event, payload) {
  const file = fileURLToPath(new URL(`../hooks/${script}`, import.meta.url));
  const run = spawnSync(process.execPath, [file, event, "codex"], {
    cwd: env.HOME,
    env: hostEnv({
      PATH: process.env.PATH,
      HOME: env.HOME,
      TMPDIR: env.HOME,
      LOOM_BASE_URL: "http://127.0.0.1:9",
      LOOM_INJECT_CONTEXT: "false",
    }),
    input: JSON.stringify({ hook_event_name: event, cwd: env.HOME, ...payload }),
    timeout: 20000,
  });
  assert.equal(run.status, 0, String(run.stderr));
}

test("a session's first prompt finds the record its start hook wrote; one with no record names the start hook", (t) => {
  const env = home(t);
  const now = Date.now();
  const row = () => untrustedHooks({ client: "codex", wiring: CODEX_HOOKS, env });
  const prompt = (sid) =>
    codexHook(env, "loom-session-switch.mjs", "UserPromptSubmit", { session_id: sid, prompt: "fix the bug" });
  for (const script of PROMPT_SCRIPTS.slice(1)) ranAt(env, script, now - HOUR / 2);
  codexHook(env, "loom-session-start.mjs", "SessionStart", { session_id: "started", source: "startup" });
  prompt("started");
  assert.equal(fs.existsSync(marker(env, "loom-session-unrecorded")), false);
  assert.equal(row().grade, "PASS");
  // The start hook last ran two hours ago; this session's start did not run it.
  const start = marker(env, "loom-session-start.mjs", "SessionStart");
  fs.utimesSync(start, new Date(now - 2 * HOUR), new Date(now - 2 * HOUR));
  prompt("unstarted");
  assert.match(row().detail, /here: loom-session-start\./);
  // It runs for that session at its resume: nothing is wrong.
  codexHook(env, "loom-session-start.mjs", "SessionStart", { session_id: "unstarted", source: "resume" });
  assert.equal(row().grade, "PASS");
});
