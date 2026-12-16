// Gemini CLI's adapter: recorded BeforeTool payloads as the policy's calls,
// each verdict as the one JSON object Gemini reads on stdout, whose reason the
// model gets whole, and the entry, started with `gemini` after the event: it answers a
// whole-file read through the real policy, records a call of the Loom tool
// the answer named, and posts the session's events at SessionEnd while the
// code plane runs and the session is on the record; the bundle's entry, which
// Gemini CLI runs, renews an agent's token that is due.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { ALLOW_BY_CLIENT } from "../lib/allow-output.mjs";
import {
  ALLOW_OUTPUT,
  CLIENT,
  READ_CAPS,
  SHELL_PREFIX,
  mcpTool,
  parse,
  reply,
  sessionOf,
} from "../lib/adapters/gemini.mjs";
import { CLIENT_IDS, ID_RE } from "../lib/code-contract.mjs";
import { estimateTokensRead } from "../lib/code-events.mjs";
import { MAX_REFUSAL_CHARS, readAnswer, refusalText, symbolAnswer } from "../lib/code-shunt.mjs";
import { agentTokenPath, proofHash } from "../lib/loom-client.mjs";
import { offholdPath } from "../lib/session-lineage.mjs";
import {
  DENYING_POLICY,
  PLUGIN,
  STALLING_MODULE,
  clientRefusal,
  clientTools,
  indexedSession,
  outlineAt,
  payload,
  pluginCopy,
  posted,
  runEntry,
} from "./code-hook-entry.mjs";

// As the fixtures carry it: with forward slashes on Windows too.
const CWD = path.resolve("/work/repo").replace(/\\/g, "/");
const SESSION = "590ba6ac-8ac8-450b-b33a-5a9171cfd566";
const ENTRY = path.join(PLUGIN, "hooks", "loom-code-shunt.mjs");
// The code hook bundle's entry (integrations/code-hook), which Gemini CLI runs.
const BUNDLE_ENTRY = path.join(PLUGIN, "..", "code-hook", "hooks", "loom-code-shunt.mjs");
/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

const callId = (p) =>
  crypto
    .createHash("sha256")
    .update(JSON.stringify([p.session_id, p.timestamp, p.tool_name, p.tool_input]))
    .digest("hex");

test("a Gemini read_file is the policy's read, its 1-based inclusive lines as offset and limit", () => {
  const whole = payload("gemini", "read-file", CWD);
  assert.deepEqual(parse(whole), {
    client: "gemini",
    session_id: SESSION,
    tool_use_id: callId(whole),
    prompt_id: "",
    cwd: CWD,
    tool: "read_file",
    enforce: true,
    kind: "read",
    read: { path: "src/a.cpp", offset: undefined, limit: undefined },
  });
  const ranged = parse(payload("gemini", "read-file-range", CWD));
  assert.deepEqual(ranged.read, { path: `${CWD}/src/a.cpp`, offset: 10, limit: 40 });
  const lines = (tool_input) => parse({ ...whole, tool_input: { file_path: "a", ...tool_input } })?.read;
  assert.deepEqual(lines({ end_line: 30 }), { path: "a", offset: 1, limit: 30 });
  assert.deepEqual(lines({ start_line: 801 }), { path: "a", offset: 801, limit: undefined });
  assert.deepEqual(lines({ start_line: 5, end_line: 5 }), { path: "a", offset: 5, limit: 1 });
  // A range Gemini refuses on its own is not judged.
  for (const bad of [{ start_line: 9, end_line: 3 }, { start_line: 0 }, { end_line: "x" }, { start_line: 1.5 }]) {
    assert.equal(lines(bad), undefined, JSON.stringify(bad));
  }
});

test("a Gemini grep is the policy's grep: content unless it asks for names only", () => {
  const grep = payload("gemini", "grep-search", CWD);
  assert.deepEqual(parse(grep), {
    client: "gemini",
    session_id: SESSION,
    tool_use_id: callId(grep),
    prompt_id: "",
    cwd: CWD,
    tool: "grep_search",
    enforce: true,
    kind: "grep",
    grep: {
      pattern: "renameTempPartAndAdd",
      path: "src",
      glob: "*.cpp",
      output_mode: "files_with_matches",
      wants_lines: false,
    },
  });
  // search_file_content is grep_search's older name; with no directory the search runs from cwd.
  const lines = parse({ ...grep, tool_name: "search_file_content", tool_input: { pattern: "f1" } });
  assert.deepEqual(
    [lines.tool, lines.grep],
    [
      "search_file_content",
      { pattern: "f1", path: undefined, glob: undefined, output_mode: "content", wants_lines: false },
    ],
  );
});

