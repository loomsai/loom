#!/usr/bin/env node
// Offline measurement of the plugin's hook wall time: no client, no model, no
// Loom server. Drives the hooks a plugin directory wires in hooks/hooks.json
// the way Claude Code does (one `node <script> <Event>` per wired hook whose
// `if` takes the call, the event's hooks in parallel, the payload on stdin,
// the event over when the last process exits; the MCP entry's headers helper
// beside the SessionStart hook) through a scripted session, against a stub
// server that answers every op after a fixed delay and reports the checkout
// as indexed at its HEAD, with the headers a Loom op answer carries. The
// checkout is a real git repository, so the code hook's unchanged check runs.
// A preload (proclog.cjs) logs every node process at its start and exit,
// detached ones included, which gives the process counts.
//
//   node tests/bench/hook-wall-time.mjs --plugin <plugin dir> [--latency 300]
//        [--tools 55] [--stops 3] [--runs 5] [--settle <ms>] [--json out.json]
//        [--mode both|memory|code] [--scenario session|code-bash|first-edit]
//
// Scenario `session`: half the session's shell commands only read (a grep of
// one file), the rest run tests. Scenario `code-bash` measures the code hook
// under Claude Code's shell, its commands in these shares: half start no
// handler (`ls`, `git status`), 15 % start one with nothing to judge (`ps aux
// | grep node`), 20 % are judged and run locally (a slice, a short file, a
// changed file) and 15 % are answered (an 1,800-line file, a symbol grep).
// Every fourth shell command also fires two classes of their own: input
// Claude Code cannot split (a heredoc with a redirect, a `case` block, a
// process substitution), which starts every Bash handler, and a Codex shell
// command with nothing to judge. The report gives each class's firings,
// processes, p50 and p95, and the p95 target it is held to. Scenario
// `first-edit` edits `--tools` distinct files once each, after the run's begin
// was answered, against a server whose health answer advertises run intents
// (`run_intent_hook`) and whose run.intent names no overlap: each edit's
// PreToolUse waits for run.intent. The report adds the p99.
//
// To compare two revisions, run it on each one's plugin directory (for
// `main`: `git archive origin/main integrations/claude-code-plugin | tar -x
// -C <dir>`).
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { repoIdentity } from "../../lib/loom-client.mjs";
import { sessionStatePath } from "../../lib/tmp-state.mjs";
import { hostStarts } from "../hook-if.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));

function args(argv) {
  const o = {
    plugin: "",
    latency: 300,
    tools: 55,
    stops: 3,
    runs: 5,
    json: "",
    settle: "",
    mode: "",
    scenario: "session",
  };
  for (let i = 0; i < argv.length; i++) {
    const k = argv[i].replace(/^--/, "");
    if (!(k in o)) throw new Error(`unknown argument ${argv[i]}`);
    o[k] = typeof o[k] === "number" ? Number(argv[++i]) : argv[++i];
  }
  if (!o.plugin) throw new Error("--plugin <dir> is required");
  if (!["session", "code-bash", "first-edit"].includes(o.scenario)) throw new Error(`unknown scenario ${o.scenario}`);
  o.plugin = path.resolve(o.plugin);
  return o;
}

const TOKEN = [
  Buffer.from(JSON.stringify({ alg: "none" })).toString("base64url"),
  Buffer.from(JSON.stringify({ org: "acme", namespaces: ["bench"], sub: "bench" })).toString("base64url"),
  "sig",
].join(".");

// What a default Loom op answer carries beside its date and content-length
// (server/main.py and server/transport/http.py): 13 headers in all. A client
// may treat an answer with many headers differently from one with few.
const ANSWER_HEADERS = {
  server: "uvicorn",
  "content-type": "application/json",
  "x-request-id": "0190f1c2-7b1a-7c3e-9f00-3a5d2e1b4c6d",
  "x-schema-version": "1",
  "x-loom-traffic-class": "interactive",
  "server-timing": 'app;dur=300, ch;dur=233.0;desc="3 statements, 1.2 MB"',
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "content-security-policy": "frame-ancestors 'none'",
  "referrer-policy": "same-origin",
  "strict-transport-security": "max-age=31536000",
};

