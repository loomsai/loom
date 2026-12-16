import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { processIdentity, publishProject } from "../lib/mcp-project.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { T_HOLD } from "../lib/session-switches.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const HOLD = fileURLToPath(new URL("../hooks/loom-tool-hold.mjs", import.meta.url));
const SHUNT = fileURLToPath(new URL("../hooks/loom-code-shunt.mjs", import.meta.url));
const BRIEF = fileURLToPath(new URL("../bin/loom-brief.mjs", import.meta.url));
const PLUGIN_TOOL = "mcp__plugin_clickhouse-loom_loom__loom_memory_set";
const WINDOWS = process.platform === "win32";
const ROOT = typeof process.getuid === "function" && process.getuid() === 0;
const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev" })}.sig`;

/** A home, a temp directory and a server that records every request. */
async function box(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-hold-")));
  const home = path.join(dir, "home");
  const tmp = path.join(dir, "tmp");
  fs.mkdirSync(home);
  fs.mkdirSync(tmp);
  const requests = [];
  const server = http.createServer((req, res) => {
    requests.push(req.url);
    res.writeHead(200, { "content-type": "application/json" });
    res.end("{}");
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  t.after(() => {
    server.closeAllConnections();
    server.close();
    try {
      fs.chmodSync(path.join(home, ".loom", "state", "sessions"), 0o700);
    } catch {
      /* not made */
    }
    fs.rmSync(dir, { recursive: true, force: true });
  });
  const env = hostEnv({ PATH: process.env.PATH, HOME: home, TMPDIR: tmp, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN });
  const put = (sid, extra) =>
    writeDurable(durablePath("sessions", sid, { env: { HOME: home } }), {
      ...newRecord({ session_id: sid }, 1, "claude-code"),
      ...extra,
    });
  const run = (argv, stdin) =>
    new Promise((resolve) => {
      const child = spawn(process.execPath, argv, { env, cwd: dir, stdio: ["pipe", "pipe", "pipe"] });
      let stdout = "";
      child.stdout.on("data", (c) => (stdout += c));
      child.on("close", (code) => resolve({ code, stdout }));
      child.stdin.end(stdin);
    });
  const hold = (sid, tool) =>
    run(
      [HOLD, "PreToolUse"],
      JSON.stringify({ hook_event_name: "PreToolUse", session_id: sid, tool_name: tool, tool_input: {} }),
    );
  return { dir, home, tmp, url, requests, put, run, hold };
}

const OFF = { off: true, ever_off: true, spans: [[1, null]] };

test("a Loom tool call of an off session is denied with the hold text", async (t) => {
  const b = await box(t);
  b.put("s1", OFF);
  for (const tool of [PLUGIN_TOOL, "mcp__loom__loom_search", "mcp__loom-prod__loom_search"]) {
    const { code, stdout } = await b.hold("s1", tool);
    assert.equal(code, 0);
    assert.deepEqual(JSON.parse(stdout), {
      hookSpecificOutput: { hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: T_HOLD },
    });
  }
  assert.deepEqual(b.requests, [], "the hold sends nothing");
});

test("an on session, and any other tool, get no answer", async (t) => {
  const b = await box(t);
  b.put("on", {});
  b.put("off", OFF);
  assert.equal((await b.hold("on", PLUGIN_TOOL)).stdout, "");
  // A server whose name only holds the letters `loom` is not Loom's.
  for (const tool of ["mcp__github__create_issue", "mcp__bloomy__get_quote", "mcp__heirloom__list", "Read"]) {
    assert.equal((await b.hold("off", tool)).stdout, "", tool);
  }
});

test("a record that cannot be read denies", async (t) => {
  const b = await box(t);
  const file = durablePath("sessions", "s1", { env: { HOME: b.home } });
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, "{torn", { mode: 0o600 });
  assert.match((await b.hold("s1", PLUGIN_TOOL)).stdout, /"permissionDecision":"deny"/);
});

test("helper refuses with the hold text", async (t) => {
  const b = await box(t);
  b.put("s1", OFF);
  // The helper finds its session through the context file SessionStart
  // publishes for the client process: here, this test's process, under the
  // home the helper gets (on Windows the file's name holds it).
  const client = processIdentity(process.pid);
  const published = withEnv({ HOME: b.home, USERPROFILE: b.home }, () =>
    publishProject({ cwd: b.dir, session_id: "s1" }, { client, tmp: b.tmp }),
  );
  assert.ok(published);
  for (const args of [["list"], ["get", "x"], ["save"]]) {
    const { code, stdout } = await b.run([BRIEF, ...args], "{}");
    assert.equal(code, 3, args[0]);
    assert.equal(stdout, `${T_HOLD}\n`);
  }
  assert.deepEqual(b.requests, []);
});

test("helper refuses while the session records cannot be listed", { skip: WINDOWS || ROOT }, async (t) => {
  const b = await box(t);
  const dir = path.join(b.home, ".loom", "state", "sessions");
  fs.mkdirSync(dir, { recursive: true });
  fs.chmodSync(dir, 0o000);
  const { code, stdout } = await b.run([BRIEF, "list"], "");
  assert.equal(code, 3);
  assert.equal(stdout, `${T_HOLD}\n`);
});

test("an off shunt sends nothing and denies nothing", async (t) => {
  const b = await box(t);
  b.put("s1", OFF);
  fs.writeFileSync(path.join(b.dir, "app.py"), "def f():\n    return 1\n".repeat(400));
  for (const [tool, input] of [
    ["Read", { file_path: path.join(b.dir, "app.py") }],
    ["Grep", { pattern: "f", path: b.dir }],
    ["Bash", { command: "grep -rn f ." }],
  ]) {
    const { code, stdout } = await b.run(
      [SHUNT, "PreToolUse"],
      JSON.stringify({
        hook_event_name: "PreToolUse",
        session_id: "s1",
        cwd: b.dir,
        tool_name: tool,
        tool_input: input,
      }),
    );
    assert.equal(code, 0);
    assert.equal(stdout, "", tool);
  }
  assert.deepEqual(b.requests, []);
});
