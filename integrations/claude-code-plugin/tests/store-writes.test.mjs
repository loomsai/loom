// Which store a session saved to: the counts lib/store-writes.mjs keeps per
// session in $TMPDIR and hands to run.complete at the end. Each case builds a
// home whose Claude Code auto memory (or Codex memories) folder it fills, and
// a temp directory of its own.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { newRecord, startSession } from "../lib/session-lineage.mjs";
import { noteStoreWrite, startStoreWrites, storeWritesAtEnd } from "../lib/store-writes.mjs";
import { STALE_STATE_MS, sessionStatePath, sweepStaleStateFiles } from "../lib/tmp-state.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";

const SESSION = "store-writes-1";
const LOOM = "mcp__plugin_clickhouse-loom_loom__";

/** A home whose project `work/acme` keeps Claude Code auto memory in `mem`
 *  (or Codex memories in `mem` with `client: "codex"`), and a temp dir. */
function box(t, { client = "claude-code" } = {}) {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-store-writes-")));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const start = path.join(home, "work", "acme");
  const tmp = path.join(home, "tmp");
  for (const d of [start, tmp]) fs.mkdirSync(d, { recursive: true });
  const env = { HOME: home, LOOM_CLAUDE_MANAGED_DIR: path.join(home, "managed") };
  let mem = path.join(home, ".claude", "projects", start.replace(/[^A-Za-z0-9]/g, "-"), "memory");
  if (client === "codex") {
    fs.mkdirSync(path.join(home, ".codex"), { recursive: true });
    fs.writeFileSync(path.join(home, ".codex", "config.toml"), "[features]\nmemories = true\n");
    mem = path.join(home, ".codex", "memories_v2");
  }
  fs.mkdirSync(mem, { recursive: true });
  const opts = { client, env, tmp };
  const payload = (extra = {}) => ({ session_id: SESSION, cwd: start, ...extra });
  return {
    home,
    start,
    tmp,
    env,
    mem,
    opts,
    begin: (source = "startup") => startStoreWrites(payload({ source }), opts),
    call: (tool_name, tool_input = {}, extra = {}) =>
      noteStoreWrite(payload({ hook_event_name: "PostToolUse", tool_name, tool_input, ...extra }), { tmp }),
    end: () => storeWritesAtEnd(payload(), opts),
  };
}

/** Write `name` in `dir` at `ms`. */
function note(dir, name, ms = Date.now(), body = "x") {
  fs.mkdirSync(path.dirname(path.join(dir, name)), { recursive: true });
  const file = path.join(dir, name);
  fs.writeFileSync(file, body);
  fs.utimesSync(file, ms / 1000, ms / 1000);
}

test("one native write and one Loom save count 1 and 1", (t) => {
  const b = box(t);
  note(b.mem, "build_flags.md", Date.now() - 60_000);
  b.begin();
  b.call(`${LOOM}loom_memory_set`, { memory_key: "k", value: "v" });
  b.call(`${LOOM}loom_search`, { query: "q" });
  b.call("Write", { file_path: path.join(b.mem, "deploy.md"), content: "x" });
  note(b.mem, "deploy.md");
  // MEMORY.md is the folder's index, which the agent keeps beside a note.
  b.call("Edit", { file_path: path.join(b.mem, "MEMORY.md") });
  b.call("Edit", { file_path: path.join(b.start, "parser.py") });
  assert.deepEqual(b.end(), { client: "claude-code", loom: 1, native: 1, harness: 0 });
});

test("a Loom save through loom_op counts; a read through it does not", (t) => {
  const b = box(t);
  b.begin();
  b.call(`${LOOM}loom_op`, { op: "decision.record", arguments: {} });
  b.call(`${LOOM}loom_op`, { op: "memory.list", arguments: {} });
  b.call("mcp__loom__loom_memory_pin", { memory_key: "k" });
  assert.equal(b.end().loom, 2);
});

test("a harness-changed file counts 1", (t) => {
  const b = box(t);
  note(b.mem, "a.md", Date.now() - 60_000);
  note(b.mem, "b.md", Date.now() - 60_000);
  b.begin();
  note(b.mem, "a.md", Date.now(), "changed by the client");
  assert.deepEqual(b.end(), { client: "claude-code", loom: 0, native: 0, harness: 1 });
});

test("an agent-saved file is not a harness write", (t) => {
  const b = box(t);
  b.begin();
  b.call("Write", { file_path: path.join(b.mem, "new note.md") });
  note(b.mem, "new note.md");
  note(b.mem, "written_by_the_client.md");
  assert.deepEqual(b.end(), { client: "claude-code", loom: 0, native: 1, harness: 1 });
});