// The lines of a long file the index answers for, and the definition of the
// symbol a grep names (`UniqueSymbolName<k>` in `src/big<k>.py`).
const BIG_LINES = 1800;
/** code.outline's answer for `rel` at the indexed commit `asOf`: a long file
 *  opens with the class a symbol grep names, so the definition code.symbol
 *  gives is confirmed by its file's outline. */
function outline(rel, asOf) {
  const k = /^src\/big(\d+)\.py$/.exec(String(rel))?.[1];
  const entries = [
    { kind: "class", qualified_name: "Handler", signature: "class Handler:", start_line: 3, end_line: 900 },
    { kind: "function", qualified_name: "main", signature: "def main():", start_line: 901, end_line: BIG_LINES },
  ];
  if (k !== undefined) {
    const name = `UniqueSymbolName${k}`;
    entries.unshift({ kind: "class", qualified_name: name, signature: `class ${name}:`, start_line: 1, end_line: 2 });
  }
  return { entries, total: entries.length, returned: entries.length, elided: 0, as_of: { commit: asOf } };
}

/** The stub server. `asOf` is the commit it reports as indexed: the checkout's HEAD.
 *  `intents`: its health answer advertises run intents and run.intent answers. */
async function stub(latencyMs, { intents = false } = {}) {
  const ops = [];
  const state = { asOf: "" };
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (d) => (raw += d));
    req.on("end", () => {
      const op = (req.url || "").replace(/^\/v1\//, "");
      let body = {};
      try {
        body = JSON.parse(raw || "{}");
      } catch {
        /* recorded as an empty body */
      }
      ops.push({ op, at: Date.now(), session: body.session_id || body.thread_id || "" });
      let answer = { rendered: "", results: [], repos: [] };
      if (op === "code.repos") {
        answer = {
          repos: [
            { repo: "example/bench", org: "acme", namespace: "code-bench", branch: "main", default_branch: "main" },
          ],
        };
      } else if (op === "code.index_status") answer = { path_prefixes: [], git_head: state.asOf };
      else if (op === "code.outline") answer = outline(body.path, state.asOf);
      else if (op === "code.symbol") {
        const k = /^UniqueSymbolName(\d+)$/.exec(String(body.name))?.[1];
        const def = { path: `src/big${k}.py`, start_line: 1, end_line: 2, symbol: body.name };
        answer = { definitions: k === undefined ? [] : [def] };
      } else if (op === "code.changed_paths") answer = { known: true, reason: "", paths: [] };
      else if (op === "run.begin") answer = { run_id: body.run_id };
      else if (op === "code.test_gate") answer = { tests: [], untested: [] };
      else if (op === "health" && intents) answer = { status: "ok", run_intent_hook: true };
      else if (op === "run.intent") {
        const recorded = (body.paths || []).length;
        answer = { recorded, run_id: body.run_id, overlaps: [], changed_on_trunk: [], cause: "", truncated: false };
      }
      setTimeout(() => {
        // The server sends no Connection or Keep-Alive header; without them node adds both.
        res.removeHeader("connection");
        const text = JSON.stringify(answer);
        res.writeHead(200, { ...ANSWER_HEADERS, "content-length": Buffer.byteLength(text) });
        res.end(text);
      }, latencyMs);
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    ops,
    state,
    close: () => new Promise((r) => server.close(r)),
  };
}

/** The session's checkout, one commit, and `big` long files beside the short
 *  ones, and `edited` files `src/e<i>.py` for one edit each; `src/changed.py`,
 *  long too, is edited after the commit. */
function sandbox(big, edited = 0) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-hook-bench-")));
  const home = path.join(dir, "home");
  const tmp = path.join(dir, "tmp");
  const cwd = path.join(dir, "work");
  for (const d of [path.join(home, ".loom"), tmp, cwd]) fs.mkdirSync(d, { recursive: true });
  fs.writeFileSync(path.join(home, ".loom", "token"), TOKEN, { mode: 0o600 });
  // The rules offer off, as for every session but at most one a day: the
  // offer's background plan would call github.com and add a process and an op.
  const origin = "https://github.com/example/bench.git";
  const offers = { instructions_offer: { [repoIdentity(origin).id]: { off: true } } };
  fs.writeFileSync(path.join(home, ".loom", "config.json"), JSON.stringify(offers), { mode: 0o600 });
  const git = (...a) => execFileSync("git", a, { cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", origin);
  fs.mkdirSync(path.join(cwd, "src"));
  for (let i = 0; i < 8; i++) fs.writeFileSync(path.join(cwd, "src", `m${i}.py`), `def f${i}():\n    return ${i}\n`);
  for (let i = 0; i < edited; i++)
    fs.writeFileSync(path.join(cwd, "src", `e${i}.py`), `def g${i}():\n    return ${i}\n`);
  const long = (head) =>
    `${head}\n    pass\n${Array.from({ length: BIG_LINES - 2 }, (_, i) => `x${i} = ${i}`).join("\n")}\n`;
  for (let k = 0; k < big; k++)
    fs.writeFileSync(path.join(cwd, "src", `big${k}.py`), long(`class UniqueSymbolName${k}:`));
  fs.writeFileSync(path.join(cwd, "src", "changed.py"), long("class Changed:"));
  git("add", "-A");
  git("-c", "user.name=bench", "-c", "user.email=bench@example.com", "commit", "-q", "-m", "base");
  fs.appendFileSync(path.join(cwd, "src", "changed.py"), "y = 1\n");
  const head = execFileSync("git", ["rev-parse", "HEAD"], { cwd }).toString().trim();
  return {
    dir,
    home,
    tmp,
    cwd,
    head,
    transcript: path.join(dir, "session.jsonl"),
    proclog: path.join(dir, "proc.jsonl"),
  };
}

/** The hooks hooks.json wires for `event` whose matcher takes `tool`, and
 *  whose `if`, where one has it, takes the call's `input`. `unsplit`: input
 *  Claude Code cannot split into subcommands, which starts every handler
 *  without applying its `if`. */
function wired(manifest, event, tool, input, { unsplit = false } = {}) {
  const out = [];
  for (const g of manifest.hooks[event] || []) {
    const m = g.matcher;
    if (m && m !== "*" && !(tool && new RegExp(`^(?:${m})$`).test(tool))) continue;
    for (const h of g.hooks) if (unsplit || hostStarts(h, tool, input)) out.push(h);
  }
  return out;
}

// The code-bash scenario's shell commands: one cycle of twenty, each class in
// its share and spread through it. `k` numbers the answered calls, so each
// asks about a file or a symbol no earlier call of the session was answered for.
const NOT_LISTED = ["ls", "git status", "npm test", "git diff --stat", "make lint"];
const NOTHING_TO_JUDGE = ["ps aux | grep node", "git log --oneline | head -5", "cat src/m0.py | head -5"];
const RUNS_LOCALLY = ["sed -n '10,40p' src/m1.py", "cat src/m2.py", "cat src/changed.py", "grep -n TODO src/m3.py"];
const answered = (k) => (k % 2 ? `grep -n UniqueSymbolName${k} src/big${k}.py` : `cat src/big${k}.py`);
const CYCLE = "NUNLNANLNUNANLNUNLNA";
const CLASS_OF = {
  N: "Bash (no listed program)",
  U: "Bash (listed, nothing to judge)",
  L: "Bash (judged, runs locally)",
  A: "Bash (judged, answered)",
};
const UNSPLITTABLE = [
  "cat <<'EOF' > notes.txt\nhello\nEOF",
  'case "$1" in\n  a) cat src/m0.py ;;\n  *) ls ;;\nesac',
  "head -1 <(git log)",
];
const CODEX_ENTRY = { args: ["${CLAUDE_PLUGIN_ROOT}/hooks/loom-code-shunt.mjs", "PreToolUse", "codex"] };

/** The code-bash scenario's `n`th shell command: [class, command]. */
function codeBashCommand(n, counts) {
  const c = CYCLE[n % CYCLE.length];
  const i = counts[c]++;
  const command =
    c === "N"
      ? NOT_LISTED[i % NOT_LISTED.length]
      : c === "U"
        ? NOTHING_TO_JUDGE[i % NOTHING_TO_JUDGE.length]
        : c === "L"
          ? RUNS_LOCALLY[i % RUNS_LOCALLY.length]
          : answered(i);
  return [CLASS_OF[c], command];
}

// The p95 each class is held to; `latency`: plus the stub's
// latency, the answer op's own time. A class with `processes` starts that many.
const TARGETS = {
  "PreToolUse Bash (no listed program)": { processes: 0 },
  "PreToolUse Bash (listed, nothing to judge)": { p95: 60 },
  "PreToolUse Bash (judged, runs locally)": { p95: 150 },
  "PreToolUse Bash (judged, answered)": { p95: 150, latency: true },
  "PreToolUse Bash (unsplittable)": { p95: 150 },
  "PreToolUse Codex shell (nothing to judge)": { p95: 60 },
};

function runOne(h, plugin, env, stdin) {
  return new Promise((resolve) => {
    const started = performance.now();
    const argv = h.args.map((a) => a.replace("${CLAUDE_PLUGIN_ROOT}", plugin));
    const child = spawn(process.execPath, argv, { env, cwd: env.BENCH_CWD, stdio: ["pipe", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) =>
      resolve({ script: path.basename(argv[0]), ms: performance.now() - started, code, stdout, stderr }),
    );
    child.stdin.on("error", () => {});
    child.stdin.end(stdin);
  });
}

async function session(o, manifest, server) {
  const code = o.scenario === "code-bash";
  const firstEdit = o.scenario === "first-edit";
  const box = sandbox(code ? o.tools : 0, firstEdit ? o.tools : 0);
  server.state.asOf = box.head;
  const sid = `bench-${process.pid}-${Date.now()}`;
  const endpoint = new URL("/mcp?toolset=coding&schema_profile=plugin", server.url);
  if (o.mode) endpoint.searchParams.set("mode", o.mode);
  const env = {
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    BENCH_CWD: box.cwd,
    CLAUDE_PLUGIN_ROOT: o.plugin,
    CLAUDE_PLUGIN_OPTION_SERVER_URL: endpoint.href,
    LOOM_AUTO_SIGNUP: "off",
    NODE_OPTIONS: `--require ${path.join(here, "proclog.cjs")}`,
    LOOM_BENCH_PROCLOG: box.proclog,
    ...(o.settle === "" ? {} : { LOOM_CONV_SETTLE_MS: o.settle }),
  };
  const events = []; // {event, tool, ms, hooks: [{script, ms}]}
  let n = 0;
  const line = (obj) =>
    fs.appendFileSync(
      box.transcript,
      JSON.stringify({ uuid: `u${n++}`, timestamp: new Date().toISOString(), sessionId: sid, ...obj }) + "\n",
    );
  // `kind` names the call in the report where one tool's calls differ (a shell
  // command that only reads, one that runs tests). A firing no hook is wired
  // for is reported with no process and no time. Returns whether a hook denied
  // the call, which then never runs.
  let calls = 0;
  const fire = async (
    event,
    extra = {},
    tool = "",
    kind = tool,
    hooks = wired(manifest, event, tool, extra.tool_input),
  ) => {
    if (!hooks.length) {
      if (tool) events.push({ event, tool: kind, ms: 0, denied: false, hooks: [], out: [] });
      return false;
    }
    const stdin = JSON.stringify({
      hook_event_name: event,
      session_id: sid,
      transcript_path: box.transcript,
      cwd: box.cwd,
      ...(tool ? { tool_use_id: `toolu_bench_${calls++}` } : {}),
      ...extra,
    });
    const started = performance.now();
    const done = await Promise.all(hooks.map((h) => runOne(h, o.plugin, env, stdin)));
    const ms = performance.now() - started;
    for (const d of done) {
      if (d.code !== 0 || d.stderr.trim()) throw new Error(`${d.script} ${event}: exit ${d.code} ${d.stderr}`);
    }
    const denied = done.some((d) => d.stdout.includes('"permissionDecision":"deny"'));
    events.push({
      event,
      tool: kind,
      ms,
      denied,
      hooks: done.map((d) => ({ script: d.script, ms: d.ms })),
      out: done.filter((d) => d.stdout.trim()).map((d) => d.script),
    });
    return denied;
  };

  // 43 Bash, 8 Edit and 4 Read per 55 calls, spread evenly. In the session
  // scenario every other shell command only reads (a grep of one file) and the
  // rest run tests; code-bash takes them from its cycle.
  const kinds = [];
  for (let i = 0; i < o.tools; i++) kinds.push(firstEdit || i % 7 === 3 ? "Edit" : i % 14 === 6 ? "Read" : "Bash");
  let shells = 0;
  const counts = { N: 0, U: 0, L: 0, A: 0 };
  const stopAfter = new Set();
  for (let s = 1; s <= o.stops; s++) stopAfter.add(Math.ceil((o.tools * s) / o.stops) - 1);

  // The client connects the plugin's MCP entry while the SessionStart hook
  // runs: the entry's headers helper starts beside the hook.
  const helper = new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(o.plugin, "bin", "loom-mcp-headers.mjs")], {
      env: { ...env, CLAUDE_CODE_MCP_SERVER_URL: endpoint.href },
      cwd: o.plugin,
      stdio: "ignore",
    });
    child.on("close", resolve);
  });
  await fire("SessionStart", { source: "startup" });
  await helper;
  let prompt = true;
  for (let i = 0; i < kinds.length; i++) {
    if (prompt) {
      const text = `Fix the blueprint registration so nested names resolve, part ${i}. Keep the public behaviour.`;
      await fire("UserPromptSubmit", { prompt: text });
      line({ type: "user", message: { role: "user", content: text } });
      prompt = false;
      // The first edit's run.intent waits for the run's begin, which a detached
      // process sends: every edit measured is one that asks.
      if (firstEdit) await begun(box.tmp, sid);
    }
    const tool = kinds[i];
    const file = path.join(box.cwd, "src", firstEdit ? `e${i}.py` : `m${i % 8}.py`);
    const shell = tool === "Bash" ? shells++ : -1;
    const reads = shell % 2 === 0;
    const [codeKind, codeCommand] = code && tool === "Bash" ? codeBashCommand(shell, counts) : [];
    const kind = tool !== "Bash" ? tool : code ? codeKind : reads ? "Bash (reads)" : "Bash (runs tests)";
    const input =
      tool === "Bash"
        ? code
          ? { command: codeCommand, description: "a shell command" }
          : reads
            ? { command: `grep -n "return" src/m${i % 8}.py`, description: "find a line" }
            : { command: `python3 -m pytest tests/test_m${i % 8}.py -q`, description: "run tests" }
        : tool === "Read"
          ? { file_path: file, offset: 1, limit: 40 }
          : { file_path: file, old_string: "return", new_string: "return 1 +" };
    line({
      type: "assistant",
      message: {
        id: `msg_${i}`,
        model: "claude-bench",
        role: "assistant",
        content: [{ type: "tool_use", id: `toolu_${i}`, name: tool, input }],
        usage: { input_tokens: 900, output_tokens: 120, cache_read_input_tokens: 17000 },
      },
    });
    const denied = await fire("PreToolUse", { tool_name: tool, tool_input: input }, tool, kind);
    if (code && tool === "Bash" && shell % 4 === 3) {
      // Input Claude Code cannot split starts every Bash handler; a Codex
      // shell command with nothing to judge, against a fresh entry.
      const unsplit = { command: UNSPLITTABLE[(shell >> 2) % UNSPLITTABLE.length], description: "write a file" };
      const every = wired(manifest, "PreToolUse", "Bash", unsplit, { unsplit: true });
      await fire("PreToolUse", { tool_name: "Bash", tool_input: unsplit }, "Bash", "Bash (unsplittable)", every);
      const codex = { command: ["bash", "-lc", NOT_LISTED[shell % NOT_LISTED.length]], workdir: box.cwd };
      await fire("PreToolUse", { tool_name: "shell", tool_input: codex }, "shell", "Codex shell (nothing to judge)", [
        CODEX_ENTRY,
      ]);
    }
    if (tool === "Edit") fs.appendFileSync(file, `# edit ${i}\nx${i} = ${i}\n`);
    const response =
      tool === "Bash"
        ? {
            stdout: code ? "ok\n" : reads ? "2:    return 1\n" : "60 passed in 0.41s\n".repeat(3),
            stderr: "",
            interrupted: false,
          }
        : tool === "Read"
          ? { type: "text", file: { filePath: file, content: fs.readFileSync(file, "utf8") } }
          : { filePath: file, structuredPatch: [] };
    const result = denied ? "Answered from the Loom code index" : "ok";
    line({
      type: "user",
      message: { role: "user", content: [{ type: "tool_result", tool_use_id: `toolu_${i}`, content: result }] },
    });
    // A denied call never ran: no PostToolUse.
    if (!denied) await fire("PostToolUse", { tool_name: tool, tool_input: input, tool_response: response }, tool, kind);
    if (stopAfter.has(i)) {
      const reply = `Done with part ${i}: the registration now resolves nested names and the tests pass.`;
      line({
        type: "assistant",
        message: {
          id: `msg_s${i}`,
          model: "claude-bench",
          role: "assistant",
          content: [{ type: "text", text: reply }],
          usage: { input_tokens: 950, output_tokens: 60, cache_read_input_tokens: 17500 },
        },
      });
      await fire("Stop", { stop_hook_active: false, last_assistant_message: reply });
      prompt = true;
    }
  }
  await fire("SessionEnd", { reason: "exit" });
  const hostDone = Date.now();

  // Detached processes: wait until every started process has exited.
  const procs = () => {
    const rows = fs.existsSync(box.proclog)
      ? fs
          .readFileSync(box.proclog, "utf8")
          .split("\n")
          .filter(Boolean)
          .map((l) => JSON.parse(l))
      : [];
    const starts = rows.filter((r) => r.k === "start");
    const exits = new Map(rows.filter((r) => r.k === "exit").map((r) => [r.pid, r]));
    return { starts, exits };
  };
  // A process that has just been started has not logged yet: the session is
  // quiet when every started process has exited, no job file is left, and
  // nothing new has appeared for half a second.
  const deadline = Date.now() + 60000;
  let quietSince = 0;
  let seen = -1;
  for (;;) {
    const p = procs();
    const jobs = fs.readdirSync(box.tmp).filter((f) => /^loom-(flush|record)-/.test(f)).length;
    const quiet = p.starts.every((s) => p.exits.has(s.pid)) && jobs === 0 && p.starts.length === seen;
    seen = p.starts.length;
    if (!quiet) quietSince = 0;
    else if (!quietSince) quietSince = Date.now();
    if ((quietSince && Date.now() - quietSince >= 500) || Date.now() > deadline) break;
    await new Promise((r) => setTimeout(r, 50));
  }
  const p = procs();
  const stranded = fs.readdirSync(box.tmp).filter((f) => /^loom-(flush|record)-/.test(f));
  const lastOpAt = server.ops.length ? Math.max(...server.ops.map((x) => x.at)) : hostDone;
  fs.rmSync(box.dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  return {
    events,
    procs: p.starts.map((s) => ({ ...s, life: p.exits.get(s.pid)?.life ?? null })),
    unfinished: p.starts.filter((s) => !p.exits.has(s.pid)).length,
    stranded,
    drainMs: lastOpAt - hostDone,
  };
}

