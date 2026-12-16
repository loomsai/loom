// The hooks that record what a session's run changes, started as the host
// starts them against a fake Loom: the edit hook asks run.intent before a
// file's first edit and prints what it answers, the radius hook tells the
// runs that change, call or are called by the changed code, and the
// launcher's copy records what the edit hook did not, and what a `git mv`
// moved.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { hostEnv } from "./host-env.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { writeRunFlags } from "../lib/run-flags.mjs";
import { writeRunBegun } from "../lib/run-hook.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const HOOKS = path.join(here, "..", "hooks");
const OVERLAPS = JSON.parse(fs.readFileSync(path.join(here, "fixtures", "overlaps.json"), "utf8"));
const overlap = (name) => OVERLAPS.rows.find((r) => r.name === name).overlap;
const SID = "intent-session-1";
const TOKEN = [
  Buffer.from(JSON.stringify({ alg: "none" })).toString("base64url"),
  Buffer.from(JSON.stringify({ org: "acme", namespaces: ["dev"], sub: "tester" })).toString("base64url"),
  "signature",
].join(".");

/** A fake Loom: `replies[op](body)` answers an op ({status, body}, or null to
 *  never answer); any other op answers 200 {}. */
async function fakeLoom(t, replies = {}) {
  const calls = [];
  const sockets = new Set();
  const srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const op = String(req.url).replace(/^\/v1\//, "");
      const body = raw ? JSON.parse(raw) : {};
      calls.push({ op, body });
      const answer = replies[op] ? replies[op](body) : { status: 200, body: {} };
      if (!answer) return;
      res.writeHead(answer.status, { "content-type": "application/json" });
      res.end(JSON.stringify(answer.body));
    });
  });
  srv.on("connection", (s) => {
    sockets.add(s);
    s.on("close", () => sockets.delete(s));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  t.after(
    () =>
      new Promise((r) => {
        for (const s of sockets) s.destroy();
        srv.close(() => r());
      }),
  );
  const url = `http://127.0.0.1:${srv.address().port}`;
  return { url, calls, intents: () => calls.filter((c) => c.op === "run.intent").map((c) => c.body) };
}

const intentReply =
  (overlaps = [], extra = {}) =>
  () => ({
    status: 200,
    body: { recorded: 1, run_id: `cc-${SID}`, overlaps, changed_on_trunk: [], cause: "", truncated: false, ...extra },
  });

/** A checkout of acme/billing with src/billing/report.py committed, a home and
 *  a temp directory; the session's run begun, and a report already sent. */
function sandbox(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-intent-hooks-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const box = { home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of Object.values(box)) fs.mkdirSync(d);
  const git = (...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: box.cwd, stdio: "ignore" });
  fs.mkdirSync(path.join(box.cwd, "src", "billing"), { recursive: true });
  fs.writeFileSync(
    path.join(box.cwd, "src", "billing", "report.py"),
    "def summary_line(invoice):\n    return invoice.total()\n",
  );
  fs.writeFileSync(path.join(box.cwd, "src", "billing", "notes.py"), "NOTE = 1\n");
  git("init", "-q");
  git("add", ".");
  git("commit", "-qm", "c");
  git("remote", "add", "origin", "https://github.com/acme/billing.git");
  writeRunBegun(SID, null, { tmp: box.tmp });
  const at = Date.now() - 10_000;
  writeJsonFile(sessionStatePath("run-progress", SID, { tmp: box.tmp }), {
    at,
    turn_open: true,
    waiting: "",
    seq: at,
  });
  return box;
}

function env(box, url, extra = {}) {
  placeCache(box.tmp, url, TOKEN);
  return hostEnv({
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    LOOM_BASE_URL: url,
    LOOM_API_KEY: TOKEN,
    LOOM_AUTO_SIGNUP: "off",
    LOOM_HOOK_DEBUG: "on",
    ...extra,
  });
}

/** Run `script` for `event` with `payload`: {code, stdout, stderr}. */
function run(script, event, hookEnv, payload) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(HOOKS, `${script}.mjs`), event], {
      env: hookEnv,
      cwd: os.tmpdir(),
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
    child.stdin.end(JSON.stringify({ session_id: SID, cwd: payload.cwd, hook_event_name: event, ...payload }));
  });
}

