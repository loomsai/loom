// Codex's adapter: its shell tool, whose input may be an argv array and may
// name the directory the command runs in, as the policy's call; Claude Code's
// output shapes for the verdict; the entry, started with `codex` after the
// event as the Codex plugin's hooks.json starts it; the start hook of a
// Codex fork; and a `loom: save`, a `loom: work` and its list through the
// Codex switch hook.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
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
} from "../lib/adapters/codex.mjs";
import { MAX_REFUSAL_CHARS, readAnswer, refusalText } from "../lib/code-shunt.mjs";
import { reply as claudeReply } from "../lib/adapters/claude-code.mjs";
import { CLIENT_IDS } from "../lib/code-contract.mjs";
import { takeLease } from "../lib/cursor-lease.mjs";
import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { noticesPath, readNotices } from "../lib/save-report.mjs";
import { confirmationText } from "../lib/session-switches.mjs";
import { appendTurn } from "../lib/turn-journal.mjs";
import { newRecord, sessionView } from "../lib/session-lineage.mjs";
import { DENYING_POLICY, payload, pluginCopy, runEntry } from "./code-hook-entry.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const CWD = path.resolve("/work/repo");
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${b64({ alg: "none" })}.${b64({ org: "acme", namespaces: ["coding"], sub: "tester" })}.sig`;

test("a Codex shell call is the policy's call, run in its workdir, with the turn as its prompt", () => {
  const src = path.join(CWD, "src");
  assert.deepEqual(parse(payload("codex", "shell-argv", CWD)), {
    client: "codex",
    session_id: "019a-cx01",
    tool_use_id: "call_01shell",
    prompt_id: "turn-7",
    cwd: src,
    tool: "shell",
    kind: "shell",
    // The `bash -lc` wrapper is stripped.
    shell: { command: "cat a.cpp", cwd: src },
    enforce: true,
  });
  const exec = parse(payload("codex", "exec-command", CWD));
  assert.deepEqual(
    [exec.tool, path.resolve(exec.cwd), exec.shell.command],
    ["exec_command", CWD, "grep -n renameTempPartAndAdd src/a.h"],
  );
  // An absolute workdir is the directory; the other shell tool names are shell calls too.
  for (const tool_name of ["Bash", "local_shell"]) {
    const call = parse({ tool_name, cwd: CWD, tool_input: { command: "ls", workdir: "/elsewhere" } });
    assert.equal(call.shell.cwd, path.resolve("/elsewhere"), tool_name);
  }
});

test("Codex has no Read or Grep tool: a payload that names another tool is not judged", () => {
  for (const tool_name of ["Read", "Grep", "apply_patch", ""]) {
    assert.equal(parse({ tool_name, cwd: CWD, tool_input: { file_path: "a" } }), null, tool_name);
  }
});

test("a Codex call of the Loom tool an answer names is a tool_call; another Loom tool is not judged", () => {
  const base = { cwd: CWD, session_id: "019a-cx01", turn_id: "turn-7", tool_input: { name: "f" } };
  for (const [tool_name, op] of [
    ["mcp__loom__loom_code_symbol", "code.symbol"],
    ["mcp__plugin_loom_loom__loom_code_callers", "code.callers"],
  ]) {
    const call = parse({ ...base, tool_name });
    assert.deepEqual(
      [call.client, call.session_id, call.prompt_id, call.cwd, call.tool, call.kind, call.tool_call, call.enforce],
      ["codex", "019a-cx01", "turn-7", CWD, mcpTool(op), "tool_call", { op }, true],
      tool_name,
    );
  }
  for (const tool_name of ["mcp__loom__loom_code_read", "mcp__loom__loom_memory_get", "loom_code_symbols"]) {
    assert.equal(parse({ ...base, tool_name }), null, tool_name);
  }
  // Codex documents no cap on what one call shows the model.
  assert.deepEqual(READ_CAPS, {});
});

test("Codex hands the hook its Loom MCP calls, as recorded: a symbol lookup is a tool_call, a rename plan a rename_plan", () => {
  // Recorded from Codex 0.177.3 with the plugin installed (tests/fixtures/hook-payloads/codex):
  // row 6 of the follow table is measured for Codex (server/code/domain/clients.py).
  const symbol = parse(payload("codex", "mcp-symbol", CWD));
  assert.deepEqual(
    [symbol.session_id, symbol.tool_use_id, symbol.prompt_id, symbol.cwd, symbol.kind, symbol.tool_call],
    [
      "01a2741a-e507-72c1-8797-75d73b692a23",
      "call_1",
      "01a2741a-e51c-7670-a2b6-be13f455a676",
      CWD,
      "tool_call",
      { op: "code.symbol" },
    ],
  );
  const rename = parse(payload("codex", "mcp-rename-plan", CWD));
  assert.deepEqual(
    [rename.tool, rename.tool_use_id, rename.kind, rename.rename_plan],
    ["mcp__loom__loom_code_rename_plan", "call_2", "rename_plan", { input: { name: "f0", new_name: "f1" } }],
  );
});

test("a Codex call of the Loom rename-plan tool is a rename_plan, and its filled input runs allowed", () => {
  const input = { name: "Store.put", new_name: "Store.save" };
  for (const tool_name of ["mcp__loom__loom_code_rename_plan", "mcp__plugin_loom_loom__loom_code_rename_plan"]) {
    const call = parse({ cwd: CWD, session_id: "019a-cx01", turn_id: "turn-7", tool_name, tool_input: input });
    assert.deepEqual(call, {
      client: "codex",
      session_id: "019a-cx01",
      tool_use_id: "",
      prompt_id: "turn-7",
      enforce: true,
      cwd: CWD,
      tool: tool_name,
      kind: "rename_plan",
      rename_plan: { input },
    });
  }
  const verdict = { action: "rewrite", input: { ...input, changed_paths: ["a.py"] }, events: [], decision: "allow" };
  const { stdout } = reply(verdict);
  assert.equal(
    stdout,
    '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow",' +
      '"updatedInput":{"name":"Store.put","new_name":"Store.save","changed_paths":["a.py"]}}}',
  );
  assert.deepEqual(reply(verdict), claudeReply(verdict));
});

test("Codex reads Claude Code's output, with its own allow output", () => {
  assert.equal(CLIENT, "codex");
  assert.ok(CLIENT_IDS.includes(CLIENT));
  assert.equal(ALLOW_OUTPUT, ALLOW_BY_CLIENT[CLIENT]);
  assert.equal(SHELL_PREFIX, "Bash");
  assert.equal(sessionOf(payload("codex", "shell-argv", CWD)), "019a-cx01");
  assert.deepEqual(reply({ action: "allow", events: [] }), { stdout: ALLOW_OUTPUT, exitCode: 0 });
  const deny = { action: "deny", text: "no", events: [] };
  assert.deepEqual(reply(deny), claudeReply(deny));
  const rewrite = { action: "rewrite", input: { pattern: "x", output_mode: "content" }, events: [] };
  assert.deepEqual(reply(rewrite), claudeReply(rewrite));
});

test("a refusal of the maximum size reaches Codex whole, naming its MCP tools", () => {
  // Codex runs the same scripts, CLAUDE_PLUGIN_ROOT or not: its model sees the tool as the server lists it.
  withEnv({ CLAUDE_PLUGIN_ROOT: "/plugin" }, () => assert.equal(mcpTool("code.outline"), "loom_code_outline"));
  const declarations = Array.from({ length: 400 }, (_, i) => ({
    qualified_name: `pkg.module.Class.method_${i}`,
    signature: `def method_${i}(self, context, limit)`,
    start_line: i * 10 + 1,
    end_line: i * 10 + 9,
  }));
  const answer = readAnswer({ path: "a.py", lineCount: 4000, sha: "abc", namespace: "n", declarations, mcpTool });
  const text = refusalText({ sha: "abc", tool: "cat", path: "a.py", answer });
  assert.ok(text.length <= MAX_REFUSAL_CHARS, String(text.length));
  assert.match(text, /more declarations omitted; call loom_code_outline path="a\.py" namespace="n" for all\n/);
  const { stdout } = reply({ action: "deny", text, events: [] });
  assert.equal(JSON.parse(stdout).hookSpecificOutput.permissionDecisionReason, text);
});

test("the entry started with `codex` judges a shell call and lets a Read payload run", async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const shell = await runEntry(copy.entry, ["PreToolUse", "codex"], payload("codex", "shell-argv", CWD));
    assert.equal(shell.status, 0);
    assert.equal(
      shell.stdout,
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"judged codex shell"}}\n',
    );
    const read = await runEntry(copy.entry, ["PreToolUse", "codex"], payload("claude-code", "read", CWD));
    assert.deepEqual([read.status, read.stdout], [0, ALLOW_BY_CLIENT.codex]);
    // LOOM_CLIENT names the client when the arguments do not, or name one hookClient rejects.
    for (const args of [["PreToolUse"], ["PreToolUse", "x"]]) {
      const named = await runEntry(copy.entry, args, payload("claude-code", "read", CWD), {
        env: { LOOM_CLIENT: "codex" },
      });
      assert.deepEqual([named.status, named.stdout], [0, ALLOW_BY_CLIENT.codex], args.join(" "));
    }
  } finally {
    copy.cleanup();
  }
});

test("a Codex adapter that fails to load gives Codex's allow output and exit 0", async () => {
  const copy = pluginCopy({ "lib/adapters/codex.mjs": "throw new Error('adapter failed to load');\n" });
  try {
    const r = await runEntry(copy.entry, ["PreToolUse", "codex"], payload("codex", "shell-argv", CWD));
    assert.deepEqual([r.status, r.stdout, r.stderr], [0, ALLOW_BY_CLIENT.codex, ""]);
  } finally {
    copy.cleanup();
  }
});

test("a Codex fork start carries the parent's workstream and tells the user once that the fork continues it", async (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-codex-fork-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const env = { HOME: dir };
  const work = { name: "ledger-move", org: "acme", namespace: "coding", at_ms: 1 };
  writeDurable(durablePath("sessions", "parent-cx", { env }), {
    ...newRecord({ session_id: "parent-cx" }, 1, "codex"),
    work,
  });
  // A Codex fork writes its own session_meta row, then the one it copied.
  const transcript = path.join(dir, "child.jsonl");
  const meta = (id) => JSON.stringify({ type: "session_meta", payload: { id } });
  fs.writeFileSync(transcript, `${meta("child-cx")}\n${meta("parent-cx")}\n`);
  const start = fileURLToPath(new URL("../../codex-plugin/hooks/loom-session-start.mjs", import.meta.url));
  const out = await new Promise((resolve) => {
    const child = spawn(process.execPath, [start, "SessionStart", "codex"], {
      cwd: dir,
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: dir,
        TMPDIR: dir,
        LOOM_BASE_URL: "http://127.0.0.1:9",
        LOOM_API_KEY: TOKEN,
        LOOM_AUTO_SIGNUP: "off",
      }),
      stdio: ["pipe", "pipe", "ignore"],
    });
    let text = "";
    child.stdout.on("data", (c) => (text += c));
    child.on("close", () => resolve(text));
    child.stdin.end(
      JSON.stringify({
        hook_event_name: "SessionStart",
        session_id: "child-cx",
        source: "fork",
        transcript_path: transcript,
        cwd: dir,
      }),
    );
  });
  assert.deepEqual(sessionView("child-cx", { env }).work, work);
  assert.ok(
    out.includes(
      "Tell the user once: This fork continues workstream ledger-move; for separate work type loom: work new <name>.",
    ),
    out,
  );
});

// --- loom: save and loom: work through the Codex switch hook -----------------

const SWITCH = fileURLToPath(new URL("../../codex-plugin/hooks/loom-session-switch.mjs", import.meta.url));
const ONLY = "The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: ";
const FIRST = "Start your reply with this line, word for word, then answer the rest of the prompt: ";
const HELD = "Do not carry out the user's prompt. Reply with this line, word for word, and nothing else: ";
const SID = "cx-save";
const started = (n) =>
  `Loom: saving this session's last ${n} turns now. Loom reports what was kept at your next prompt.`;