test("a Gemini shell command runs in its dir_path; a Loom tool an answer names is a tool_call; nothing else is judged", () => {
  const src = path.join(CWD, "src");
  const shell = payload("gemini", "shell", CWD);
  assert.deepEqual(parse(shell), {
    client: "gemini",
    session_id: SESSION,
    tool_use_id: callId(shell),
    prompt_id: "",
    cwd: src,
    tool: "run_shell_command",
    enforce: true,
    kind: "shell",
    shell: { command: "cat a.cpp", cwd: src },
  });
  assert.equal(parse({ ...shell, tool_input: { command: "ls" } }).shell.cwd, CWD);
  const symbol = parse(payload("gemini", "mcp-symbol", CWD));
  assert.deepEqual(
    [symbol.tool, symbol.kind, symbol.tool_call, symbol.session_id],
    ["loom_code_symbol", "tool_call", { op: "code.symbol" }, SESSION],
  );
  assert.deepEqual(parse({ ...shell, tool_name: "mcp_loom_loom_code_callers" }).tool_call, { op: "code.callers" });
  for (const tool_name of ["mcp_loom_loom_code_read", "read_many_files", "glob", "write_file", "Read", ""]) {
    assert.equal(parse({ ...shell, tool_name }), null, tool_name);
  }
});

test("a Gemini call's id is a digest of its session, time, tool and input", () => {
  const read = payload("gemini", "read-file", CWD);
  const id = parse(read).tool_use_id;
  assert.match(id, ID_RE);
  assert.equal(parse(structuredClone(read)).tool_use_id, id, "the same call names the same id");
  assert.notEqual(parse({ ...read, timestamp: "2026-12-08T10:15:02.115Z" }).tool_use_id, id);
  assert.equal(sessionOf(payload("gemini", "session-end", CWD)), SESSION);
});

test("Gemini reads one JSON object on stdout: {} to allow, a deny with the refusal as its reason", () => {
  assert.equal(CLIENT, "gemini");
  assert.ok(CLIENT_IDS.includes(CLIENT));
  assert.equal(ALLOW_OUTPUT, ALLOW_BY_CLIENT[CLIENT]);
  assert.equal(ALLOW_OUTPUT, "{}");
  assert.deepEqual(reply({ action: "allow", events: [] }), { stdout: "{}", exitCode: 0 });
  // Gemini's adapter asks for no rewrite: one reaching it is an allow.
  assert.deepEqual(reply({ action: "rewrite", input: { pattern: "x" }, events: [] }), { stdout: "{}", exitCode: 0 });
  assert.deepEqual(reply({ action: "deny", text: 'no "x"\nnext', events: [] }), {
    stdout: '{"decision":"deny","reason":"no \\"x\\"\\nnext"}',
    exitCode: 0,
  });
  assert.equal(SHELL_PREFIX, "Shell");
});

test("Gemini gives the model a denied call's reason, whole, as the call's error", () => {
  const got = clientRefusal("gemini");
  assert.equal(got.name, "read_file");
  const prefix = "Tool execution blocked: ";
  assert.ok(got.response.error.startsWith(prefix), got.response.error);
  const text = got.response.error.slice(prefix.length);
  assert.match(text, /^Answered from the Loom code index at [0-9a-f]{7} instead of running read_file on src\/a\.cpp;/);
  assert.match(text, /call mcp_loom_loom_code_symbol name="<qualified name>" namespace="code-x"/);
  assert.match(text, /repeat the identical call once\.$/);
  assert.equal(JSON.parse(reply({ action: "deny", text, events: [] }).stdout).reason, text);
});

test("what Gemini shows of one read_file: the first 2,000 lines", () => {
  assert.deepEqual(READ_CAPS, { read_file: { lines: 2000 } });
  assert.ok(Object.isFrozen(READ_CAPS) && Object.isFrozen(READ_CAPS.read_file));
  const bytes = 300 * 1024;
  const cap = READ_CAPS.read_file;
  // A whole read of 3,000 lines shows 2,000 of them; one of 1,000 shows them all.
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, cap }), 51200);
  assert.equal(estimateTokensRead({ bytes, lineCount: 1000, cap }), 76800);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, offset: 1, limit: 2500, cap }), 51200);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, offset: 1, limit: 300, cap }), 7680);
});