const context = (r) => (r.stdout.trim() ? JSON.parse(r.stdout).hookSpecificOutput : null);
const editOf = (box, rel = "src/billing/report.py") => ({
  cwd: box.cwd,
  tool_name: "Edit",
  tool_input: { file_path: path.join(box.cwd, rel), old_string: "a", new_string: "b" },
});

async function until(pred, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline && !pred()) await new Promise((r) => setTimeout(r, 20));
  return pred();
}

test("in code mode a file's first edit sends run.intent and prints the warning first; the second edit asks nothing", async (t) => {
  const box = sandbox(t);
  const loom = await fakeLoom(t, { "run.intent": intentReply([overlap("same_path")]) });
  writeRunFlags(loom.url, { run_intent_hook: true }, { tmp: box.tmp });
  const hookEnv = env(box, loom.url, { LOOM_MODE: "code" });
  const first = await run("loom-file-context", "PreToolUse", hookEnv, editOf(box));
  assert.equal(first.code, 0, first.stderr);
  const out = context(first);
  assert.equal(out.hookEventName, "PreToolUse");
  assert.ok(!("permissionDecision" in out));
  assert.match(out.additionalContext, /^Loom: alice's claude-code run on branch feat\/invoice-rename/);
  assert.deepEqual(
    loom.calls.map((c) => c.op),
    ["run.intent"],
  );
  const [body] = loom.intents();
  assert.deepEqual(body.paths, ["src/billing/report.py"]);
  assert.equal(body.repo, "github.com/acme/billing");
  assert.equal(body.source, "edited");
  assert.equal(body.namespace, "dev");
  const again = await run("loom-file-context", "PreToolUse", hookEnv, editOf(box));
  assert.equal(again.stdout, "");
  assert.equal(loom.intents().length, 1);
});

test("with the file lookup off the first edit still sends run.intent, and asks no memory", async (t) => {
  const box = sandbox(t);
  const loom = await fakeLoom(t, { "run.intent": intentReply([overlap("radius.calls.hidden")]) });
  writeRunFlags(loom.url, { run_intent_hook: true }, { tmp: box.tmp });
  const r = await run("loom-file-context", "PreToolUse", env(box, loom.url, { LOOM_FILE_CONTEXT: "off" }), editOf(box));
  assert.equal(r.code, 0, r.stderr);
  assert.match(context(r).additionalContext, /^Loom: Another active run on this repository is changing/);
  assert.deepEqual([...new Set(loom.calls.map((c) => c.op))], ["run.intent"]);
});

// The cap itself is held in process (tests/run-intent.test.mjs): two spawned
// processes' wall times differ by more than any margin on a loaded machine.
test("a server that never answers or answers 404 gets one call before the edit, and the hook prints nothing", async (t) => {
  const box = sandbox(t);
  const silent = await fakeLoom(t, { "run.intent": () => null });
  writeRunFlags(silent.url, { run_intent_hook: true }, { tmp: box.tmp });
  const slow = await run("loom-file-context", "PreToolUse", env(box, silent.url, { LOOM_MODE: "code" }), editOf(box));
  assert.equal(slow.code, 0, slow.stderr);
  assert.equal(slow.stdout, "");
  assert.equal(silent.intents().length, 1);
  const gone = await fakeLoom(t, { "run.intent": () => ({ status: 404, body: { error: "unknown op" } }) });
  writeRunFlags(gone.url, { run_intent_hook: true }, { tmp: box.tmp });
  const missing = await run("loom-file-context", "PreToolUse", env(box, gone.url, { LOOM_MODE: "code" }), editOf(box));
  assert.equal(missing.code, 0, missing.stderr);
  assert.equal(missing.stdout, "");
  assert.equal(gone.intents().length, 1);
});

test("with the server's switch off nothing is asked before the edit, and the launcher's copy records it after", async (t) => {
  const box = sandbox(t);
  const loom = await fakeLoom(t, { "run.intent": intentReply() });
  writeRunFlags(loom.url, { run_intent_hook: false }, { tmp: box.tmp });
  const hookEnv = env(box, loom.url, { LOOM_MODE: "code" });
  const before = await run("loom-file-context", "PreToolUse", hookEnv, editOf(box));
  assert.equal(before.stdout, "");
  assert.equal(loom.intents().length, 0);
  const after = await run("loom-record", "PostToolUse", hookEnv, { ...editOf(box), tool_response: { success: true } });
  assert.equal(after.code, 0, after.stderr);
  assert.ok(await until(() => loom.intents().length === 1), `ops: ${loom.calls.map((c) => c.op)}`);
  assert.deepEqual(loom.intents()[0].paths, ["src/billing/report.py"]);
  assert.ok(await until(() => loom.calls.some((c) => c.op === "run.progress")));
  // Recorded: the next edit of the file sends nothing more.
  const count = loom.calls.length;
  await run("loom-record", "PostToolUse", hookEnv, { ...editOf(box), tool_response: { success: true } });
  await new Promise((r) => setTimeout(r, 500));
  assert.equal(loom.intents().length, 1, `ops after: ${loom.calls.slice(count).map((c) => c.op)}`);
});

/** A `git` call in the sandbox's checkout, as the agent's shell makes it. */
const gitIn = (box, ...a) =>
  execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: box.cwd, stdio: "ignore" });