const KEPT = "Loom kept 1 memory from your save: Use one header a line.";

/** A scratch home and temp directory whose session journal holds three turns, as loom-run and loom-conversation write them under Codex. */
function codexSession(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-codex-save-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  appendTurn(SID, "user", "make the parser read one header a line", { dir });
  appendTurn(SID, "assistant", "Done: the parser now reads one header per line and the tests pass.", { dir });
  appendTurn(SID, "user", "good, keep it that way", { dir });
  return dir;
}

/** A fake Loom answering `answers[op]` ({status, body}) or 200 {}, recording each request. */
async function fakeLoom(t, answers = {}) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const op = String(req.url).replace("/v1/", "");
      requests.push({ op, raw });
      const { status = 200, body = op === "memory.list" ? { entries: [] } : {} } = answers[op] ?? {};
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(body));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  return { url: `http://127.0.0.1:${server.address().port}`, requests };
}

/** What the Codex switch hook tells the agent at `prompt`. A save's post comes from its flusher, after the answer. */
function codexSwitch(dir, url, prompt, extra = {}) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [SWITCH, "UserPromptSubmit", "codex"], {
      cwd: dir,
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: dir,
        TMPDIR: dir,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: TOKEN,
        LOOM_AUTO_SIGNUP: "off",
        ...extra,
      }),
    });
    let out = "";
    child.stdout.on("data", (c) => (out += c));
    child.on("close", () => resolve(out ? JSON.parse(out).hookSpecificOutput.additionalContext : ""));
    child.stdin.end(JSON.stringify({ hook_event_name: "UserPromptSubmit", session_id: SID, cwd: dir, prompt }));
  });
}

