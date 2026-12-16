import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { OFF_RECORDERS, RECORDERS, WAITED } from "../hooks/loom-record.mjs";
import { durablePath, readDurable, writeDurable } from "../lib/durable-state.mjs";
import { processIdentity, publishProject } from "../lib/mcp-project.mjs";
import { OFF_GOAL, offAllows, sendBlocked } from "../lib/off-record-gate.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { A_OFF, agentLine, confirmationText } from "../lib/session-switches.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";
import { AGENT_TOKEN, runSession } from "./mode-session.mjs";
import { switchesShown } from "./shown-notices.mjs";

const PLUGIN = fileURLToPath(new URL("..", import.meta.url));
const CODEX = path.join(PLUGIN, "..", "codex-plugin");
const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev" })}.sig`;

/**
 * What each script may send while its session is off the record:
 *   held    nothing: it returns, the launcher does not start it, or the send
 *           gate refuses what it asks (lib/off-record-gate.mjs);
 *   ledger  the run's mark alone (a withheld run.begin, a run.complete with
 *           no final response, a run.progress with only its turn and wait);
 *   local   never anything, off or on.
 * A script any wiring starts, or the launcher runs, must be listed here.
 */
const OFF_RECORD_HOOKS = {
  "loom-record": "ledger",
  "loom-run": "ledger",
  "loom-session-start": "held",
  "loom-capture": "ledger",
  "loom-conversation": "held",
  "loom-usage": "held",
  "loom-working-memory": "held",
  "loom-session-memory": "held",
  "loom-session-brief": "held",
  "loom-code-shunt": "held",
  "loom-file-context": "held",
  "loom-prompt-recall": "held",
  "loom-prompt-pack": "held",
  "loom-prompt-rows": "held",
  "loom-blast-radius": "held",
  "loom-test-gate": "held",
  "loom-validate-gate": "held",
  "loom-namespace-health": "held",
  "loom-pr-offer": "held",
  "loom-session-switch": "local",
  "loom-tool-hold": "local",
  "loom-test-limit": "local",
  "loom-test-report": "local",
  "loom-mentor-hint": "local",
};

const json = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const scriptsIn = (text) => [...String(text).matchAll(/hooks\/([\w-]+)\.mjs/g)].map((m) => m[1]);

/** Every script a wiring starts or the launcher runs, with where it was found. */
function everyScript() {
  const found = new Map();
  const add = (name, where) => found.set(name, found.get(name) || where);
  for (const [where, file] of [
    ["claude-code hooks.json", path.join(PLUGIN, "hooks", "hooks.json")],
    ["codex hooks.json", path.join(CODEX, "hooks", "hooks.json")],
  ]) {
    for (const groups of Object.values(json(file).hooks)) {
      for (const h of groups.flatMap((g) => g.hooks))
        for (const s of scriptsIn(h.command ?? h.args?.join(" "))) add(s, where);
    }
  }
  for (const event of Object.values(json(path.join(PLUGIN, "hooks", "hooks.generic.json")).events)) {
    for (const s of scriptsIn(event.command)) add(s, "hooks.generic.json");
  }
  for (const s of Object.values(RECORDERS).flat()) add(s, "RECORDERS");
  for (const s of Object.values(OFF_RECORDERS).flat()) add(s, "OFF_RECORDERS");
  for (const row of Object.values(WAITED).flat()) add(row.script, "WAITED");
  return found;
}

test("every script a wiring starts or the launcher runs is classified for an off session", () => {
  for (const [script, where] of everyScript()) {
    assert.ok(Object.hasOwn(OFF_RECORD_HOOKS, script), `classify ${script} in OFF_RECORD_HOOKS (found in ${where})`);
  }
  // The launcher's local rows are the only ones it starts while off.
  for (const row of Object.values(WAITED).flat()) {
    assert.equal(row.local === true, OFF_RECORD_HOOKS[row.script] === "local", row.script);
  }
  // What the launcher runs while off records the mark, or cleans up and sends nothing.
  for (const s of Object.values(OFF_RECORDERS).flat()) assert.notEqual(OFF_RECORD_HOOKS[s], "local", s);
  assert.deepEqual(OFF_RECORDERS.UserPromptSubmit, ["loom-run"]);
});