const shell = (box, command) => ({
  cwd: box.cwd,
  tool_name: "Bash",
  tool_input: { command },
  tool_response: { stdout: "", stderr: "", interrupted: false },
});

test("a git mv is recorded by the launcher's copy with both of its paths, a directory's by its files", async (t) => {
  const box = sandbox(t);
  const loom = await fakeLoom(t, { "run.intent": intentReply() });
  writeRunFlags(loom.url, { run_intent_hook: true }, { tmp: box.tmp });
  const hookEnv = env(box, loom.url, { LOOM_MODE: "code" });
  gitIn(box, "mv", "src/billing/notes.py", "src/billing/memo.py");
  const r = await run(
    "loom-record",
    "PostToolUse",
    hookEnv,
    shell(box, "git mv src/billing/notes.py src/billing/memo.py"),
  );
  assert.equal(r.code, 0, r.stderr);
  assert.ok(await until(() => loom.intents().length === 1), `ops: ${loom.calls.map((c) => c.op)}`);
  assert.deepEqual(loom.intents()[0].paths.sort(), ["src/billing/memo.py", "src/billing/notes.py"]);
  gitIn(box, "commit", "-qm", "mv");
  gitIn(box, "mv", "src/billing", "src/payments");
  await run("loom-record", "PostToolUse", hookEnv, shell(box, "git mv src/billing src/payments"));
  assert.ok(await until(() => loom.intents().length === 2), `ops: ${loom.calls.map((c) => c.op)}`);
  // src/billing/memo.py was recorded by the first move.
  assert.deepEqual(loom.intents()[1].paths.sort(), [
    "src/billing/report.py",
    "src/payments/memo.py",
    "src/payments/report.py",
  ]);
});

test("with the radius and the test line off, the radius hook asks nothing of a server that does not serve run.intent", async (t) => {
  const box = sandbox(t);
  const loom = await fakeLoom(t);
  fs.appendFileSync(path.join(box.cwd, "src", "billing", "report.py"), "\nX = 1\n");
  const hookEnv = env(box, loom.url, { LOOM_MODE: "code", LOOM_BLAST_RADIUS: "off", LOOM_TEST_GATE: "off" });
  const r = await run("loom-blast-radius", "PostToolUse", hookEnv, editOf(box));
  assert.equal(r.code, 0, r.stderr);
  assert.equal(r.stdout, "");
  assert.deepEqual(
    loom.calls.map((c) => c.op),
    [],
    "no repository lookup",
  );
  // Served: the same edit looks the repository up for its run.intent.
  writeRunFlags(loom.url, { run_intent_hook: false }, { tmp: box.tmp });
  await run("loom-blast-radius", "PostToolUse", hookEnv, editOf(box));
  assert.ok(loom.calls.length > 0);
});

