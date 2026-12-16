// Copilot CLI's adapter: payload fixtures in Copilot's documented camelCase
// preToolUse and sessionEnd shapes as the policy's calls, each verdict as the
// exact bytes Copilot reads, and the entry, started as `PreToolUse copilot`
// and `SessionEnd copilot`, printing Copilot's allow output and exiting 0
// whatever fails or hangs: Copilot denies a call whose hook exits otherwise.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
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
} from "../lib/adapters/copilot.mjs";
import { MAX_REFUSAL_CHARS, readAnswer, refusalText } from "../lib/code-shunt.mjs";
import { CLIENT_IDS, ID_RE } from "../lib/code-contract.mjs";
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import {
  DENYING_POLICY,
  STALLING_MODULE,
  clientTools,
  indexedSession,
  outlineAt,
  payload,
  pluginCopy,
  posted,
  runEntry,
} from "./code-hook-entry.mjs";

const CWD = "/work/repo";
const posix = process.platform !== "win32";
const base = { client: "copilot", session_id: "5d1c2a90-cp01", prompt_id: "", cwd: CWD };
const deny = (text) => JSON.stringify({ permissionDecision: "deny", permissionDecisionReason: text });
/** A call without its derived id, which `ids` checks apart. */
const withoutId = ({ tool_use_id, ...call }) => call;
/** The 64-bit FNV-1a digest of `text`'s UTF-8 bytes, in BigInt as the algorithm states it. */
const fnv1a64 = (text) => {
  let h = 0xcbf29ce484222325n;
  for (const byte of Buffer.from(text)) h = BigInt.asUintN(64, (h ^ BigInt(byte)) * 0x100000001b3n);
  return h.toString(16).padStart(16, "0");
};

test("Copilot's view, grep, rg and bash payloads are the policy's calls; view, grep, rg and bash in an earlier shell are only observed", () => {
  assert.deepEqual(withoutId(parse(payload("copilot", "view", CWD))), {
    ...base,
    tool: "view",
    kind: "read",
    // view_range [10, 49] is 40 lines from line 10.
    read: { path: `${CWD}/src/a.cpp`, offset: 10, limit: 40 },
    enforce: false,
  });
  // toolArgs sent as a JSON string is read as its object.
  assert.deepEqual(withoutId(parse(payload("copilot", "grep-args-string", CWD))), {
    ...base,
    tool: "rg",
    kind: "grep",
    grep: { pattern: "renameTempPartAndAdd", path: "src/a.h", glob: "", output_mode: "", wants_lines: false },
    enforce: false,
  });
  assert.deepEqual(withoutId(parse(payload("copilot", "bash", CWD))), {
    ...base,
    tool: "bash",
    kind: "shell",
    shell: { command: "cat src/a.cpp", cwd: CWD },
    enforce: true,
  });
  // Sent after a `cd src` call in shell 3: Copilot runs it in src; the payload names the session's directory.
  assert.deepEqual(withoutId(parse(payload("copilot", "bash-shell-id", CWD))), {
    ...base,
    tool: "bash",
    kind: "shell",
    shell: { command: "cat a.cpp", cwd: CWD },
    enforce: false,
  });
  const bash = payload("copilot", "bash", CWD);
  const named = (shellId) => parse({ ...bash, toolArgs: { ...bash.toolArgs, shellId } }).enforce;
  assert.deepEqual(
    [named(3), named(""), named(null)],
    [false, false, true],
    "only a call naming no shell starts a new one",
  );
  const view = payload("copilot", "view", CWD);
  const span = (view_range) => parse({ ...view, toolArgs: { file_path: "a.cpp", view_range } })?.read;
  assert.deepEqual(span(undefined), { path: "a.cpp" }, "no range: the whole file");
  assert.deepEqual(span(null), { path: "a.cpp" }, "a null range, as a strict tool schema sends it: the whole file");
  assert.deepEqual(span([5, -1]), { path: "a.cpp", offset: 5, limit: Number.MAX_SAFE_INTEGER }, "to the end");
  for (const bad of [[0, 3], [5, 4], [5], "1-3", [1.5, 3]]) assert.equal(span(bad), undefined, JSON.stringify(bad));
});