test("a refusal of the maximum size reaches Gemini's model whole, naming tools its model sees", () => {
  const tools = clientTools("gemini");
  for (const tool of ["read_file", "grep_search", "run_shell_command"]) assert.ok(tools.includes(tool), tool);
  for (const op of ["code.symbol", "code.callers", "code.outline"]) assert.ok(tools.includes(mcpTool(op)), op);
  assert.equal(mcpTool("code.symbol"), "mcp_loom_loom_code_symbol");
  const declarations = Array.from({ length: 400 }, (_, i) => ({
    qualified_name: `pkg.module.Class.method_${i}`,
    signature: `def method_${i}(self, context, limit)`,
    start_line: i * 10 + 1,
    end_line: i * 10 + 9,
  }));
  const answer = readAnswer({ path: "a.py", lineCount: 4000, sha: "abc", namespace: "n", declarations, mcpTool });
  const text = refusalText({ sha: "abc", tool: "read_file", path: "a.py", answer });
  assert.ok(text.length <= MAX_REFUSAL_CHARS, String(text.length));
  assert.match(text, /more declarations omitted; call mcp_loom_loom_code_outline path="a\.py" namespace="n" for all\n/);
  const { stdout } = reply({ action: "deny", text, events: [] });
  assert.equal(JSON.parse(stdout).reason, text);
  const symbol = symbolAnswer({
    pattern: "Foo",
    symbol: "Foo",
    definition: { path: "a.py", start_line: 3, end_line: 9 },
    sha: "abc",
    namespace: "n",
    mcpTool,
  });
  for (const named of `${symbol.head} ${symbol.tail}`.match(/mcp_\w+/g)) assert.ok(tools.includes(named), named);
});

test("the entry started with `gemini` prints the verdict as one JSON object, {} for anything it cannot judge, and exits 0", async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const read = await runEntry(copy.entry, ["PreToolUse", "gemini"], payload("gemini", "read-file", CWD));
    assert.deepEqual([read.status, read.stdout], [0, '{"decision":"deny","reason":"judged gemini read"}\n']);
    const unread = [
      "",
      "not json",
      "[1,2]",
      JSON.stringify({ tool_name: "write_file", tool_input: { file_path: "a" } }),
      JSON.stringify(payload("claude-code", "read", CWD)),
    ];
    for (const input of unread) {
      const r = await runEntry(copy.entry, ["PreToolUse", "gemini"], input);
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, "{}\n", ""], input);
    }
  } finally {
    copy.cleanup();
  }
});

test("under Gemini a closed stdout ends the hook with exit 0", { skip: process.platform === "win32" }, async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const closed = await runEntry(copy.entry, ["PreToolUse", "gemini"], payload("gemini", "read-file", CWD), {
      closeStdout: true,
    });
    assert.deepEqual([closed.status, closed.stderr], [0, ""]);
  } finally {
    copy.cleanup();
  }
});

test("a Gemini adapter that fails to load, and a policy that never finishes, give {} and exit 0", async () => {
  const cases = [
    [{ "lib/adapters/gemini.mjs": "throw new Error('adapter failed to load');\n" }, false],
    [{ "lib/code-policy.mjs": STALLING_MODULE }, true],
  ];
  for (const [replaced, stalls] of cases) {
    const copy = pluginCopy(replaced);
    try {
      const r = await runEntry(copy.entry, ["PreToolUse", "gemini"], payload("gemini", "read-file", CWD));
      const what = Object.keys(replaced)[0];
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, "{}\n", ""], what);
      // A stall ends at the entry's 4 s deadline.
      if (stalls) assert.ok(r.ms >= 3900 && r.ms < 5000, `${what}: ${r.ms} ms`);
    } finally {
      copy.cleanup();
    }
  }
});