/** Wait, at most ten seconds, until the session's run state says its begin was answered. */
async function begun(tmp, sid) {
  const file = sessionStatePath("run", sid, { tmp });
  const deadline = Date.now() + 10000;
  while (Date.now() < deadline) {
    try {
      if (JSON.parse(fs.readFileSync(file, "utf8")).begun === true) return;
    } catch {
      /* not written yet */
    }
    await new Promise((r) => setTimeout(r, 20));
  }
  throw new Error("the run's begin was never answered");
}

const median = (xs) => {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b);
  return s.length % 2 ? s[(s.length - 1) / 2] : (s[s.length / 2 - 1] + s[s.length / 2]) / 2;
};
// Nearest rank: the smallest value at least 95 % of the values are at or under.
const rank = (q) => (xs) => (xs.length ? [...xs].sort((a, b) => a - b)[Math.ceil(q * xs.length) - 1] : 0);
const p95 = rank(0.95);
const p99 = rank(0.99);
const sum = (xs) => xs.reduce((a, b) => a + b, 0);

async function main() {
  const o = args(process.argv.slice(2));
  const manifest = JSON.parse(fs.readFileSync(path.join(o.plugin, "hooks", "hooks.json"), "utf8"));
  const runs = [];
  for (let r = 0; r < o.runs; r++) {
    const server = await stub(o.latency, { intents: o.scenario === "first-edit" });
    let s;
    try {
      s = await session(o, manifest, server);
    } finally {
      await server.close();
    }
    const ops = {};
    for (const x of server.ops) ops[x.op] = (ops[x.op] || 0) + 1;
    runs.push({ ...s, ops: Object.fromEntries(Object.entries(ops).sort()) });
  }

  // Per event kind: wall time of one firing (median and p95 over all firings
  // of all runs), the most processes one firing started, the firings a hook
  // denied, and the session total (median over runs).
  const kindOf = (e) => (e.tool ? `${e.event} ${e.tool}` : e.event);
  const kinds = [...new Set(runs.flatMap((r) => r.events.map(kindOf)))];
  const perEvent = kinds.map((k) => {
    const all = runs.flatMap((r) => r.events.filter((e) => kindOf(e) === k));
    const ms = all.map((e) => e.ms);
    return {
      kind: k,
      firings: all.length / runs.length,
      denied: all.filter((e) => e.denied).length / runs.length,
      processes: Math.max(...all.map((e) => e.hooks.length)),
      medianMs: median(ms),
      p95Ms: p95(ms),
      p99Ms: p99(ms),
      sessionMs: median(runs.map((r) => sum(r.events.filter((e) => kindOf(e) === k).map((e) => e.ms)))),
    };
  });
  const targets = perEvent
    .filter((e) => TARGETS[e.kind])
    .map((e) => {
      const t = TARGETS[e.kind];
      const p95Ms = t.p95 === undefined ? undefined : t.p95 + (t.latency ? o.latency : 0);
      const met =
        (p95Ms === undefined || e.p95Ms <= p95Ms) && (t.processes === undefined || e.processes === t.processes);
      return {
        kind: e.kind,
        p95TargetMs: p95Ms,
        processesTarget: t.processes,
        p95Ms: e.p95Ms,
        processes: e.processes,
        met,
      };
    });
  const scripts = {};
  for (const r of runs)
    for (const e of r.events) for (const h of e.hooks) (scripts[`${h.script} ${e.event}`] ||= []).push(h.ms);
  const perHook = Object.entries(scripts).map(([k, v]) => ({
    hook: k,
    n: v.length / runs.length,
    medianMs: median(v),
    p95Ms: p95(v),
  }));
  // In-process view from the preload: node's own start-up, then the rest.
  const boot = median(runs.flatMap((r) => r.procs.map((p) => p.boot)));
  const waited = runs.map((r) => sum(r.events.map((e) => e.hooks.length)));
  const total = runs.map((r) => r.procs.length);
  const detachedByScript = {};
  for (const p of runs[0].procs) {
    const key = `${p.script} ${p.event.startsWith("/") ? "<job>" : p.event}`;
    detachedByScript[key] = (detachedByScript[key] || 0) + 1;
  }
  const out = {
    plugin: o.plugin,
    scenario: o.scenario,
    mode: o.mode || "both",
    latencyMs: o.latency,
    tools: o.tools,
    stops: o.stops,
    runs: o.runs,
    sessionHookWallMs: median(runs.map((r) => sum(r.events.map((e) => e.ms)))),
    perEvent,
    targets,
    perHook,
    nodeBootMs: boot,
    processesWaitedOn: median(waited),
    processesTotal: median(total),
    processesDetached: median(total) - median(waited),
    processesByScript: detachedByScript,
    unfinished: runs.map((r) => r.unfinished),
    stranded: runs.map((r) => r.stranded.length),
    drainMsAfterSessionEnd: median(runs.map((r) => r.drainMs)),
    ops: runs[0].ops,
    opsEveryRun: runs.every((r) => JSON.stringify(r.ops) === JSON.stringify(runs[0].ops)),
    injected: [...new Set(runs.flatMap((r) => r.events.flatMap((e) => e.out.map((s) => `${s} ${e.event}`))))],
  };
  if (o.json) fs.writeFileSync(o.json, JSON.stringify(out, null, 2));
  const f = (x) => x.toFixed(0).padStart(6);
  console.log(
    `plugin ${o.plugin}\nscenario ${o.scenario}, mode ${o.mode || "both"}, latency ${o.latency} ms, ${o.tools} tool calls, ${o.stops} stops, ${o.runs} runs`,
  );
  console.log(`\n${"event".padEnd(44)} firings  denied  procs  p50 ms  p95 ms  p99 ms  session ms`);
  for (const e of perEvent)
    console.log(
      `${e.kind.padEnd(44)} ${String(e.firings).padStart(7)} ${String(e.denied).padStart(7)} ${String(e.processes).padStart(6)} ${f(e.medianMs)}  ${f(e.p95Ms)}  ${f(e.p99Ms)}      ${f(e.sessionMs)}`,
    );
  console.log(`session hook wall time: ${out.sessionHookWallMs.toFixed(0)} ms`);
  if (targets.length) {
    console.log(`\n${"target".padEnd(44)} p95 ms  target  procs  target  met`);
    for (const t of targets)
      console.log(
        `${t.kind.padEnd(44)} ${f(t.p95Ms)}  ${(t.p95TargetMs === undefined ? "-" : `≤${t.p95TargetMs}`).padStart(6)} ${String(t.processes).padStart(6)}  ${String(t.processesTarget ?? "-").padStart(6)}  ${t.met ? "yes" : "NO"}`,
      );
  }
  console.log(`\nhook process                              n  p50 ms  p95 ms`);
  for (const h of perHook.sort((a, b) => a.hook.localeCompare(b.hook)))
    console.log(`${h.hook.padEnd(40)} ${String(h.n).padStart(3)} ${f(h.medianMs)}  ${f(h.p95Ms)}`);
  console.log(`\nnode start-up (to first user code): ${boot.toFixed(0)} ms`);
  console.log(
    `processes: ${out.processesWaitedOn} waited on, ${out.processesDetached} detached, ${out.processesTotal} in all`,
  );
  console.log(`by script (run 1): ${JSON.stringify(detachedByScript)}`);
  console.log(
    `unfinished ${out.unfinished}, stranded job files ${out.stranded}, drain ${out.drainMsAfterSessionEnd} ms`,
  );
  console.log(`ops (run 1; same every run: ${out.opsEveryRun}): ${JSON.stringify(out.ops)}`);
  console.log(`printed something: ${JSON.stringify(out.injected)}`);
}

main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