const events = (dir) => withEnv({ TMPDIR: dir }, () => readNotices(SID, { tmp: dir }));
async function outcome(dir) {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline && !events(dir).some((e) => ["done", "failed", "unknown"].includes(e.e))) {
    await new Promise((r) => setTimeout(r, 50));
  }
}
const savedTurns = (loom) =>
  JSON.parse(loom.requests.find((r) => r.op === "memory.set_from_messages").raw).messages.length;

test("Codex relays a save's line with the switch-only lead and gets the action's budget", async (t) => {
  const dir = codexSession(t);
  const loom = await fakeLoom(t);
  const said = await codexSwitch(dir, loom.url, "loom: save");
  await outcome(dir);
  assert.equal(said, `${ONLY}${started(savedTurns(loom))}`);
  // A hand-off in flight holds the lease: the save waits 2 s, past the exit grace of a switch with no action.
  const busy = codexSession(t);
  takeLease("memory", SID, { trigger: "Stop", holdMs: 600_000, now: Date.now() - 5 * 60_000, tmp: busy });
  assert.equal(
    await codexSwitch(busy, loom.url, "loom: save", { LOOM_HOOK_EXIT_MS: "300" }),
    `${ONLY}Loom: nothing to save. Loom took this session's turns 5 minutes ago; they can take a minute to be findable. To keep one sentence as written, type loom: save "<sentence>".`,
  );
});