test("a Copilot call's id is the FNV-1a digest of its session, time, tool and arguments", () => {
  assert.deepEqual(["", "a", "foobar"].map(fnv1a64), ["cbf29ce484222325", "af63dc4c8601ec8c", "85944171f73967e8"]);
  const view = payload("copilot", "view", CWD);
  const id = parse(view).tool_use_id;
  assert.equal(id, fnv1a64(JSON.stringify([view.sessionId, view.timestamp, view.toolName, view.toolArgs])));
  assert.match(id, ID_RE);
  // Multi-byte text and a long argument string, as a heredoc sends, hash as their UTF-8 bytes.
  const bash = payload("copilot", "bash", CWD);
  const toolArgs = JSON.stringify({ command: `cat <<'EOF' > é.txt\n${"ü€𝄞 ".repeat(5000)}\nEOF` });
  assert.equal(
    parse({ ...bash, toolArgs }).tool_use_id,
    fnv1a64(JSON.stringify([bash.sessionId, bash.timestamp, bash.toolName, toolArgs])),
  );
  assert.equal(parse(structuredClone(view)).tool_use_id, id, "the same call has the same id");
  for (const other of [
    { ...view, timestamp: view.timestamp + 1 },
    { ...view, sessionId: "other" },
    { ...view, toolArgs: { ...view.toolArgs, view_range: [10, 50] } },
  ]) {
    assert.notEqual(parse(other).tool_use_id, id);
  }
});

test("a Copilot bash command with nothing to judge ends before node:crypto loads", { skip: !posix }, async () => {
  // Copilot starts the hook before every bash call. A preload writes at exit
  // whether node:crypto loaded; a judged call, which loads it to claim the
  // call, shows the probe sees it.
  const probe =
    'process.on("exit", () => process.stderr.write(String(process.moduleLoadList.includes("NativeModule crypto"))));\n';
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY, "crypto-probe.cjs": probe });
  try {
    const env = { NODE_OPTIONS: `--require ${path.join(path.dirname(copy.entry), "..", "crypto-probe.cjs")}` };
    const bash = payload("copilot", "bash", CWD);
    const run = (command) =>
      runEntry(copy.entry, ["PreToolUse", "copilot"], { ...bash, toolArgs: { command } }, { env });
    const idle = await run("npm test");
    assert.deepEqual([idle.status, idle.stdout, idle.stderr], [0, "{}\n", "false"]);
    const judged = await run("cat src/a.cpp");
    assert.deepEqual([judged.status, judged.stdout, judged.stderr], [0, `${deny("judged copilot shell")}\n`, "true"]);
  } finally {
    copy.cleanup();
  }
});

test("a Copilot call that lacks the field it is judged by is not judged", () => {
  const view = payload("copilot", "view", CWD);
  const unjudged = [
    { ...view, toolArgs: { view_range: [1, 2] } },
    { ...view, toolName: "grep", toolArgs: { path: "src" } },
    { ...view, toolName: "bash", toolArgs: {} },
    { ...view, toolArgs: "{not json" },
    { ...view, toolArgs: "[1,2]" },
    { ...view, toolName: "create" },
    { ...view, toolName: "edit" },
    { ...view, toolName: "glob" },
    { ...view, toolName: "loom_code_read" },
    // Claude Code's spellings are not Copilot's.
    { ...view, toolName: "Read" },
    { tool_name: "view", tool_input: { path: "a" }, cwd: CWD },
  ];
  for (const p of unjudged) assert.equal(parse(p), null, JSON.stringify([p.toolName, p.toolArgs]));
});

test("a Copilot call of the Loom tool an answer names is a tool_call, whatever its server prefix", () => {
  const mcp = payload("copilot", "mcp-symbol", CWD);
  assert.deepEqual(withoutId(parse(mcp)), {
    ...base,
    tool: "loom_code_symbol",
    kind: "tool_call",
    tool_call: { op: "code.symbol" },
    enforce: true,
  });
  for (const toolName of ["loom-loom_code_callers", "loom/loom_code_callers", "mcp__loom__loom_code_callers"]) {
    assert.deepEqual(parse({ ...mcp, toolName }).tool_call, { op: "code.callers" }, toolName);
    assert.equal(parse({ ...mcp, toolName }).tool, mcpTool("code.callers"));
  }
  assert.equal(sessionOf(payload("copilot", "session-end", CWD)), "5d1c2a90-cp01");
});

test("each verdict is the exact output Copilot reads, its allow output from the one table", () => {
  assert.equal(CLIENT, "copilot");
  assert.ok(CLIENT_IDS.includes(CLIENT));
  assert.deepEqual([ALLOW_OUTPUT, ALLOW_BY_CLIENT.copilot], ["{}", "{}"]);
  assert.deepEqual([SHELL_PREFIX, READ_CAPS], ["Bash", {}]);
  assert.deepEqual(reply({ action: "allow", events: [] }), { stdout: "{}", exitCode: 0 });
  assert.deepEqual(reply({ action: "rewrite", input: {}, events: [] }), { stdout: "{}", exitCode: 0 });
  assert.deepEqual(reply({ action: "deny", text: "no", events: [] }), {
    stdout: '{"permissionDecision":"deny","permissionDecisionReason":"no"}',
    exitCode: 0,
  });
});