test("after an edit the radius hook tells each run that changes, calls or is called by the changed code once", async (t) => {
  const box = sandbox(t);
  const top = fs.realpathSync(box.cwd);
  seedCache(top, box.tmp, {
    ts: Date.now(),
    indexed: true,
    org: "acme",
    namespace: "code-billing",
    repo: "acme/billing",
    prefixes: [],
  });
  const loom = await fakeLoom(t, {
    "run.intent": intentReply([overlap("same_path"), overlap("same_symbol"), overlap("radius.calls")]),
    "code.impact": () => ({ status: 200, body: { hops: [], total: 0 } }),
  });
  writeRunFlags(loom.url, { run_intent_hook: true }, { tmp: box.tmp });
  fs.appendFileSync(path.join(box.cwd, "src", "billing", "report.py"), "\n\ndef total_line(invoice):\n    return 1\n");
  const hookEnv = env(box, loom.url, { LOOM_MODE: "code", LOOM_TEST_GATE: "off" });
  const first = await run("loom-blast-radius", "PostToolUse", hookEnv, editOf(box));
  assert.equal(first.code, 0, first.stderr);
  const text = context(first)?.additionalContext || "";
  // The same-file overlap was told before the edit; the same-symbol and radius
  // ones, which only the diff can answer, here.
  assert.equal(text.split("\n").filter((l) => l.startsWith("Loom: alice's")).length, 2, text);
  assert.doesNotMatch(text, /is editing `src\/billing\/report\.py`/);
  assert.match(
    text,
    /is also changing `billing\.invoice\.Invoice\.total`, which your changes to this file touch\. Tell your person and name that run\./,
  );
  assert.match(text, /which this file calls\. Keep going unless your edit changes `total`'s signature/);
  const [body] = loom.intents();
  assert.deepEqual(body.paths, ["src/billing/report.py"]);
  assert.match(body.diff, /^\+\+\+ b\/src\/billing\/report\.py$/m);
  const again = await run("loom-blast-radius", "PostToolUse", hookEnv, editOf(box));
  assert.doesNotMatch(again.stdout, /alice/);
  assert.equal(loom.intents().length, 2);
});

test("once the session went off the record, an edit sends no diff to run.intent: the report step records the path alone", async (t) => {
  const box = sandbox(t);
  seedCache(fs.realpathSync(box.cwd), box.tmp, {
    ts: Date.now(),
    indexed: true,
    org: "acme",
    namespace: "code-billing",
    repo: "acme/billing",
    prefixes: [],
  });
  const loom = await fakeLoom(t, {
    "run.intent": intentReply([overlap("same_symbol")]),
    "code.impact": () => ({ status: 200, body: { hops: [], total: 0 } }),
  });
  writeRunFlags(loom.url, { run_intent_hook: true }, { tmp: box.tmp });
  const hookEnv = env(box, loom.url, { LOOM_MODE: "code", LOOM_TEST_GATE: "off" });
  const record = (state) =>
    writeDurable(durablePath("sessions", SID, { env: { HOME: box.home } }), {
      ...newRecord({ session_id: SID }, 1, "claude-code"),
      ...state,
    });
  const report = path.join(box.cwd, "src", "billing", "report.py");
  // Off: the edit's hunk stays uncommitted in the file.
  const offAt = Date.now() - 5000;
  record({ off: true, ever_off: true, spans: [[offAt, null]] });
  fs.appendFileSync(report, "\n\ndef secret_fn(invoice):\n    return 2\n");
  const whileOff = await run("loom-blast-radius", "PostToolUse", hookEnv, editOf(box));
  assert.equal(whileOff.code, 0, whileOff.stderr);
  assert.equal(whileOff.stdout, "");
  // Back on, then another edit of the same file.
  record({ off: false, ever_off: true, spans: [[offAt, Date.now() - 1000]] });
  fs.appendFileSync(report, "\n\ndef total_line(invoice):\n    return 1\n");
  const back = await run("loom-blast-radius", "PostToolUse", hookEnv, editOf(box));
  assert.equal(back.code, 0, back.stderr);
  assert.doesNotMatch(back.stdout, /alice/);
  assert.deepEqual(loom.intents(), [], "no diff outline goes to run.intent");
  const after = await run("loom-record", "PostToolUse", hookEnv, { ...editOf(box), tool_response: { success: true } });
  assert.equal(after.code, 0, after.stderr);
  assert.ok(await until(() => loom.intents().length === 1), `ops: ${loom.calls.map((c) => c.op)}`);
  const [body] = loom.intents();
  assert.deepEqual(body.paths, ["src/billing/report.py"]);
  assert.ok(!("diff" in body));
  assert.doesNotMatch(JSON.stringify(loom.calls.filter((c) => c.op !== "code.impact")), /secret_fn/);
});