test("Codex relays a verbatim save with more lines with the HELD lead", async (t) => {
  const dir = codexSession(t);
  const loom = await fakeLoom(t, { "memory.set": { body: { status: "active" } } });
  const said = await codexSwitch(dir, loom.url, 'loom: save "Keep ledger row ids stable"\nnow fix the parser');
  const sets = loom.requests.filter((r) => r.op === "memory.set").map((r) => JSON.parse(r.raw));
  assert.equal(sets.length, 1);
  const [{ memory_key: key, value, tags }] = sets;
  assert.deepEqual(
    [value, tags[0], tags.includes("source_role:user")],
    ["Keep ledger row ids stable", "source:codex", true],
  );
  assert.equal(
    said,
    `${HELD}Loom kept: "Keep ledger row ids stable" (${key}). Not meant? Ask the agent to delete ${key}. Your other lines were not run; send them again without the save line.`,
  );
  assert.equal(
    loom.requests.some((r) => r.op === "memory.set_from_messages"),
    false,
  );
});

test("due notices of earlier saves ride on a Codex switch prompt", async (t) => {
  const dir = codexSession(t);
  const loom = await fakeLoom(t);
  const saved = (id) => {
    const at = Date.now() - 60_000;
    const file = noticesPath(SID, { tmp: dir });
    for (const ev of [
      { e: "sent", id, trigger: "save", n: 3, at, exit_at: at + 600_000 },
      { e: "done", id, n: 1, proposed: 0, titles: [{ t: "Use one header a line", scope: "" }], keys: ["k1"], at },
    ]) {
      fs.appendFileSync(file, `${JSON.stringify(ev)}\n`, { mode: 0o600 });
    }
  };
  saved("aaaaaaaaaaaa");
  const help = confirmationText("T-HELP", { state: "on the record" });
  assert.equal(await codexSwitch(dir, loom.url, "loom: help"), `${KEPT} Memory keys: k1.\n${ONLY}${help} ${KEPT}`);
  saved("bbbbbbbbbbbb");
  assert.equal(await codexSwitch(dir, loom.url, "fix the bug"), `${KEPT} Memory keys: k1.\n${FIRST}${KEPT}`);
  assert.equal(await codexSwitch(dir, loom.url, "fix the bug"), "", "told once");
});