test("a refusal of the maximum size reaches Copilot's reason whole, naming tools its model sees", () => {
  const declarations = Array.from({ length: 400 }, (_, i) => ({
    qualified_name: `pkg.module.Class.method_${i}`,
    signature: `def method_${i}(self, context, limit)`,
    start_line: i * 10 + 1,
    end_line: i * 10 + 9,
  }));
  const answer = readAnswer({ path: "a.py", lineCount: 4000, sha: "abc", namespace: "n", declarations, mcpTool });
  const text = refusalText({ sha: "abc", tool: "cat", path: "a.py", answer });
  assert.ok(text.length <= MAX_REFUSAL_CHARS && text.length > MAX_REFUSAL_CHARS - 200, String(text.length));
  assert.equal(JSON.parse(reply({ action: "deny", text, events: [] }).stdout).permissionDecisionReason, text);
  for (const tool of new Set(text.match(/\bloom_[a-z_]+/g))) assert.ok(clientTools("copilot").includes(tool), tool);
});

test("the entry started as `PreToolUse copilot` prints the verdict, and Copilot's allow output for a payload it cannot read", async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    for (const [name, kind] of [
      ["view", "read"],
      ["grep-args-string", "grep"],
      ["bash", "shell"],
      ["mcp-symbol", "tool_call"],
    ]) {
      const r = await runEntry(copy.entry, ["PreToolUse", "copilot"], payload("copilot", name, CWD));
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, `${deny(`judged copilot ${kind}`)}\n`, ""], name);
    }
    for (const input of ["", "not json", "[1]", JSON.stringify({ toolName: "create", cwd: CWD })]) {
      const r = await runEntry(copy.entry, ["PreToolUse", "copilot"], input);
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, "{}\n", ""], input);
    }
  } finally {
    copy.cleanup();
  }
});

test("a Copilot bash issue search is neither asked of the tracker nor judged", async () => {
  const copy = pluginCopy({
    "lib/tracker-shunt.mjs":
      "export async function judgeTracker() { return { action: 'deny', text: 'tracker', events: [] }; }\n",
    "lib/code-policy.mjs": DENYING_POLICY,
  });
  try {
    const bash = payload("copilot", "bash", CWD);
    const r = await runEntry(copy.entry, ["PreToolUse", "copilot"], {
      ...bash,
      toolArgs: { ...bash.toolArgs, command: 'gh issue list --search "merge hangs"' },
    });
    assert.deepEqual([r.status, r.stdout, r.stderr], [0, "{}\n", ""]);
  } finally {
    copy.cleanup();
  }
});

test("an adapter or policy that throws, and one that never finishes, give Copilot's allow output and exit 0", async () => {
  const cases = [
    [{ "lib/adapters/copilot.mjs": "throw new Error('adapter failed to load');\n" }, false],
    [{ "lib/code-policy.mjs": "export async function judge() { throw new Error('policy failed'); }\n" }, false],
    [{ "lib/code-policy.mjs": STALLING_MODULE }, true],
  ];
  for (const [replaced, stalls] of cases) {
    const copy = pluginCopy(replaced);
    try {
      const r = await runEntry(copy.entry, ["PreToolUse", "copilot"], payload("copilot", "bash", CWD));
      const what = Object.keys(replaced)[0];
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, "{}\n", ""], what);
      // A stall ends at the entry's 4 s deadline.
      if (stalls) assert.ok(r.ms >= 3900 && r.ms < 5000, `${what}: ${r.ms} ms`);
    } finally {
      copy.cleanup();
    }
  }
});

test("a closed stdout ends Copilot's hook with exit 0", { skip: !posix }, async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const r = await runEntry(copy.entry, ["PreToolUse", "copilot"], payload("copilot", "bash", CWD), {
      closeStdout: true,
    });
    assert.deepEqual([r.status, r.stderr], [0, ""]);
  } finally {
    copy.cleanup();
  }
});