test("the send gate lets out a run's turn and wait and nothing else it reports", () => {
  const mark = { org: "acme", namespace: "dev", session_id: "s1", run_id: "cc-s1" };
  assert.ok(offAllows("run.progress", { ...mark, turn_open: false, waiting: "", signal_seq: 7 }));
  for (const [key, value] of [
    ["doing", "Fixed the parser."],
    ["last_action", "ran pytest"],
    ["branch", "fix/parser"],
    ["head_sha", "a".repeat(40)],
    ["repo", "github.com/acme/api"],
    ["checks", []],
  ]) {
    assert.equal(offAllows("run.progress", { ...mark, waiting: "", [key]: value }), false, key);
  }
  const begin = { ...mark, goal: OFF_GOAL, user_request: "", presence: "off", metadata: { off_record: true } };
  assert.ok(offAllows("run.begin", begin));
  assert.equal(offAllows("run.begin", { ...begin, branch: "fix/parser" }), false);
  assert.equal(offAllows("run.begin", { ...begin, base_commit: "b".repeat(40) }), false);
  assert.equal(offAllows("run.begin", { ...begin, presence: "on" }), false);
  const done = { ...mark, final_response: "", metadata: { off_record: true } };
  assert.ok(offAllows("run.complete", done));
  for (const key of ["checks", "commits", "pr_number", "summary"]) {
    assert.equal(offAllows("run.complete", { ...done, [key]: [] }), false, key);
  }
});

test("a blocked send answers code OFF_RECORD, so a hand-off reads it as never sent", () => {
  const env = { LOOM_GATE_OFF: "1" };
  assert.deepEqual(sendBlocked("http://h/v1/memory.set_from_messages", { messages: [] }, { env }), {
    status: 0,
    body: null,
    error: "off the record",
    code: "OFF_RECORD",
  });
  const mark = { org: "o", namespace: "n", session_id: "s", run_id: "r", waiting: "" };
  assert.equal(sendBlocked("http://h/v1/run.progress", mark, { env }), null);
  assert.equal(sendBlocked("http://h/v1/memory.set_from_messages", {}, { env: {} }), null);
});