test("failed call is not counted", (t) => {
  const b = box(t);
  b.begin();
  b.call(`${LOOM}loom_memory_set`, {}, { tool_response: { is_error: true } });
  b.call("Write", { file_path: path.join(b.mem, "x.md") }, { tool_response: { error: "denied" } });
  assert.deepEqual(b.end(), { client: "claude-code", loom: 0, native: 0, harness: 0 });
});

test("missing snapshot is no harness data", (t) => {
  const b = box(t);
  b.begin();
  fs.rmSync(sessionStatePath("native-snap", SESSION, { tmp: b.tmp }));
  b.call(`${LOOM}loom_memory_set`);
  // The log names the folder: the agent's edits there are still counted.
  b.call("Write", { file_path: path.join(b.mem, "x.md") });
  assert.deepEqual(b.end(), { client: "claude-code", loom: 1, native: 1, harness: null });
  // With no log, nothing is known: the session was not counted from its start,
  // and a later call starts no log.
  fs.rmSync(sessionStatePath("store-writes", SESSION, { ext: ".log", tmp: b.tmp }));
  b.call(`${LOOM}loom_memory_set`);
  assert.deepEqual(fs.readdirSync(b.tmp), []);
  assert.deepEqual(b.end(), { client: "claude-code", loom: null, native: null, harness: null });
});

test("a folder over the scan cap leaves the harness count unknown", (t) => {
  const b = box(t);
  for (let i = 0; i <= 1000; i++) note(b.mem, `n${i}.md`, Date.now() - 60_000);
  b.begin();
  assert.equal(b.end().harness, null);
});

test("off session sends no counts", (t) => {
  const b = box(t);
  b.begin();
  b.call(`${LOOM}loom_memory_set`);
  writeDurable(durablePath("sessions", SESSION, { env: b.env }), {
    ...newRecord({ session_id: SESSION }, 1, "claude-code"),
    ever_off: true,
    spans: [[1, 2]],
  });
  assert.equal(b.end(), null);
  // A view the caller read says the same.
  assert.equal(storeWritesAtEnd({ session_id: "other" }, { ...b.opts, view: { everOff: true } }), null);
});

test("codex without loom lines is no data", (t) => {
  const b = box(t, { client: "codex" });
  b.begin();
  note(b.mem, "rollout_summaries/r1.md");
  assert.deepEqual(b.end(), { client: "codex", loom: null, native: 0, harness: 1 });
  b.call("mcp__loom__loom_search", { query: "q" });
  assert.equal(b.end().loom, 0);
});

test("codex counts an apply_patch into its memories by the patch's paths", (t) => {
  const b = box(t, { client: "codex" });
  b.begin();
  const rel = path.relative(b.start, path.join(b.mem, "memory_summary.md"));
  b.call("apply_patch", { input: `*** Begin Patch\n*** Update File: ${rel}\n@@\n-a\n+b\n*** End Patch` });
  assert.equal(b.end().native, 1);
});

test("resume keeps one snapshot", (t) => {
  const b = box(t);
  note(b.mem, "a.md", Date.now() - 60_000);
  b.begin();
  b.call(`${LOOM}loom_memory_set`);
  const snap = sessionStatePath("native-snap", SESSION, { tmp: b.tmp });
  const first = fs.readFileSync(snap, "utf8");
  note(b.mem, "a.md", Date.now(), "changed while the session was closed");
  for (const source of ["resume", "compact", "startup"]) {
    b.begin(source);
    assert.equal(fs.readFileSync(snap, "utf8"), first, source);
  }
  b.call(`${LOOM}loom_memory_set`);
  assert.deepEqual(b.end(), { client: "claude-code", loom: 2, native: 0, harness: 1 });
});

test("a resumed session with no files stays no data", (t) => {
  // It started before counting did: what it saved before the resume is not known.
  const b = box(t);
  b.begin("resume");
  b.call(`${LOOM}loom_memory_set`);
  assert.deepEqual(fs.readdirSync(b.tmp), []);
  assert.deepEqual(b.end(), { client: "claude-code", loom: null, native: null, harness: null });
});