test("in an indexed checkout Copilot's view of a file, rg and a bash read in an earlier shell are observed, a view of anything else records nothing, a bash read is refused, the named tool's call followed, and the session's events posted at its end", async () => {
  const session = await indexedSession({
    "/v1/code.outline": outlineAt,
    "/v1/code.hook_events": () => ({ accepted: 5 }),
  });
  try {
    const { dir } = session;
    const view = (at) => ({ ...payload("copilot", "view", dir), toolArgs: { path: `${dir}/${at}` } });
    const roam = payload("copilot", "bash-shell-id", dir);
    // A view of a directory or of a missing path is no read of a file: no event.
    for (const p of [
      view("src"),
      view("src/gone.cpp"),
      view("src/a.cpp"),
      payload("copilot", "grep-args-string", dir),
      { ...roam, toolArgs: { ...roam.toolArgs, command: "cat src/a.cpp" } },
    ]) {
      const r = await session.run(["PreToolUse", "copilot"], p);
      assert.deepEqual([r.status, r.stdout], [0, "{}\n"], p.toolArgs.path || p.toolName);
    }
    assert.deepEqual(session.seen, [], "none of these is ever refused, so the index is not asked");
    const bash = await session.run(["PreToolUse", "copilot"], payload("copilot", "bash", dir));
    const reason = JSON.parse(bash.stdout).permissionDecisionReason;
    assert.equal(JSON.parse(bash.stdout).permissionDecision, "deny");
    assert.match(
      reason,
      /^Answered from the Loom code index at [0-9a-f]{7} instead of running cat on src\/a\.cpp; this is the result, not an error\.\n/,
    );
    for (const tool of reason.match(/\bloom_[a-z_]+/g)) assert.ok(clientTools("copilot").includes(tool), tool);
    const follow = await session.run(["PreToolUse", "copilot"], payload("copilot", "mcp-symbol", dir));
    assert.deepEqual([follow.status, follow.stdout], [0, "{}\n"]);
    const lines = session.spooled();
    assert.deepEqual(
      lines.map((l) => [l.client, l.session_id, l.ev.tool, l.ev.decision, l.ev.reason, l.ev.follow]),
      [
        ["copilot", "5d1c2a90-cp01", "view", "observed", "refusal_unverified", "none"],
        ["copilot", "5d1c2a90-cp01", "rg", "observed", "refusal_unverified", "none"],
        ["copilot", "5d1c2a90-cp01", "Bash:cat", "observed", "refusal_unverified", "none"],
        ["copilot", "5d1c2a90-cp01", "Bash:cat", "answered", "", "none"],
        ["copilot", "5d1c2a90-cp01", "loom_code_symbol", "observed", "tool_follow", "followed"],
      ],
    );
    assert.equal(lines[4].ev.follows_event, lines[3].ev.event_id);
    session.takeEvents();
    const end = await session.run(["SessionEnd", "copilot"], payload("copilot", "session-end", dir));
    assert.deepEqual([end.status, end.stdout], [0, "{}\n"]);
    const [post] = await posted(session, "/v1/code.hook_events");
    assert.deepEqual(
      [post.body.client, post.body.session_id, post.body.events.map((e) => e.event_id)],
      ["copilot", "5d1c2a90-cp01", lines.map((l) => l.ev.event_id)],
    );
  } finally {
    session.close();
  }
});

test("a Copilot session off the record is neither judged nor recorded, and its end posts no event", async () => {
  const session = await indexedSession({
    "/v1/code.outline": outlineAt,
    "/v1/code.hook_events": () => ({ accepted: 1 }),
  });
  try {
    const { dir, tmp } = session;
    const view = await session.run(["PreToolUse", "copilot"], payload("copilot", "view", dir));
    assert.deepEqual([view.status, view.stdout], [0, `${ALLOW_OUTPUT}\n`]);
    const before = session.spooled();
    assert.deepEqual(
      before.map((l) => l.ev.tool),
      ["view"],
      "a view before the session went off",
    );
    const bash = payload("copilot", "bash", dir);
    // The record is keyed by the session: Copilot's preToolUse payload has no session_id.
    assert.equal(bash.session_id, undefined);
    writeDurable(durablePath("sessions", bash.sessionId, { env: { HOME: tmp } }), {
      ...newRecord({ session_id: bash.sessionId }, 1, "copilot"),
      off: true,
      ever_off: true,
      spans: [[1, null]],
    });
    const r = await session.run(["PreToolUse", "copilot"], bash);
    assert.deepEqual([r.status, r.stdout, r.stderr], [0, `${ALLOW_OUTPUT}\n`, ""]);
    assert.deepEqual([session.seen, session.spooled()], [[], before], "the index is not asked and nothing is recorded");
    session.takeEvents();
    const end = await session.run(["SessionEnd", "copilot"], payload("copilot", "session-end", dir));
    assert.deepEqual([end.status, end.stdout, end.stderr], [0, `${ALLOW_OUTPUT}\n`, ""]);
    // A flush takes the spool before its flusher starts: the line still there was not posted.
    assert.deepEqual([session.seen, session.spooled()], [[], before], "the spool waits for the idle sweep");
  } finally {
    session.close();
  }
});