/** A session record that holds the session off from its start. */
function offFromStart({ home, sid }) {
  writeDurable(durablePath("sessions", sid, { env: { HOME: home } }), {
    ...newRecord({ session_id: sid }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
}

/** Every request was the ledger mark or an agent's token renewal. */
function onlyMarks(requests, label) {
  for (const { op, raw } of requests) {
    if (op === "/oauth/token") continue;
    let body = {};
    try {
      body = JSON.parse(raw || "{}");
    } catch {
      /* not JSON: refused below */
    }
    assert.ok(offAllows(op, body), `${label}: ${op} sent while off: ${String(raw).slice(0, 300)}`);
    assert.equal(raw.includes("Fix f1"), false, `${label}: the prompt left in ${op}`);
  }
}

/** Every request was the ledger mark or an agent's token renewal, and the mark was sent. */
function onlyTheMark(requests, label) {
  onlyMarks(requests, label);
  const begin = requests.find((r) => r.op === "run.begin");
  assert.ok(begin, `${label}: the withheld begin was sent`);
  assert.equal(JSON.parse(begin.raw).goal, OFF_GOAL);
  assert.ok(
    requests.some((r) => r.op === "run.complete"),
    `${label}: the complete was sent: ${requests.map((r) => r.op)}`,
  );
}

test("every hook of both plugins sends only the ledger mark while off", async () => {
  const cc = await runSession({ seed: offFromStart, helper: false });
  onlyTheMark(cc.requests, "claude-code");
  assert.equal(cc.promptContext, "", "no recall or pointers while off");
  const codex = await runSession({ seed: offFromStart, codex: true, owned: false });
  onlyTheMark(codex.requests, "codex");
  // Codex runs the tool hold only once it is trusted, so every prompt tells the agent too.
  assert.ok(codex.promptContext.includes(A_OFF), codex.promptContext);
});

test("an off session sends only the ledger mark with LOOM_SESSION_END_WAIT on", async () => {
  const cc = await runSession({ seed: offFromStart, helper: false, env: { LOOM_SESSION_END_WAIT: "on" } });
  onlyTheMark(cc.requests, "claude-code, end in the hook");
});

test("an off-record prompt sends nothing it typed, from the prompt on", async () => {
  const cc = await runSession({ helper: false, prompt: "loom: off-record\nFix f1 in src/app.py." });
  const at = cc.requests.findIndex((r) => r.op === "run.begin");
  assert.ok(at >= 0);
  onlyTheMark(cc.requests.slice(at), "claude-code after the switch");
  const codex = await runSession({ codex: true, owned: false, prompt: "loom: off-record\nFix f1 in src/app.py." });
  const cat = codex.requests.findIndex((r) => r.op === "run.begin");
  onlyTheMark(codex.requests.slice(cat), "codex after the switch");
  assert.ok(codex.promptContext.startsWith(agentLine("T-OFF")), codex.promptContext);
});

test("an agent off the record renews its token for the mark, and sends nothing else", async () => {
  const agent = { LOOM_CLIENT_ID: "ci", LOOM_WORKLOAD_TOKEN: "workload-proof" };
  for (const [label, run] of [
    ["claude-code", { helper: false }],
    ["codex", { codex: true, owned: false }],
  ]) {
    const { requests } = await runSession({ ...run, seed: offFromStart, env: agent });
    onlyTheMark(requests, `${label} agent`);
    const renewals = requests.filter((r) => r.op === "/oauth/token");
    assert.ok(renewals.length > 0, `${label}: the workload token was exchanged`);
    for (const r of renewals) assert.equal(r.method, "POST", label);
    for (const r of requests.filter((q) => q.op.startsWith("run."))) {
      assert.equal(r.auth, `Bearer ${AGENT_TOKEN}`, `${label}: ${r.op} carries the exchanged token`);
    }
  }
});

/** A seed that holds the session off in a record its hooks can read but not write. */
function offUnwritable(at) {
  offFromStart(at);
  fs.chmodSync(path.dirname(durablePath("sessions", at.sid, { env: { HOME: at.home } })), 0o500);
}

const UNWRITABLE = { skip: process.platform === "win32" || process.getuid?.() === 0 };

test("a Codex on-record that cannot be written sends only the mark, its writer first or last", UNWRITABLE, async () => {
  for (const writer of ["first", "last"]) {
    const codex = await runSession({
      codex: true,
      owned: false,
      writer,
      seed: offUnwritable,
      prompt: "loom: on-record\nFix f1 in src/app.py.",
    });
    onlyTheMark(codex.requests, `codex, writer ${writer}`);
    assert.ok(codex.promptContext.startsWith(`${agentLine("T-ON-FAIL")}\n`), codex.promptContext);
  }
});

test("Codex hooks that read an on-record prompt before its writer stay off", async () => {
  const prompt = "loom: on-record\nFix f1 in src/app.py.";
  const lookups = (requests) =>
    requests.filter((r) => ["code.search", "context.pack"].includes(r.op) && r.raw.includes("Fix f1")).map((r) => r.op);
  const before = await runSession({ codex: true, owned: false, writer: "last", seed: offFromStart, prompt });
  assert.deepEqual(lookups(before.requests), [], "no lookup of a prompt read off");
  assert.equal(JSON.parse(before.requests.find((r) => r.op === "run.begin").raw).goal, OFF_GOAL);
  // Once its writer has run, the same prompt is looked up.
  const after = await runSession({ codex: true, owned: false, writer: "first", seed: offFromStart, prompt });
  assert.deepEqual(lookups(after.requests).sort(), ["code.search", "context.pack"]);
});

test("no-recall sends no lookup for its prompt or its tool calls, and keeps first-prompt recall", async () => {
  const prompts = [
    "loom: no-recall Fix f1 in src/app.py so it returns its index plus one.",
    "Fix f2 in src/app.py so it returns its index plus two.",
  ];
  const LOOKUPS = ["code.search", "context.pack", "memory.for_file"];
  for (const [label, run] of [
    ["claude-code", { helper: false }],
    ["codex", { codex: true, owned: false }],
  ]) {
    // The payloads carry no prompt id: the no-recall is bound to its prompt's text.
    const { rounds } = await runSession({ ...run, prompts, env: { LOOM_PROMPT_RECALL: "first" } });
    assert.deepEqual(
      rounds[0].filter((r) => LOOKUPS.includes(r.op)).map((r) => r.op),
      [],
      `${label}: the no-recall prompt and its tool calls`,
    );
    const next = rounds[1].filter((r) => LOOKUPS.includes(r.op));
    assert.ok(
      next.some((r) => r.op === "context.pack" && r.raw.includes("Fix f2")),
      `${label}: the next prompt is the first recalled`,
    );
    assert.ok(
      next.some((r) => r.op === "memory.for_file"),
      `${label}: its tool calls get file context`,
    );
  }
});

test("nothing from an off span is sent after on-record: conversation, session memory, working memory, usage", async () => {
  const prompts = [
    "loom: off-record\nOFF-SECRET: fix f1 in src/app.py.",
    "loom: on-record\nFix f2 in src/app.py so it returns its index plus two.",
  ];
  // The off prompt, its reply and the ids of its model turns.
  const OFF_SPAN = ["OFF-SECRET", "f1 now returns", '"msg_0"', '"msg_3"', '"msg_done_0"'];
  // Codex starts a prompt's hooks at once, and the journal writer that reads the
  // on-record prompt before its switch is written stays off (the test above):
  // the writer runs first here, so the prompt is journaled.
  for (const [label, run] of [
    ["claude-code transcript", { helper: false }],
    ["claude-code journal", { helper: false, transcript: false }],
    ["codex transcript", { codex: true, owned: false, writer: "first" }],
    ["codex journal", { codex: true, owned: false, transcript: false, writer: "first" }],
  ]) {
    const { requests, rounds } = await runSession({ ...run, prompts });
    onlyMarks(rounds[0], `${label}: the off prompt`);
    for (const r of requests) {
      for (const text of OFF_SPAN) assert.equal(r.raw.includes(text), false, `${label}: ${r.op} carried ${text}`);
    }
    assert.ok(
      requests.some((r) => r.op === "conversation.append" && r.raw.includes("Fix f2")),
      `${label}: the turns after on-record are sent`,
    );
    // A session that went off keeps no working-memory note.
    assert.equal(
      requests.some((r) => r.op === "working_memory.set"),
      false,
      label,
    );
    if (label === "claude-code transcript") {
      assert.ok(
        requests.some((r) => r.op === "cost.record_turns"),
        `${label}: usage after on-record`,
      );
    }
    if (label.endsWith("journal")) {
      assert.ok(
        requests.some((r) => r.op === "memory.set_from_messages"),
        `${label}: session memory after on-record`,
      );
    }
  }
});

test("a Codex prompt's lookups never carry its switch line", async () => {
  for (const line of ["loom: on-record", "loom: help", "loom: offrecrd"]) {
    const codex = await runSession({ codex: true, owned: false, prompt: `${line}\nFix f1 in src/app.py.` });
    // The prompt's code pointers and recall; the start's own context.pack asks no prompt.
    const lookups = codex.requests.filter(
      (r) => ["code.search", "context.pack"].includes(r.op) && r.raw.includes("Fix f1"),
    );
    assert.deepEqual(lookups.map((r) => r.op).sort(), ["code.search", "context.pack"], line);
    for (const r of lookups) assert.equal(r.raw.includes(line), false, `${line}: ${r.op} carried the switch line`);
  }
});

/** A fresh directory, the home and temp directory of the hooks a test starts. */
function scratch(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-off-hook-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** Start one hook, `argv` its script and arguments, in `dir` with `payload` on stdin; resolves to its stdout. */
function hook(argv, dir, payload, url = "http://127.0.0.1:9") {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, argv, {
      cwd: dir,
      env: hostEnv({ PATH: process.env.PATH, HOME: dir, TMPDIR: dir, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN }),
    });
    let out = "";
    child.stdout.on("data", (c) => (out += c));
    child.on("close", () => resolve(out));
    child.stdin.end(JSON.stringify({ cwd: dir, ...payload }));
  });
}

/** What the switch hook started as `argv` tells the agent at `prompt`. */
async function switchAnswer(argv, dir, prompt) {
  const out = await hook(argv, dir, { hook_event_name: "UserPromptSubmit", session_id: "cx1", prompt });
  return out ? JSON.parse(out).hookSpecificOutput.additionalContext : "";
}

const CODEX_SWITCH = [path.join(CODEX, "hooks", "loom-session-switch.mjs"), "UserPromptSubmit", "codex"];
const ONLY = "The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: ";
const FIRST = "Start your reply with this line, word for word, then answer the rest of the prompt: ";
const HELD = "Do not carry out the user's prompt. Reply with this line, word for word, and nothing else: ";

test("codex switch output pins both leads", async (t) => {
  const codexSwitch = (prompt) => switchAnswer(CODEX_SWITCH, scratch(t), prompt);
  const tOff = confirmationText("T-OFF", { client: "codex" });
  assert.equal(await codexSwitch("loom: off-record"), `${agentLine("T-OFF")}\n${ONLY}${tOff}`);
  assert.equal(await codexSwitch("loom: off-record\nfix the bug"), `${agentLine("T-OFF")}\n${FIRST}${tOff}`);
  assert.equal(
    await codexSwitch("loom: no-recall fix the bug"),
    `${agentLine("T-NR")}\n${FIRST}${confirmationText("T-NR")}`,
  );
  assert.equal(await codexSwitch("loom: help"), `${ONLY}${confirmationText("T-HELP", { state: "on the record" })}`);
  assert.equal(await codexSwitch("fix the bug"), "");
});

test("codex tells the agent not to carry out a prompt whose off-record could not be recorded", {
  skip: process.platform === "win32" || process.getuid?.() === 0,
}, async (t) => {
  const dir = scratch(t);
  const sessions = path.join(dir, ".loom", "state", "sessions");
  fs.mkdirSync(sessions, { recursive: true });
  // Neither the record nor the temp directory's hold can be written.
  for (const d of [sessions, dir]) fs.chmodSync(d, 0o500);
  try {
    const answer = await switchAnswer(CODEX_SWITCH, dir, "loom: off-record\nfix the bug");
    assert.equal(answer, `${HELD}${confirmationText("T-DOUBLE")}`);
  } finally {
    for (const d of [dir, sessions]) fs.chmodSync(d, 0o700);
  }
});

test("the generic wiring's switch holds no tools, so every off prompt tells the agent", async (t) => {
  const { command } = json(path.join(PLUGIN, "hooks", "hooks.generic.json")).events.on_user_prompt_switch;
  const argv = command
    .split(" ")
    .slice(2)
    .map((a) => a.replace("${LOOM_PLUGIN_DIR}", PLUGIN));
  const dir = scratch(t);
  const tOff = confirmationText("T-OFF", { client: "generic" });
  assert.equal(await switchAnswer(argv, dir, "loom: off-record"), `${agentLine("T-OFF")}\n${ONLY}${tOff}`);
  assert.equal(await switchAnswer(argv, dir, "fix the bug"), A_OFF);
});

test("a prompt that is only a switch begins no run, and the next prompt is the goal", async (t) => {
  const dir = scratch(t);
  const loom = await recorder(t);
  const run = (prompt) =>
    hook(
      [path.join(CODEX, "hooks", "loom-run.mjs"), "UserPromptSubmit", "codex"],
      dir,
      { hook_event_name: "UserPromptSubmit", session_id: "cx1", prompt },
      loom.url,
    );
  for (const prompt of ["loom: help", "loom: no-recall", "loom: on-record"]) await run(prompt);
  assert.deepEqual(loom.requests, []);
  await run("fix the bug");
  const begins = loom.requests.filter((r) => r.url === "/v1/run.begin");
  assert.equal(begins.length, 1);
  assert.equal(JSON.parse(begins[0].raw).goal, "fix the bug");
});

/** A fake server that records every request. */
async function recorder(t) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      requests.push({ url: req.url, raw });
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  return { url: `http://127.0.0.1:${server.address().port}`, requests };
}