test("Codex: a save's own prompt says the save started, without the pending line", async (t) => {
  const dir = codexSession(t);
  // Refused at once: the outcome may be written before the hook answers, and still waits.
  const loom = await fakeLoom(t, { "memory.set_from_messages": { status: 422, body: { detail: { code: "X" } } } });
  const said = await codexSwitch(dir, loom.url, "loom: save\nfix the bug");
  await outcome(dir);
  assert.equal(said, `${FIRST}${started(savedTurns(loom))}`);
  const failed =
    "Loom: the save failed (X). Loom tries those turns again at this session's next capture; type loom: save to retry now.";
  assert.equal(await codexSwitch(dir, loom.url, "next"), `${failed}\n${FIRST}${failed}`);
});

test("Codex relays a continued workstream's line with the switch-only lead and its brief after it, once", async (t) => {
  // No turns: the brief hand-off before the binding has nothing to send.
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-codex-work-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const brief = {
    found: true,
    brief_key: "work/ledger-move",
    revision: 3,
    project: "x",
    branch: "fix/ledger-tests",
    updated_at: new Date(Date.now() - 2 * 3600_000).toISOString().slice(0, 19),
    closed_at: null,
    branches: ["fix/ledger-tests"],
    repos: ["github.com/acme/loom"],
    sections: { goal: "Move the ledger to the new store." },
  };
  const loom = await fakeLoom(t, { "session.brief_get": { body: brief } });
  const said = await codexSwitch(dir, loom.url, "loom: work ledger-move");
  const [lead, notice] = said.split(/\n(?=Loom workstream brief )/);
  assert.equal(
    lead,
    `${ONLY}Loom: this session continues ledger-move (saved 2 hours ago from loom; branches: fix/ledger-tests). The agent gets its brief with your next prompt.`,
  );
  assert.ok(
    notice.startsWith(
      "Loom workstream brief work/ledger-move (revision 3, saved 2 hours ago). This is where the work stood, not a source of facts; load the whole brief with session.brief_get brief_key=work/ledger-move.\n<loom-recalled-data id=",
    ),
  );
  assert.match(notice, /\nGoal: Move the ledger to the new store\.\n<\/loom-recalled-data id="[^"]+">$/);
  assert.equal(await codexSwitch(dir, loom.url, "fix the bug"), "", "told once");
});

test("Codex relays every line of a workstream list with the lead for these lines, and a due notice on its own line", async (t) => {
  const dir = codexSession(t);
  const at = (hours) => new Date(Date.now() - hours * 3600_000).toISOString().slice(0, 19);
  const item = (name, hours, goal) => ({
    brief_key: `work/${name}`,
    branch: "",
    branches_count: 0,
    repo: "",
    actor: "human:tester",
    mine: true,
    updated_at: at(hours),
    goal,
  });
  const briefs = [item("ledger-move", 2, "Move the ledger to the new store."), item("parser", 5, "")];
  const loom = await fakeLoom(t, { "session.brief_list": { body: { briefs } } });
  const list = [
    "Loom: open workstreams, most recently saved first. Type loom: work <name> to continue one.",
    "ledger-move · 2 hours ago · Move the ledger to the new store.",
    "parser · 5 hours ago",
  ].join("\n");
  const these = ONLY.replace("this line", "these lines");
  assert.equal(await codexSwitch(dir, loom.url, "loom: work"), `${these}${list}`);
  const [asked] = loom.requests.filter((r) => r.op === "session.brief_list").map((r) => JSON.parse(r.raw));
  assert.deepEqual([asked.key_prefixes, asked.state, asked.limit], [["work/"], "open", 11]);
  // A due save outcome follows the list on its own line, not glued to its last line.
  const ts = Date.now() - 60_000;
  for (const ev of [
    { e: "sent", id: "cccccccccccc", trigger: "save", n: 3, at: ts, exit_at: ts + 600_000 },
    {
      e: "done",
      id: "cccccccccccc",
      n: 1,
      proposed: 0,
      titles: [{ t: "Use one header a line", scope: "" }],
      keys: ["k1"],
      at: ts,
    },
  ]) {
    fs.appendFileSync(noticesPath(SID, { tmp: dir }), `${JSON.stringify(ev)}\n`, { mode: 0o600 });
  }
  assert.equal(await codexSwitch(dir, loom.url, "loom: work"), `${KEPT} Memory keys: k1.\n${these}${list}\n${KEPT}`);
});
