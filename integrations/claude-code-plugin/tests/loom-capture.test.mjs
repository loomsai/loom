import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";
import { codeStashPath, shouldObserve } from "../lib/after-tool.mjs";
import { eventId } from "../lib/code-events.mjs";
import { tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";

/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

// Imported, the hook must not run: its main would read stdin and end this process.
process.env.LOOM_HOOK_NO_MAIN = "1";
const { answerScope, buildObservation, fallbackReason, withoutMiddle } = await import("../hooks/loom-capture.mjs");

const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom", tags: ["project:loom"] };

test("an observation carries the server's canonical fields, bounded", () => {
  const body = buildObservation(
    "PostToolUse",
    {
      session_id: "s1",
      tool_name: "Bash",
      tool_input: { command: "pytest -q tests/unit/test_observe.py" },
      tool_response: { stdout: "12 passed", stderr: "" },
    },
    scope,
  );
  assert.equal(body.tool_name, "Bash");
  assert.match(String(body.tool_input), /pytest -q/);
  assert.match(String(body.tool_output), /12 passed/);
  assert.equal(body.error, null);
  for (const k of ["files", "is_error", "content"]) assert.equal(k in body, false);
});

test("an observation keeps the call's duration, id and agent from the host payload", () => {
  const body = buildObservation(
    "PostToolUse",
    {
      session_id: "s1",
      tool_name: "Bash",
      tool_input: { command: "ls" },
      tool_response: { stdout: "a" },
      duration_ms: 1234.6,
      tool_use_id: "toolu_01",
      agent_id: "agent-7",
      agent_type: "Explore",
    },
    scope,
  );
  assert.equal(body.metadata.duration_ms, 1235);
  assert.equal(body.metadata.tool_use_id, "toolu_01");
  assert.equal(body.metadata.agent_id, "agent-7");
  assert.equal(body.metadata.agent_type, "Explore");
});

test("an observation leaves out a host id over 200 characters instead of cutting it", () => {
  const send = (extra) =>
    buildObservation("PostToolUse", { session_id: "s1", tool_name: "Bash", tool_input: {}, ...extra }, scope).metadata;
  // Two long ids that share their first 200 characters would be one id if cut.
  const a = send({ tool_use_id: "x".repeat(200) + "a", agent_id: "y".repeat(201), agent_type: "z".repeat(300) });
  const b = send({ tool_use_id: "x".repeat(200) + "b" });
  for (const k of ["tool_use_id", "agent_id", "agent_type"]) assert.equal(k in a, false, k);
  assert.equal("tool_use_id" in b, false);
  // 200 characters is the longest id the server takes, and it is sent whole.
  assert.equal(send({ tool_use_id: "x".repeat(200) }).tool_use_id, "x".repeat(200));
  assert.equal("duration_ms" in send({ duration_ms: -5 }), false);
});

test("an observation redacts a secret in a host id before it sends or bounds it", () => {
  const secret = "ghp_" + "a1B2".repeat(9);
  const body = buildObservation(
    "PostToolUse",
    {
      session_id: "s1",
      tool_name: "Bash",
      tool_input: {},
      tool_use_id: `toolu-${secret}`,
      agent_id: `a-${"q".repeat(150)}-${secret}`,
      agent_type: `Explore ${secret}`,
    },
    scope,
  );
  assert.equal(JSON.stringify(body).includes("a1B2"), false);
  assert.match(body.metadata.tool_use_id, /^toolu-/);
  assert.match(body.metadata.agent_type, /^Explore /);
  // The agent id is over 200 characters only before redaction, so it is kept.
  assert.ok(body.metadata.agent_id.length <= 200 && body.metadata.agent_id.includes("[redacted]"));
});

test("an observation leaves out a host field that is missing or the wrong kind", () => {
  const body = buildObservation(
    "PostToolUse",
    { session_id: "s1", tool_name: "Bash", tool_input: { command: "ls" }, duration_ms: "slow", tool_use_id: 5 },
    scope,
  );
  for (const k of ["duration_ms", "tool_use_id", "agent_id", "agent_type"]) assert.equal(k in body.metadata, false);
  // `Number(null)` is 0, so a null duration must not read as a call that took no time.
  const empty = buildObservation("PostToolUse", { session_id: "s1", tool_name: "Bash", duration_ms: null }, scope);
  assert.equal("duration_ms" in empty.metadata, false);
});

test("a failed tool call carries its error text", () => {
  const body = buildObservation(
    "PostToolUseFailure",
    {
      session_id: "s1",
      tool_name: "Edit",
      tool_input: { file_path: "server/main.py" },
      tool_response: { error: "old_string not found" },
    },
    scope,
  );
  assert.equal(body.error, "old_string not found");
  assert.ok(body.file_paths.includes("server/main.py"));
});

test("a failure event carries the top-level error text", () => {
  const body = buildObservation(
    "PostToolUseFailure",
    {
      session_id: "s1",
      tool_name: "Bash",
      tool_input: { command: "ls /nonexistent" },
      error: "Exit code 2 / ls: cannot access '/nonexistent': No such file or directory",
    },
    scope,
  );
  assert.equal(body.error, "Exit code 2 / ls: cannot access '/nonexistent': No such file or directory");
});

test("outputs are bounded", () => {
  const body = buildObservation(
    "PostToolUse",
    { session_id: "s1", tool_name: "Read", tool_input: { file_path: "a.py" }, tool_response: "x".repeat(50000) },
    scope,
  );
  assert.ok(String(body.tool_output).length <= 900);
});

test("a call to loom's own tools or a meta tool is not observed", () => {
  for (const t of [
    "mcp__loom__loom_memory_set",
    "mcp__loom__loom_memory_delete",
    "loom_knowledge_add",
    "ToolSearch",
    "AskUserQuestion",
    "todowrite",
  ]) {
    assert.equal(shouldObserve(t, ""), false, t);
  }
  for (const t of ["Bash", "Edit", "Read", "mcp__github__create_pr", "WebFetch", ""]) {
    assert.equal(shouldObserve(t, ""), true, t);
  }
  // the override replaces the list
  assert.equal(shouldObserve("Bash", "Bash,mcp__x__*"), false);
  assert.equal(shouldObserve("mcp__loom__loom_memory_set", "Bash"), true);
});

test("readSpanOf: a Read's offset/limit becomes the opened_file span", async () => {
  process.env.LOOM_HOOK_NO_MAIN = "1";
  const { readSpanOf } = await import("../hooks/loom-capture.mjs");
  const count = () => 500;
  assert.equal(readSpanOf({ file_path: "/r/src/a.cpp" }, count), "", "whole-file read: no span");
  assert.equal(readSpanOf({ file_path: "/r/src/a.cpp", offset: 100, limit: 40 }, count), "100-139");
  assert.equal(
    readSpanOf({ file_path: "/r/src/a.cpp", offset: 480, limit: 40 }, count),
    "480-500",
    "clipped to the file",
  );
  assert.equal(readSpanOf({ file_path: "/r/src/a.cpp", offset: 100 }, count), "100-500", "default limit, clipped");
  assert.equal(readSpanOf({ file_path: "/r/src/a.cpp", limit: 30 }, count), "1-30");
  assert.equal(
    readSpanOf({ file_path: "/r/gone.cpp", offset: 100, limit: 40 }, () => 0),
    "100-139",
    "uncountable file: from the input alone",
  );
  assert.equal(readSpanOf({ file_path: "/r/src/a.cpp", offset: 600, limit: 40 }, count), "", "past the end");
});

test("fallbackReason: a grep after a code answer names why, from the server's set", () => {
  assert.equal(fallbackReason({ traceId: "t", paths: [], abstained: true }), "abstained");
  assert.equal(fallbackReason({ traceId: "t", paths: [], abstained: false }), "empty");
  assert.equal(fallbackReason({ traceId: "t", paths: ["src/a.cpp"], abstained: false }), "preference");
  assert.equal(fallbackReason(undefined), "unattributed");
  // the server's vocabulary is the contract; every value here must be in it
  const serverSet = new Set([
    "abstained",
    "empty",
    "too_slow",
    "wrong_shape",
    "not_indexed",
    "stale",
    "preference",
    "unattributed",
  ]);
  for (const row of [{ abstained: true }, { paths: [] }, { paths: ["x"] }, undefined]) {
    assert.ok(serverSet.has(fallbackReason(row)));
  }
});

test("captured tool input, output and error are redacted before they are sent", () => {
  // Assembled at run time so the repo's own secret scanner does not flag the fixture.
  const pem = (edge) => `-----${edge} OPENSSH PRIVATE` + " KEY-----";
  const awsId = "AKIA" + "IOSFODNN7EXAMPLE";
  const key = [pem("BEGIN"), "b3BlbnNzaC1rZXktdjEAAAAA", pem("END")];
  const body = buildObservation(
    "PostToolUseFailure",
    {
      session_id: "s1",
      tool_name: "Bash",
      tool_input: {
        command: "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 curl -H 'Authorization: Bearer sk-live-abc' x",
      },
      tool_response: {
        stdout: `${key.join("\n")}\n${awsId}\npassword = hunter2\nxoxb-1234567890-abcdefghij`,
        error: "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln rejected; api_key: 's3cr3t'",
      },
    },
    scope,
  );
  const sent = [body.tool_input, body.tool_output, body.error].join("\n");
  for (const secret of [
    "ghp_abcdefghij",
    "sk-live-abc",
    "b3BlbnNzaC1rZXkt",
    awsId,
    "hunter2",
    "xoxb-1234567890",
    "eyJhbGciOiJIUzI1NiJ9",
    "s3cr3t",
  ]) {
    assert.equal(sent.includes(secret), false, `${secret} leaked`);
  }
  assert.match(body.tool_input, /curl -H/, "the rest of the command survives");
  assert.deepEqual(Object.keys(JSON.parse(body.tool_input)), ["command"], "redacted JSON still parses");
});

test("redaction leaves ordinary text alone", () => {
  const body = buildObservation(
    "PostToolUse",
    { session_id: "s1", tool_name: "Bash", tool_input: { command: "echo max_tokens=800" }, tool_response: "ok" },
    scope,
  );
  assert.match(body.tool_input, /max_tokens=800/);
});

// The end of a test run a recorded session made: 667 tests over parallel
// workers, whose databases the runner destroys after its verdict.
const DJANGO_END =
  "----------------------------------------------------------------------\nRan 667 tests in 1.064s\n\nOK (skipped=1)\n" +
  "Destroying test database for alias 'default'...\n".repeat(7) +
  "Destroying test database for alias 'other'...\n".repeat(6) +
  "Destroying test database for alias 'other'...";

test("a command's long output keeps its end, where the runner's verdict is", () => {
  const stdout = "Creating test database for alias 'default'...\n" + ".".repeat(4000) + "\n" + DJANGO_END;
  const body = buildObservation(
    "PostToolUse",
    {
      session_id: "s1",
      tool_name: "Bash",
      tool_input: { command: "python tests/runtests.py migrations" },
      tool_response: { stdout, stderr: "", interrupted: false, isImage: false, noOutputExpected: false },
    },
    scope,
  );
  assert.ok(body.tool_output.length <= 800);
  // Still the JSON the tool answered with: the stream gave up its start.
  const sent = JSON.parse(body.tool_output);
  assert.deepEqual(Object.keys(sent), ["stdout", "stderr", "interrupted", "isImage", "noOutputExpected"]);
  assert.match(sent.stdout, /^…\[\d+ chars elided\]\n/);
  assert.match(sent.stdout, /\nOK \(skipped=1\)\nDestroying/);
  assert.ok(sent.stdout.endsWith("Destroying test database for alias 'other'..."));
  assert.equal(sent.stdout.includes("Creating test database"), false);
});

test("a failed command's long error text keeps its end", () => {
  const error =
    "Exit code 1\n" +
    "x".repeat(3000) +
    "\n tests finished: 42 passed, 1 exceptions, \nin 5.02 seconds \nDO *NOT* COMMIT!";
  const body = buildObservation(
    "PostToolUseFailure",
    { session_id: "s1", tool_name: "Bash", tool_input: { command: "bin/test sympy/solvers" }, error },
    scope,
  );
  assert.ok(body.error.length <= 600);
  assert.match(
    body.error,
    /^…\[\d+ chars elided\]\n tests finished: 42 passed, 1 exceptions, \nin 5\.02 seconds \nDO \*NOT\* COMMIT!$/,
  );
});

test("a long command keeps both ends: the line that runs the tests is its last", () => {
  const command =
    "cd /workspace; python - <<'EOF'\np='src/flask/blueprints.py'\ns=open(p).read()\n" +
    "s=s.replace('''a''','''b''',1)\n".repeat(40) +
    "open(p,'w').write(s)\nEOF\ngit diff --stat; python -m pytest tests/test_blueprints.py -q 2>&1 | tail -3";
  const body = buildObservation(
    "PostToolUse",
    {
      session_id: "s1",
      tool_name: "Bash",
      tool_input: { command, description: "Apply the fix and run the tests" },
      tool_response: { stdout: "60 passed in 0.12s", stderr: "" },
    },
    scope,
  );
  assert.ok(body.tool_input.length <= 800);
  const sent = JSON.parse(body.tool_input);
  assert.equal(sent.description, "Apply the fix and run the tests");
  assert.ok(sent.command.startsWith("cd /workspace; python - <<'EOF'\np='src/flask/blueprints.py'"));
  assert.match(sent.command, /…\[\d+ chars elided\]\n/);
  assert.ok(
    sent.command.endsWith("\nEOF\ngit diff --stat; python -m pytest tests/test_blueprints.py -q 2>&1 | tail -3"),
  );
});

test("the cut sends no more than before and leaves a short text and other tools' output as they were", () => {
  const short = { stdout: "a\nb", stderr: "", interrupted: false };
  const ran = (tool_response) =>
    buildObservation(
      "PostToolUse",
      { session_id: "s1", tool_name: "Bash", tool_input: { command: "ls" }, tool_response },
      scope,
    );
  assert.equal(ran(short).tool_output, JSON.stringify(short));
  // A string response, and text whose escapes cost room.
  assert.match(
    ran("y".repeat(2000) + "\n2 passed in 0.03s").tool_output,
    /^…\[\d+ chars elided\]\n2 passed in 0\.03s$/,
  );
  for (const stdout of ['"\\\n'.repeat(900), "é\t".repeat(2000), "z".repeat(5000)]) {
    assert.ok(ran({ stdout, stderr: "" }).tool_output.length <= 800);
    assert.ok(ran({ stdout, stderr: "e".repeat(5000) }).tool_output.length <= 800);
  }
  // Two long streams share the room: still the tool's JSON, each with its end.
  const streams = { stdout: "z".repeat(5000) + "\n2 passed in 0.03s", stderr: "e".repeat(4990) + "\nwarning: w" };
  const both = ran(streams).tool_output;
  assert.ok(both.length <= 800);
  assert.match(JSON.parse(both).stdout, /^…\[5000 chars elided\]\n2 passed in 0\.03s$/);
  assert.match(JSON.parse(both).stderr, /^…\[4990 chars elided\]\nwarning: w$/);
  // Strings short enough to be redacted whole, in an answer whose JSON is not:
  // two streams of 9,000 characters, and one of 17,000 whose line feeds cost two.
  const wide = JSON.parse(
    ran({ stdout: "z".repeat(9000) + "\n2 passed in 0.03s", stderr: "e".repeat(9000) + "\nwarning: w" }).tool_output,
  );
  assert.match(wide.stdout, /^…\[9000 chars elided\]\n2 passed in 0\.03s$/);
  assert.match(wide.stderr, /^…\[9000 chars elided\]\nwarning: w$/);
  const lines = ran({ stdout: ".....\n".repeat(2830) + "2 passed in 0.03s", stderr: "" }).tool_output;
  assert.ok(lines.length <= 800);
  assert.match(JSON.parse(lines).stdout, /^…\[\d+ chars elided\]\n(?:\.{5}\n)+2 passed in 0\.03s$/);
  // The mark counts from the whole output, however much of it was read.
  const long = ran("y".repeat(100_000) + "\n2 passed in 0.03s").tool_output;
  assert.equal(long, "…[100000 chars elided]\n2 passed in 0.03s");
  // A secret in the kept end is redacted before the cut.
  const secret = "x".repeat(3000) + "\nexport GITHUB_TOKEN=ghp_" + "a1B2".repeat(9) + "\n1 passed in 0.1s";
  const sent = ran({ stdout: secret, stderr: "" }).tool_output;
  assert.match(sent, /1 passed in 0\.1s/);
  assert.equal(sent.includes("ghp_a1B2"), false);
  // A file read keeps its start, as before.
  const read = buildObservation(
    "PostToolUse",
    {
      session_id: "s1",
      tool_name: "Read",
      tool_input: { file_path: "a.py" },
      tool_response: "head\n" + "x".repeat(5000),
    },
    scope,
  );
  assert.ok(read.tool_output.startsWith("head\n") && read.tool_output.endsWith("…[truncated]"));
});

test("withoutMiddle keeps whole lines at the end and counts what it left out", () => {
  assert.equal(withoutMiddle("short", 0, 10), "short");
  assert.equal(withoutMiddle("aaaa\nbbbb\ncccc", 0, 7), "…[9 chars elided]\ncccc");
  assert.equal(withoutMiddle("aaaa\nbbbb\ncccc", 3, 7), "aaa…[6 chars elided]\ncccc");
  // One long line has no line start to cut at.
  assert.equal(withoutMiddle("abcdefghij", 0, 4), "…[6 chars elided]ghij");
  // A trailing line break is not a line of its own.
  assert.equal(withoutMiddle("abcdefghij\n", 0, 4), "…[7 chars elided]hij\n");
  // An end that begins a line keeps that line.
  assert.equal(withoutMiddle("aaaa\nbbbb\ncccc", 0, 9), "…[5 chars elided]bbbb\ncccc");
  // The ends of a longer text: the mark counts what that text lost.
  assert.equal(
    withoutMiddle("aaaa\nbbbb\ncccc", 0, 7, (c) => c, 100),
    "…[95 chars elided]\ncccc",
  );
});

test("answerScope: a code answer's repository is the one the call named, else the checkout's indexed entry", async () => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-capture-scope-")));
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-capture-scope-tmp-")));
  const url = "http://127.0.0.1:9";
  try {
    execFileSync("git", ["init", "-q"], { cwd: dir });
    await withEnv({ TMPDIR: tmp, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN }, () => {
      // Outside an indexed checkout, only what the call named.
      assert.deepEqual(answerScope({ query: "x" }, dir), { org: "", namespace: "" });
      assert.deepEqual(answerScope({ namespace: "code-y" }, dir), { org: "", namespace: "code-y" });
      seedCache(dir, tmp, { ts: Date.now(), indexed: true, org: "o", namespace: "code-x", repo: "x/y", prefixes: [] });
      placeCache(tmp, url, "t");
      assert.deepEqual(answerScope({ query: "x" }, dir), { org: "o", namespace: "code-x" });
      assert.deepEqual(answerScope({ namespace: "code-x" }, dir), { org: "o", namespace: "code-x" });
      // Another namespace than the entry's takes no org from it: the token's.
      assert.deepEqual(answerScope({ namespace: "code-y" }, dir), { org: "", namespace: "code-y" });
      assert.deepEqual(answerScope({ namespace: "code-y", org: "p" }, dir), { org: "p", namespace: "code-y" });
    });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

// ---- the capture hook run as the host runs it ----

const CAPTURE = fileURLToPath(new URL("../hooks/loom-capture.mjs", import.meta.url));

/** A stand-in Loom that answers {} and keeps each request as {op, body};
 *  `close` drops it. Then `fn({url, seen, tmp, capture})`, where `capture(event,
 *  payload)` runs the capture hook in code mode with `tmp` as its home and
 *  temp directory. */
async function capturing(fn) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-capture-run-")));
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      seen.push({ op: String(req.url).replace("/v1/", ""), body: raw ? JSON.parse(raw) : {} });
      res.setHeader("content-type", "application/json");
      res.end("{}");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: url,
    LOOM_API_KEY: TOKEN,
    LOOM_MODE: "code",
  });
  const capture = (event, payload) =>
    new Promise((resolve) => {
      const child = spawn(process.execPath, [CAPTURE, event], { env, stdio: ["pipe", "ignore", "ignore"] });
      child.on("close", resolve);
      child.stdin.end(JSON.stringify({ hook_event_name: event, cwd: tmp, ...payload }));
    });
  try {
    return await fn({ url, seen, tmp, capture });
  } finally {
    server.closeAllConnections();
    server.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

const until = async (cond) => {
  for (let i = 0; i < 100 && !cond(); i++) await new Promise((r) => setTimeout(r, 50));
  return cond();
};

test("Stop and SessionEnd post the session's code hook events, and no other session's; off the record they post nothing", async () => {
  for (const event of ["Stop", "SessionEnd"]) {
    await capturing(async ({ url, seen, tmp, capture }) => {
      const spool = (session_id) => {
        const head = {
          v: 1,
          srv: url,
          tid: "t",
          org: "o",
          namespace: "code-x",
          session_id,
          client: "claude-code",
        };
        const file = tmpStatePath("code-events", `${url}|${head.tid}|o/code-x|${session_id}`, {
          ext: ".events.jsonl",
          tmp,
        });
        const line = { ...head, hook_version: "1.0.0", ev: { event_id: eventId(), ts_ms: Date.now(), tool: "Read" } };
        fs.writeFileSync(file, `${JSON.stringify(line)}\n`, { mode: 0o600 });
        return file;
      };
      const mine = spool("s1");
      const other = spool("s2");
      const posted = () => seen.filter((s) => s.op === "code.hook_events");
      // Off the record the spool is not claimed: the idle sweep of a session on the record posts it.
      await capture(event, { session_id: "s1", loom_off_record: true });
      assert.deepEqual([fs.existsSync(mine), fs.existsSync(other), posted()], [true, true, []], event);
      await capture(event, { session_id: "s1" });
      assert.ok(await until(() => posted().length === 1), event);
      assert.deepEqual(
        posted().map((p) => [p.body.session_id, p.body.events.length]),
        [["s1", 1]],
        event,
      );
      assert.deepEqual([fs.existsSync(mine), fs.existsSync(other)], [false, true], event);
    });
  }
});

test("a code answer that names no repository reports no outcome: it would land on the token's namespace", async () => {
  await capturing(async ({ seen, tmp, capture }) => {
    const read = { session_id: "s1", tool_name: "Read", tool_input: { file_path: path.join(tmp, "parser.py") } };
    const held = (namespace) =>
      writeJsonFile(codeStashPath("s1", tmp), [
        { ts: Date.now(), traceId: "trace-1", paths: ["parser.py"], abstained: false, org: "", namespace },
      ]);
    held("");
    await capture("PostToolUse", read);
    // The same read after an answer for code-x is reported, to code-x.
    held("code-x");
    await capture("PostToolUse", read);
    const outcomes = () => seen.filter((s) => s.op === "code.outcome");
    assert.ok(await until(() => outcomes().length > 0));
    assert.deepEqual(
      outcomes().map((o) => [o.body.action, o.body.namespace, o.body.trace_run_id]),
      [["opened_file", "code-x", "trace-1"]],
    );
  });
});