function startHook(dir, url, payload, client = []) {
  const argv = [path.join(PLUGIN, "hooks", "loom-session-start.mjs"), "SessionStart", ...client];
  return hook(argv, dir, { hook_event_name: "SessionStart", ...payload }, url);
}

test("clear carries off and sends nothing; a session that was on starts as usual", async (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-clear-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  switchesShown(dir);
  const loom = await recorder(t);
  const env = { HOME: dir };
  writeDurable(durablePath("sessions", "before", { env }), {
    ...newRecord({ session_id: "before" }, 1, "codex"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  // The client process's context file names the session it ran before the
  // /clear, under the home the hook gets: on Windows its name holds that home.
  const client = processIdentity(process.pid);
  const published = withEnv({ HOME: dir, USERPROFILE: dir }, () =>
    publishProject({ cwd: dir, session_id: "before" }, { client, tmp: dir }),
  );
  assert.ok(published);
  const out = await startHook(dir, loom.url, { session_id: "after", source: "clear" }, ["codex"]);
  assert.match(out, /still off the record after \/clear/);
  assert.match(out, /Loom: off the record\. Do not call Loom tools/);
  assert.deepEqual(loom.requests, [], "an off start sends nothing");
  const rec = readDurable(durablePath("sessions", "after", { env }));
  assert.equal(rec.value.off, true);
  assert.equal(rec.value.carried, "clear");
  // The context file now names the new session; it was on, so the next /clear starts on.
  writeDurable(durablePath("sessions", "after", { env }), { ...rec.value, off: false, spans: [[1, 2]] });
  const next = await startHook(dir, loom.url, { session_id: "third", source: "clear" }, ["codex"]);
  assert.doesNotMatch(next, /off the record/);
  assert.ok(loom.requests.length > 0, "an on start asks the server");
});

test("other session unaffected", async (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-other-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  switchesShown(dir);
  const loom = await recorder(t);
  writeDurable(durablePath("sessions", "off-one", { env: { HOME: dir } }), {
    ...newRecord({ session_id: "off-one" }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  const out = await startHook(dir, loom.url, { session_id: "on-one", source: "startup" });
  assert.doesNotMatch(out, /off the record/);
  assert.ok(loom.requests.length > 0);
});