test("under Gemini the hook answers a whole-file read, records the Loom tool call that follows it, and posts the session at its end while the code plane runs and the session is on the record", async () => {
  const session = await indexedSession({
    "/v1/code.outline": outlineAt,
    "/v1/code.hook_events": () => ({ accepted: 3 }),
  });
  try {
    // The server takes no events yet: the spool keeps them until the session ends.
    const gemini = (name, env) =>
      session.run(
        [name === "session-end" ? "SessionEnd" : "PreToolUse", "gemini"],
        payload("gemini", name, session.dir),
        env,
      );

    const read = await gemini("read-file");
    assert.equal(read.status, 0);
    const reason = JSON.parse(read.stdout).reason;
    assert.match(
      reason,
      /^Answered from the Loom code index at [0-9a-f]{7} instead of running read_file on src\/a\.cpp;/,
    );
    assert.match(reason, /call mcp_loom_loom_code_symbol name="<qualified name>" namespace="code-x"/);
    // Another tool's whole read of the answered file runs: it works around the answer.
    const shell = await gemini("shell");
    assert.deepEqual([shell.status, shell.stdout], [0, "{}\n"]);
    // The Loom tool the answer named, called next, is recorded and runs.
    const follow = await gemini("mcp-symbol");
    assert.deepEqual([follow.status, follow.stdout], [0, "{}\n"]);

    session.takeEvents();
    // With the code plane off, the session's end leaves its spool for later.
    const spools = () =>
      fs.readdirSync(session.tmp).filter((n) => /^loom-code-events-[0-9a-f]{12}\.events\.jsonl$/.test(n));
    const off = await gemini("session-end", { LOOM_MODE: "memory" });
    assert.deepEqual([off.status, off.stdout, spools().length], [0, "{}\n", 1]);
    // So does the end of a session held off the record: the spool waits for the idle sweep.
    const hookEvents = () => session.seen.filter((s) => s.url === "/v1/code.hook_events");
    const hold = offholdPath(SESSION, { tmp: session.tmp });
    fs.writeFileSync(hold, "");
    const held = await gemini("session-end");
    assert.deepEqual([held.status, held.stdout, spools().length, hookEvents().length], [0, "{}\n", 1, 0]);
    fs.rmSync(hold);
    const end = await gemini("session-end");
    assert.deepEqual([end.status, end.stdout], [0, "{}\n"]);
    const sent = await posted(session, "/v1/code.hook_events");
    assert.equal(sent.length, 1);
    const { body } = sent[0];
    assert.deepEqual([body.client, body.session_id, body.namespace], ["gemini", SESSION, "code-x"]);
    const [answered, around, followed] = body.events;
    assert.deepEqual(
      body.events.map((e) => [e.tool, e.decision, e.reason, e.follow]),
      [
        ["read_file", "answered", "", "none"],
        ["Shell:cat", "ran_locally", "repeat_allowed", "worked_around"],
        ["loom_code_symbol", "observed", "tool_follow", "followed"],
      ],
    );
    assert.equal(answered.answer_tool, "code.symbol");
    assert.equal(around.follows_event, answered.event_id);
    assert.equal(followed.follows_event, answered.event_id);
  } finally {
    session.close();
  }
});

test("under Gemini the bundle's entry renews an agent's token that is due, and writes no retry mark", async () => {
  const session = await indexedSession(
    { "/oauth/token": () => ({ access_token: TOKEN, expires_in: 3600 }), "/v1/code.outline": outlineAt },
    { entry: BUNDLE_ENTRY },
  );
  try {
    const agent = { HOME: session.tmp, LOOM_CLIENT_ID: "fleet", LOOM_WORKLOAD_TOKEN: "w1" };
    const file = agentTokenPath(agent);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    // Due for renewal, under five minutes left, and still usable.
    const now = Date.now() / 1000;
    const saved = {
      client_id: "fleet",
      server: session.url,
      proof: proofHash(agent),
      token: TOKEN,
      exp: now + 120,
      ttl: 3600,
    };
    fs.writeFileSync(file, JSON.stringify(saved));
    const read = await session.run(["PreToolUse", "gemini"], payload("gemini", "read-file", session.dir), {
      ...agent,
      LOOM_API_KEY: "",
    });
    assert.equal(read.status, 0);
    assert.match(JSON.parse(read.stdout).reason, /^Answered from the Loom code index/);
    // The bundle's renewal script exchanged the workload token and saved what it got.
    assert.deepEqual(
      session.seen.filter((s) => s.url === "/oauth/token").map((s) => [s.body.client_id, s.body.subject_token]),
      [["fleet", "w1"]],
    );
    const renewed = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.ok(renewed.exp > now + 3000, String(renewed.exp - now));
    assert.equal("retry_at" in renewed, false);
  } finally {
    session.close();
  }
});