test("a fork its host starts as a resume counts from its own start", (t) => {
  // Claude Code starts `--resume <id> --fork-session` under a new id with
  // source "resume", the parent's rows first in its transcript.
  const b = box(t);
  const transcript = path.join(b.home, "fork.jsonl");
  fs.writeFileSync(transcript, `${JSON.stringify({ type: "user", sessionId: "parent" })}\n`);
  const resume = { session_id: SESSION, cwd: b.start, source: "resume", transcript_path: transcript };
  const begin = () => {
    const { forked } = withTmpdir(b.tmp, () => startSession(resume, { env: b.env }));
    startStoreWrites(resume, { ...b.opts, forked });
  };
  begin();
  assert.equal(fs.readdirSync(b.tmp).length, 2);
  b.call(`${LOOM}loom_memory_set`);
  assert.deepEqual(b.end(), { client: "claude-code", loom: 1, native: 0, harness: 0 });
  // The fork's own resume continues it: with its files gone it stays no data.
  for (const name of fs.readdirSync(b.tmp)) fs.rmSync(path.join(b.tmp, name));
  begin();
  b.call(`${LOOM}loom_memory_set`);
  assert.deepEqual(b.end(), { client: "claude-code", loom: null, native: null, harness: null });
});

test("a session that keeps calling tools outlives the stale-state sweep", (t) => {
  const b = box(t);
  note(b.mem, "a.md", Date.now() - 60_000);
  b.begin();
  b.call(`${LOOM}loom_memory_set`);
  const files = fs.readdirSync(b.tmp).map((name) => path.join(b.tmp, name));
  assert.equal(files.length, 2);
  const age = () => {
    const old = (Date.now() - STALE_STATE_MS - 60_000) / 1000;
    for (const file of files) fs.utimesSync(file, old, old);
  };
  // A day of calls that count nothing: each one refreshes both files.
  age();
  b.call("Read", { file_path: path.join(b.start, "parser.py") });
  assert.equal(sweepStaleStateFiles({ tmp: b.tmp }), 0);
  assert.deepEqual(b.end(), { client: "claude-code", loom: 1, native: 0, harness: 0 });
  // A day with no call at all: the sweep removes them, and a resume starts no count.
  age();
  assert.equal(sweepStaleStateFiles({ tmp: b.tmp }), 2);
  b.begin("resume");
  b.call(`${LOOM}loom_memory_set`);
  assert.deepEqual(b.end(), { client: "claude-code", loom: null, native: null, harness: null });
});

test("another client counts nothing", (t) => {
  const b = box(t);
  startStoreWrites({ session_id: SESSION, cwd: b.start }, { ...b.opts, client: "cursor" });
  assert.deepEqual(fs.readdirSync(b.tmp), []);
  assert.equal(storeWritesAtEnd({ session_id: SESSION }, { ...b.opts, client: "cursor" }), null);
});

test("counter writes no harness file", (t) => {
  const b = box(t);
  note(b.mem, "a.md", Date.now() - 60_000);
  fs.mkdirSync(path.join(b.home, ".claude"), { recursive: true });
  fs.writeFileSync(path.join(b.home, ".claude", "settings.json"), JSON.stringify({ autoMemoryEnabled: true }));
  const hashes = () => {
    const out = {};
    const walk = (dir) => {
      for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
        const p = path.join(dir, e.name);
        if (e.isDirectory()) walk(p);
        else out[p] = crypto.createHash("sha256").update(fs.readFileSync(p)).digest("hex");
      }
    };
    walk(path.join(b.home, ".claude"));
    return out;
  };
  const before = hashes();
  b.begin();
  b.call("Write", { file_path: path.join(b.mem, "a.md") });
  b.call(`${LOOM}loom_memory_set`);
  b.end();
  assert.deepEqual(hashes(), before);
});

const CAPTURE = fileURLToPath(new URL("../hooks/loom-capture.mjs", import.meta.url));

/** Run the capture script as `client` starts it after the tool call `c`, with
 *  no credential; resolves when it exits. */
function capture(b, client, c) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [CAPTURE, "PostToolUse", client], {
      env: hostEnv({ PATH: process.env.PATH, ...b.env, TMPDIR: b.tmp, LOOM_AUTO_SIGNUP: "off" }),
      stdio: ["pipe", "ignore", "ignore"],
    });
    child.on("close", resolve);
    child.stdin.end(JSON.stringify({ hook_event_name: "PostToolUse", session_id: SESSION, cwd: b.start, ...c }));
  });
}

test("codex PostToolUse notes a store write", async (t) => {
  // Codex starts the capture script itself after a tool call; under Claude
  // Code the launcher counts the call, and the capture script does not.
  const b = box(t, { client: "codex" });
  b.begin();
  const save = { tool_name: "mcp__loom__loom_memory_set", tool_input: { memory_key: "k", value: "v" } };
  await capture(b, "codex", save);
  await capture(b, "claude-code", save);
  assert.equal(
    fs.readFileSync(sessionStatePath("store-writes", SESSION, { ext: ".log", tmp: b.tmp }), "utf8"),
    `v1 ${encodeURIComponent(b.mem)}\nl\n`,
  );
});
