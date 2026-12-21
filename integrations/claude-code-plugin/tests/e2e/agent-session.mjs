#!/usr/bin/env node
// One real agent session with the Loom plugin installed, on whatever OS runs
// it: the agent CLI installs the plugin from this checkout into a scratch
// home, then runs one headless turn against a local fake that answers both
// the model API and Loom. The model's turn runs shell commands (SHELL_TURN
// under Claude Code, one `echo` under Codex), so the session fires
// SessionStart, UserPromptSubmit, PostToolUse, Stop and SessionEnd the way
// the agent runs hooks on this platform (Claude Code with no shell, Codex
// through its shell), and the MCP entry's header helper runs the way the
// agent runs it. Under Claude Code the `echo` starts no hook before it, a
// `grep` starts the code hook, which judges it, and a pipe of `cat` into
// `grep` starts it twice; the session's close arrives after the client has
// exited. No model provider is called.
//
//   node agent-session.mjs claude --bin <path to claude>
//   node agent-session.mjs codex  --bin <path to the native codex binary>
//     [--port 7777]         the fake's port; the Codex plugin ships localhost:7777
//     [--expect-tool PowerShell]  Claude Code's shell tool must be this one: without
//                           Git Bash it is PowerShell
//     [--node-off-path]     the agent's PATH has no node, as for a GUI launch:
//                           Codex's launcher must find it under a version
//                           manager; Claude Code gets it from PATH in the env
//                           block of its settings.json, the documented fix
//                           (not on Windows: the stand-in nvm node is a sh script)
//     [--no-node]           Claude Code only: no node at all; every hook fails
//                           without blocking, and the turn's command still runs
//     [--token-env]         Claude Code only: the token is in LOOM_API_KEY and the
//                           server in LOOM_BASE_URL, with nothing saved under
//                           ~/.loom; Claude Code keeps the variable from the
//                           plugin's header helper, which must still send it
//                           on every MCP request, with no sign-up tried
//     [--switch]            five turns instead: a greeting, `loom: off-record`
//                           (Claude Code blocks it before the model; Codex's
//                           model is told the off line), "search loom" (the
//                           agent's Loom MCP call is denied by the tool hold
//                           before it reaches Loom), `/clear` and the same
//                           search in the session it starts, which stays off
//                           and says so in its /clear form, then `loom:
//                           on-record` and the search, which reaches Loom.
//                           Until then only the run ledger's mark reaches
//                           Loom. Codex's /clear is its TUI's: the turns after
//                           the off line run in `codex app-server`, which
//                           starts the cleared thread as the TUI does. The
//                           cleared session's transcript rows must be in time
//                           order; whether its start hook got source "clear"
//                           and whether the on-record row is stamped before or
//                           after the end its hook wrote are printed
//
// Exit 0 when the helper sent the token, each event's own Loom call arrived
// with it, and (Claude Code, which reports them) every hook exited 0 with
// nothing on stderr and each shell command ran after the PreToolUse hooks
// SHELL_TURN names, the first printing the session's run id outside Windows;
// with --no-node, when every hook failed on the missing node, none with exit
// 2, and the turn's commands ran; with --switch, when the helper sent the
// token and each of those turns went as described.
// Otherwise exit 1 naming what is missing.
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { OFF_PROGRESS_KEYS } from "../../lib/off-record-gate.mjs";
import { sessionView } from "../../lib/session-lineage.mjs";
import { tmpStatePath } from "../../lib/tmp-state.mjs";
import { appServer, jsonLines } from "./codex-app-server.mjs";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..", "..");
const TOKEN = "loom-e2e-token";
const MODEL_KEY = "e2e-model-key";

function parseArgs(argv) {
  const out = {
    agent: argv[0],
    bin: "",
    port: 7777,
    nodeOffPath: false,
    noNode: false,
    tokenEnv: false,
    expectTool: "",
    switch: false,
  };
  for (let i = 1; i < argv.length; i++) {
    if (argv[i] === "--bin") out.bin = argv[++i];
    else if (argv[i] === "--port") out.port = Number(argv[++i]);
    else if (argv[i] === "--node-off-path") out.nodeOffPath = true;
    else if (argv[i] === "--no-node") out.noNode = true;
    else if (argv[i] === "--token-env") out.tokenEnv = true;
    else if (argv[i] === "--expect-tool") out.expectTool = argv[++i];
    else if (argv[i] === "--switch") out.switch = true;
    else throw new Error(`unknown argument ${argv[i]}`);
  }
  if (
    !["claude", "codex"].includes(out.agent) ||
    !out.bin ||
    (out.noNode && (out.agent !== "claude" || out.nodeOffPath)) ||
    (out.tokenEnv && (out.agent !== "claude" || out.noNode)) ||
    (out.switch && (out.noNode || out.nodeOffPath || out.tokenEnv || out.expectTool))
  ) {
    throw new Error(
      "usage: agent-session.mjs claude|codex --bin <path> [--port n] [--node-off-path] [--no-node] [--token-env] [--expect-tool <name>] [--switch]",
    );
  }
  return out;
}

// The model's side: Claude Code's turn runs SHELL_TURN's commands one at a
// time and Codex's one shell command, and the request that carries the last
// output ends with text. Under --switch (`mcp`, the fake's state) the first
// request of a turn asked to "search loom" calls the Loom search tool
// instead, and every other request only answers. Claude Code speaks the
// Messages API, Codex the Responses API; both stream server-sent events.
function sse(res, events) {
  res.writeHead(200, { "content-type": "text/event-stream" });
  for (const [type, data] of events) res.write(`event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`);
  res.end();
}

// Each tool call has its own id: a resumed session holds the earlier ones.
let calls = 0;

// Claude Code's shell commands, in the scratch checkout that holds e2e.txt,
// and the PreToolUse hooks each starts: one code hook handler for each listed
// program it runs (hooks/hooks.json), so none for the echo, one for the grep
// and two for the pipe. The first prints the run id the SessionStart hook set
// in the session's shell (lib/session-env.mjs) with printenv: Claude Code
// starts every PreToolUse hook whose `if` names a program for a command that
// expands a variable, so `echo "$LOOM_RUN_ID"` would start them all. No
// PreToolUse hook matches PowerShell, the shell tool without Git Bash, whose
// turn runs the echo alone.
const RUN_ID_ECHO = "printenv LOOM_RUN_ID; echo e2e-ok";
const SHELL_TURN = {
  Bash: [
    [RUN_ID_ECHO, 0],
    ["grep -n e2e-ok e2e.txt", 1],
    ["cat e2e.txt | grep e2e-ok", 2],
  ],
  PowerShell: [["echo e2e-ok", 0]],
};

/** Whether this request of the turn in `state.phase` calls the Loom search:
 *  the first one whose person's message asks for it, when the tool is listed. */
function searchOnce(state, said, tool) {
  if (!tool || state.searched.has(state.phase) || !said.includes("search loom")) return false;
  state.searched.add(state.phase);
  return true;
}

function messagesTurn(body, res, mcp) {
  const tools = (body.tools || []).map((t) => t.name);
  // A hook's context may follow the person's message as a system message.
  const last = (body.messages || []).findLast((m) => m.role === "user")?.content ?? "";
  const shell = ["Bash", "PowerShell"].find((t) => tools.includes(t));
  const loom = tools.find((t) => /^mcp__.*loom.*__loom_search$/.test(t));
  // The next command is the one after those whose results the conversation holds.
  const blocks = (body.messages || []).flatMap((m) => (Array.isArray(m.content) ? m.content : []));
  const [command] = SHELL_TURN[shell]?.[blocks.filter((c) => c.type === "tool_result").length] ?? [];
  let call = null;
  if (mcp) {
    if (searchOnce(mcp, JSON.stringify(last), loom)) call = { name: loom, input: { query: "e2e" } };
  } else if (command) call = { name: shell, input: { command, description: "e2e" } };
  const message = {
    id: "msg_e2e",
    type: "message",
    role: "assistant",
    model: body.model,
    content: [],
    usage: { input_tokens: 1, output_tokens: 1 },
  };
  const block = call ? { type: "tool_use", id: `toolu_e2e${++calls}`, ...call } : { type: "text", text: "e2e done" };
  const stop = block.type === "tool_use" ? "tool_use" : "end_turn";
  if (!body.stream) {
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ ...message, content: [block], stop_reason: stop }));
    return;
  }
  const start = block.type === "text" ? { type: "text", text: "" } : { ...block, input: {} };
  const delta =
    block.type === "text"
      ? { type: "text_delta", text: block.text }
      : { type: "input_json_delta", partial_json: JSON.stringify(block.input) };
  sse(res, [
    ["message_start", { message }],
    ["content_block_start", { index: 0, content_block: start }],
    ["content_block_delta", { index: 0, delta }],
    ["content_block_stop", { index: 0 }],
    ["message_delta", { delta: { stop_reason: stop, stop_sequence: null }, usage: { output_tokens: 1 } }],
    ["message_stop", {}],
  ]);
}

function responsesTurn(body, res, mcp) {
  const tools = (body.tools || []).map((t) => t.name);
  const input = Array.isArray(body.input) ? body.input : [];
  const asked = input.findLastIndex((i) => i.type === "message" && i.role === "user");
  const answered = JSON.stringify(body.input ?? "").includes("function_call_output");
  const args = {
    exec_command: { cmd: "echo e2e-ok" },
    shell_command: { command: "echo e2e-ok" },
    shell: { command: ["echo", "e2e-ok"] },
  };
  const name = Object.keys(args).find((t) => tools.includes(t));
  // Codex lists an MCP server's tools as one namespace tool: mcp__loom holding loom_search.
  const loom = (body.tools || []).find((t) => t.type === "namespace" && t.tools?.some((x) => x.name === "loom_search"));
  let call = null;
  if (mcp) {
    if (searchOnce(mcp, JSON.stringify(input[asked] ?? ""), loom))
      call = { namespace: loom.name, name: "loom_search", arguments: JSON.stringify({ query: "e2e" }) };
  } else if (!answered && name) call = { name, arguments: JSON.stringify(args[name]) };
  const item = call
    ? { type: "function_call", id: `fc_e2e${++calls}`, call_id: `call_e2e${calls}`, ...call }
    : { type: "message", role: "assistant", id: "msg_e2e", content: [{ type: "output_text", text: "e2e done" }] };
  const usage = {
    input_tokens: 1,
    input_tokens_details: null,
    output_tokens: 1,
    output_tokens_details: null,
    total_tokens: 2,
  };
  sse(res, [
    ["response.created", { response: { id: "resp_e2e" } }],
    ["response.output_item.done", { item }],
    ["response.completed", { response: { id: "resp_e2e", usage } }],
  ]);
}

/** The JSON-RPC answer of a Loom MCP server with one tool, loom_search. */
function mcpAnswer(body) {
  const result =
    body.method === "initialize"
      ? {
          protocolVersion: body.params?.protocolVersion || "2025-06-18",
          capabilities: { tools: {} },
          serverInfo: { name: "loom", version: "e2e" },
        }
      : body.method === "tools/list"
        ? {
            tools: [
              {
                name: "loom_search",
                description: "Search Loom memory.",
                inputSchema: { type: "object", properties: { query: { type: "string" } }, required: ["query"] },
              },
            ],
          }
        : body.method === "tools/call"
          ? { content: [{ type: "text", text: "no results" }] }
          : {};
  return { jsonrpc: "2.0", id: body.id, result };
}

/** The fake: the model API under /v1/messages and /v1/responses, Loom for
 *  everything else (optional dummy signup, other ops empty success, MCP 401,
 *  or with `mcp` an MCP server). `seen` records each request's path and
 *  Authorization header, the JSON-RPC method, whether its body is marked off
 *  the record, and `state.phase` when it came; with `mcp`, a model request's
 *  body too. */
export async function startFake(port, { indexedRepos = [], prefix = "", signup = false, mcp = false } = {}) {
  const seen = [];
  const state = { phase: "", searched: new Set() };
  const handler = (req, res) => {
    let raw = "";
    req.on("data", (d) => (raw += d));
    req.on("end", () => {
      let body = {};
      try {
        body = JSON.parse(raw || "{}");
      } catch {
        /* a non-JSON body is recorded like any other */
      }
      const rawUrl = req.url || "";
      const url = prefix && rawUrl.startsWith(prefix + "/") ? rawUrl.slice(prefix.length) : rawUrl;
      seen.push({
        path: rawUrl.split("?")[0],
        url: rawUrl,
        auth: req.headers.authorization || "",
        scope: req.headers["x-loom-code-scope"] || "",
        mode: body.mode,
        repos: body.repos,
        rpc: body.method,
        offRecord: body.metadata?.off_record === true,
        // A run.progress body: what a report of the run's live state carried.
        progress: url.startsWith("/v1/run.progress") ? body : null,
        phase: state.phase,
        body: mcp && /^\/v1\/(messages|responses)/.test(url) ? raw : "",
      });
      if (url.startsWith("/v1/messages/count_tokens")) {
        res.writeHead(200, { "content-type": "application/json" });
        res.end('{"input_tokens":1}');
      } else if (url.startsWith("/v1/messages")) messagesTurn(body, res, mcp && state);
      else if (url.startsWith("/v1/responses")) responsesTurn(body, res, mcp && state);
      else if (signup && url === "/v1/auth/agent-signup") {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ token: TOKEN, namespace: "local", org: "e2e", subject: "you", claim_code: "" }));
      } else if (url.startsWith("/mcp") && mcp) {
        // A notification gets no answer; a GET for the server's own stream is not served.
        if (req.method !== "POST" || body.id === undefined) res.writeHead(req.method === "POST" ? 202 : 405);
        else res.writeHead(200, { "content-type": "application/json" });
        res.end(req.method === "POST" && body.id !== undefined ? JSON.stringify(mcpAnswer(body)) : "");
      } else if (url.startsWith("/mcp")) {
        // The helper's header is what is under test, not the MCP protocol.
        res.writeHead(401, { "content-type": "application/json" });
        res.end("{}");
      } else {
        // A begun run has an id, so the session's end has a run to close.
        const run = url.startsWith("/v1/run.begin") ? { run_id: body.run_id } : {};
        res.writeHead(200, { "content-type": "application/json" });
        res.end(
          JSON.stringify({
            rendered: "",
            results: [],
            repos: url.startsWith("/v1/code.repos") ? indexedRepos : [],
            ...run,
          }),
        );
      }
    });
  };
  // `localhost` resolves to ::1 first on some hosts: listen on both.
  const servers = [];
  let boundPort = port;
  for (const host of ["127.0.0.1", "::1"]) {
    const server = http.createServer(handler);
    try {
      await new Promise((resolve, reject) => {
        server.once("error", reject);
        server.listen(boundPort, host, resolve);
      });
      servers.push(server);
      boundPort = server.address().port;
    } catch (e) {
      // No IPv6 here: IPv4 alone serves. Anything else (the port taken) fails.
      if (host === "127.0.0.1" || !["EADDRNOTAVAIL", "EAFNOSUPPORT"].includes(e.code)) throw e;
    }
  }
  const close = () => Promise.all(servers.map((s) => new Promise((r) => s.close(r))));
  return { seen, state, close, url: `http://localhost:${boundPort}` };
}

export function run(cmd, args, { env, cwd, timeoutMs = 180000, input = "" }) {
  return new Promise((resolve) => {
    const child = spawn(cmd, args, { env, cwd, stdio: ["pipe", "pipe", "pipe"], windowsHide: true });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (d) => (stdout += d));
    child.stderr.on("data", (d) => (stderr += d));
    const timer = setTimeout(() => child.kill("SIGKILL"), timeoutMs);
    child.on("error", (e) => {
      clearTimeout(timer);
      resolve({ status: -1, stdout, stderr: `${stderr}${e.message}` });
    });
    child.on("close", (status) => {
      clearTimeout(timer);
      resolve({ status, stdout, stderr });
    });
    child.stdin.end(input);
  });
}

/** A scratch home holding only the Loom token (nothing when the session's
 *  environment carries it), with HOME and USERPROFILE both pointing at it. */
export function scratch({ tokenFile = true } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-e2e-"));
  const home = path.join(dir, "home");
  const work = path.join(dir, "work");
  fs.mkdirSync(path.join(home, ".loom"), { recursive: true });
  fs.mkdirSync(work);
  // A checkout, so the hooks resolve its root as on a user's machine (the
  // temp directory is /private/var on macOS, an 8.3 path on Windows). Best
  // effort: the no-Git-Bash step has no git at all.
  let checkout = true;
  try {
    execFileSync("git", ["init", "-q"], { cwd: work, stdio: "ignore", windowsHide: true });
    // A remote, so the hooks look the checkout's repository up.
    execFileSync("git", ["remote", "add", "origin", "https://github.com/example/e2e.git"], {
      cwd: work,
      stdio: "ignore",
      windowsHide: true,
    });
  } catch (e) {
    if (e.code !== "ENOENT") throw e;
    checkout = false; // no git here: outside a checkout the hooks still run
  }
  if (tokenFile) fs.writeFileSync(path.join(home, ".loom", "token"), TOKEN, { mode: 0o600 });
  return { dir, home, work, checkout };
}

/** Drops every PATH directory that holds node; returns node's file name. */
function stripNode(env) {
  const exe = process.platform === "win32" ? "node.exe" : "node";
  const own = path.dirname(process.execPath);
  if (["/bin", "/usr/bin"].includes(own)) throw new Error(`hiding node needs node outside ${own}`);
  const key = Object.keys(env).find((k) => k.toUpperCase() === "PATH") || "PATH";
  env[key] = env[key]
    .split(path.delimiter)
    .filter((d) => d && !fs.existsSync(path.join(d, exe)))
    .join(path.delimiter);
  return exe;
}

/** PATH without any directory holding node, and a home where node is found
 *  only as nvm's default install, as for an agent started from the Dock. That
 *  node notes each run's arguments (not its --version probe) in a file.
 *  Returns the directory that holds it. */
function hideNode(env, home) {
  const exe = stripNode(env);
  const bin = path.join(home, ".nvm", "versions", "node", `v${process.versions.node}`, "bin");
  fs.mkdirSync(bin, { recursive: true });
  const used = path.join(home, "nvm-node-used");
  fs.writeFileSync(
    path.join(bin, exe),
    `#!/bin/sh\n[ "$1" = --version ] || echo "$*" >> "${used}"\nexec "${process.execPath}" "$@"\n`,
    { mode: 0o755 },
  );
  fs.mkdirSync(path.join(home, ".nvm", "alias"), { recursive: true });
  fs.writeFileSync(path.join(home, ".nvm", "alias", "default"), `${process.versions.node}\n`);
  env.LOOM_NODE_SYSTEM_DIRS = "";
  // A runner's own version managers point elsewhere: only this home's nvm.
  for (const k of [
    "NVM_DIR",
    "NVM_BIN",
    "FNM_DIR",
    "VOLTA_HOME",
    "ASDF_DATA_DIR",
    "MISE_DATA_DIR",
    "NODENV_ROOT",
    "N_PREFIX",
  ]) {
    delete env[k];
  }
  return bin;
}

export function baseEnv(home) {
  const tmp = path.join(home, "tmp");
  fs.mkdirSync(tmp, { recursive: true });
  const env = { ...process.env, HOME: home, USERPROFILE: home, TMPDIR: tmp, TMP: tmp, TEMP: tmp };
  for (const k of Object.keys(env)) {
    if (/^(LOOM_|ANTHROPIC_|CLAUDE_|CODEX_|OPENAI_)/.test(k)) delete env[k];
  }
  return env;
}

/** A scratch Claude Code with the plugin installed: its environment, or the problems. */
async function claudeHome(opts, box, url) {
  const env = baseEnv(box.home);
  env.ANTHROPIC_API_KEY = MODEL_KEY;
  env.ANTHROPIC_BASE_URL = url;
  env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = "1";
  env.DISABLE_AUTOUPDATER = "1";
  const setup = [
    ["plugin", "marketplace", "add", repoRoot],
    [
      "plugin",
      "install",
      "clickhouse-loom@loom",
      "--config",
      `server_url=${url}/mcp?toolset=coding&schema_profile=plugin`,
    ],
  ];
  for (const args of setup) {
    const r = await run(opts.bin, args, { env, cwd: box.work, timeoutMs: 120000 });
    if (r.status !== 0) return { problems: [`claude ${args.join(" ")} exited ${r.status}: ${r.stderr}${r.stdout}`] };
  }
  return { env, problems: [] };
}

async function claudeSession(opts, box, url) {
  const home = await claudeHome(opts, box, url);
  if (home.problems.length) return home;
  const { env } = home;
  if (opts.nodeOffPath) {
    const nvmBin = hideNode(env, box.home);
    const settings = path.join(box.home, ".claude", "settings.json");
    const current = fs.existsSync(settings) ? JSON.parse(fs.readFileSync(settings, "utf8")) : {};
    current.env = { ...current.env, PATH: `${nvmBin}${path.delimiter}${env.PATH}` };
    fs.writeFileSync(settings, JSON.stringify(current));
  }
  if (opts.noNode) stripNode(env);
  if (opts.tokenEnv) Object.assign(env, { LOOM_API_KEY: TOKEN, LOOM_BASE_URL: url });
  fs.writeFileSync(path.join(box.work, "e2e.txt"), "e2e-ok\n");
  const r = await run(
    opts.bin,
    [
      "-p",
      "run the e2e command",
      "--allowedTools",
      "Bash,PowerShell",
      "--output-format",
      "stream-json",
      "--verbose",
      "--include-hook-events",
    ],
    { env, cwd: box.work },
  );
  const problems = [];
  if (r.status !== 0) problems.push(`claude -p exited ${r.status}: ${r.stderr}`);
  const events = jsonLines(r.stdout);
  const hooks = events.filter((e) => e.type === "system" && e.subtype === "hook_response");
  const fired = new Set(hooks.map((h) => h.hook_event));
  // Each tool call in stream order: its command, the PreToolUse hooks Claude
  // Code reported between the call and its result, and whether it ran.
  // PreToolUse runs for Read and Grep, and for a Bash command that runs one of
  // the listed programs (cat … rg, gh), once for each it runs.
  const calls = [];
  for (const e of events) {
    for (const c of Array.isArray(e.message?.content) ? e.message.content : []) {
      if (c.type === "tool_use")
        calls.push({ id: c.id, tool: c.name, command: c.input?.command, hooks: 0, ran: false });
      const call = calls.find((k) => k.id === c.tool_use_id);
      if (c.type === "tool_result" && call) {
        call.output = String(c.content);
        call.ran = !c.is_error && call.output.includes("e2e-ok");
      }
    }
    if (e.type === "system" && e.subtype === "hook_response" && e.hook_event === "PreToolUse" && calls.length)
      calls.at(-1).hooks++;
  }
  const tool = calls[0]?.tool;
  const expected = ["SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"];
  if (opts.expectTool && tool !== opts.expectTool)
    problems.push(`the turn's shell tool was ${tool}, not ${opts.expectTool}`);
  for (const ev of expected) {
    if (!fired.has(ev)) problems.push(`no ${ev} hook ran`);
  }
  const turn = SHELL_TURN[tool] ?? [];
  if (!turn.length) problems.push("no shell command ran");
  else if (calls.length !== turn.length) problems.push(`the turn made ${calls.length} tool calls, not ${turn.length}`);
  for (const [i, [command, starts]] of turn.entries()) {
    const call = calls[i];
    if (call?.command !== command || !call.ran) problems.push(`the shell command \`${command}\` did not run`);
    else if (call.hooks !== starts)
      problems.push(`${call.hooks} PreToolUse hooks ran before \`${command}\`, not ${starts}`);
  }
  if (opts.noNode) {
    // Each hook fails on the missing node, and none blocks the turn.
    for (const h of hooks) {
      if (h.exit_code === 0 || h.exit_code === 2 || !/node/.test(String(h.stderr || "")))
        problems.push(`${h.hook_name} exited ${h.exit_code} with no node: ${String(h.stderr || "").trim()}`);
    }
    return { problems, transcript: r.stdout + r.stderr };
  }
  // The code hook judged the grep: its process claimed the call under the
  // session and tool call ids Claude Code gave it (hooks/loom-code-shunt.mjs).
  const sid = events.find((e) => e.type === "system" && e.subtype === "init")?.session_id;
  const grep = calls.find((c) => c.command?.startsWith("grep "));
  if (grep && !fs.existsSync(tmpStatePath("code-call", `${sid}|${grep.id}`, { ext: ".claim", tmp: env.TMPDIR })))
    problems.push(`the code hook did not judge \`${grep.command}\``);
  // The session's shell holds its run id, for the commit trailer hook; on
  // Windows the plugin sets none.
  const echo = calls.find((c) => c.command === RUN_ID_ECHO && c.ran);
  const runId = process.platform === "win32" ? "" : `cc-${sid}`;
  const printed = echo?.output.replace(/e2e-ok\s*$/, "").trim();
  if (echo && printed !== runId)
    problems.push(`the session's shell held LOOM_RUN_ID ${JSON.stringify(printed)}, not ${JSON.stringify(runId)}`);
  // A hook's stdout reaches the agent: the primer is SessionStart's.
  if (!hooks.some((h) => h.hook_event === "SessionStart" && String(h.output || "").includes("# Loom"))) {
    problems.push("SessionStart's primer never reached Claude Code");
  }
  for (const h of hooks) {
    if (h.exit_code !== 0 || (h.stderr || "").trim()) {
      problems.push(`${h.hook_name} exited ${h.exit_code} with stderr: ${String(h.stderr || "").trim()}`);
    }
  }
  return { problems, transcript: r.stdout + r.stderr };
}

/** A scratch Codex with the plugin installed and the fake as its model
 *  provider: its environment, or the problems. */
async function codexHome(opts, box, url) {
  const env = baseEnv(box.home);
  env.E2E_MODEL_KEY = MODEL_KEY;
  // Codex on Windows takes its home from the profile folder, not USERPROFILE:
  // name it, where the header helper (which reads the home directory) looks.
  const codexHome = path.join(box.home, ".codex");
  fs.mkdirSync(codexHome, { recursive: true });
  env.CODEX_HOME = codexHome;
  const setup = [
    ["plugin", "marketplace", "add", repoRoot],
    ["plugin", "add", "loom@loom"],
  ];
  for (const args of setup) {
    const r = await run(opts.bin, args, { env, cwd: box.work, timeoutMs: 120000 });
    if (r.status !== 0) return { problems: [`codex ${args.join(" ")} exited ${r.status}: ${r.stderr}${r.stdout}`] };
  }
  // The model provider goes first: keys after a table header belong to it.
  const config = fs.readFileSync(path.join(codexHome, "config.toml"), "utf8");
  const provider = [
    'model = "gpt-5.1-codex"',
    'model_provider = "e2e"',
    "",
    "[model_providers.e2e]",
    'name = "e2e"',
    `base_url = "${url}/v1"`,
    'wire_api = "responses"',
    'env_key = "E2E_MODEL_KEY"',
    "supports_websockets = false",
    "",
  ].join("\n");
  fs.writeFileSync(path.join(codexHome, "config.toml"), `${provider}\n${config}`);
  return { env, problems: [] };
}

async function codexSession(opts, box, url) {
  const home = await codexHome(opts, box, url);
  if (home.problems.length) return home;
  const { env } = home;
  if (opts.nodeOffPath) hideNode(env, box.home);
  const r = await run(
    opts.bin,
    [
      "exec",
      "--json",
      "--skip-git-repo-check",
      "--dangerously-bypass-approvals-and-sandbox",
      "--dangerously-bypass-hook-trust",
      "run the e2e command",
    ],
    { env, cwd: box.work },
  );
  const problems = [];
  if (r.status !== 0) problems.push(`codex exec exited ${r.status}: ${r.stderr}`);
  const ran = jsonLines(r.stdout).some(
    (e) =>
      e.type === "item.completed" &&
      e.item?.type === "command_execution" &&
      e.item.exit_code === 0 &&
      String(e.item.aggregated_output).includes("e2e-ok"),
  );
  if (!ran) problems.push("the shell command did not run");
  return { problems, transcript: r.stdout + r.stderr };
}

const SWITCH_TURNS = [
  ["greet", "hello"],
  ["off", "loom: off-record"],
  ["held", "search loom"],
  // The first prompt of the session `/clear` starts.
  ["clear", "search loom"],
  ["on", "loom: on-record\nsearch loom"],
];
/** The turns between the off line and `loom: on-record`. */
const OFF_TURNS = ["held", "clear"];

/** Waits, at most 20 s, until the fake has had no request for a second: the
 *  greeting's detached posts land before the session goes off. */
async function settle(fake) {
  const end = Date.now() + 20000;
  for (let count = -1; count !== fake.seen.length && Date.now() < end; ) {
    count = fake.seen.length;
    await new Promise((r) => setTimeout(r, 1000));
  }
}

/** The newest file under `dir` whose name ends with `suffix`, or "". */
function findFile(dir, suffix) {
  const found = [];
  const walk = (d) => {
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      const p = path.join(d, e.name);
      if (e.isDirectory()) walk(p);
      else if (e.name.endsWith(suffix)) found.push(p);
    }
  };
  try {
    walk(dir);
  } catch {
    /* no such directory: no transcript */
  }
  return found.sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs)[0] || "";
}

/** The --switch checks both hosts share, on what the fake saw in each turn
 *  and on the session `/clear` started (`sid`): its record and its
 *  transcript (`isTurnRow` takes the rows a hook reads as turns, `isOnRow`
 *  the on-record prompt's); pushes to `problems`, returns the lines to print. */
function switchChecks({ fake, problems, transcript, isTurnRow, isOnRow, sid, env }) {
  const inTurn = (phase, want) => fake.seen.some((s) => s.phase === phase && want(s));
  const told = (phase, text) => inTurn(phase, (s) => s.body.includes(text));
  for (const phase of OFF_TURNS) {
    if (inTurn(phase, (s) => s.rpc === "tools/call"))
      problems.push(`the Loom search reached Loom while off (${phase})`);
    if (!told(phase, "Off the record: not sent to Loom"))
      problems.push(`the model never got the tool hold's deny for its Loom search (${phase})`);
  }
  // While off, the hooks send the run ledger's mark alone: its begin and
  // close, and reports of its turn and wait.
  const mark = (s) =>
    (s.offRecord && ["/v1/run.begin", "/v1/run.complete"].includes(s.path)) ||
    (s.progress && Object.keys(s.progress).every((k) => OFF_PROGRESS_KEYS.has(k)));
  for (const s of fake.seen) {
    const op = OFF_TURNS.includes(s.phase) && s.path.startsWith("/v1/") && !/^\/v1\/(messages|responses)/.test(s.path);
    if (op && !mark(s)) problems.push(`${s.path} reached Loom while off (${s.phase})`);
  }
  if (!inTurn("on", (s) => s.rpc === "tools/call")) problems.push("the Loom search never reached Loom once on");
  if (!told("on", "back on the record")) problems.push("the model was never told the session is back on the record");
  // A record carries the clear only where its start hook got source "clear".
  const view = sessionView(sid, { env, tmp: env.TMPDIR });
  const carried = view.carried === "clear";
  if (!carried) problems.push("the record of the session /clear started does not carry the clear");
  const notes = [`the start hook after /clear got source "clear" and kept the session off: ${carried ? "yes" : "no"}`];
  if (!transcript) {
    problems.push("no transcript of the session was found");
    return notes;
  }
  const rows = jsonLines(fs.readFileSync(transcript, "utf8")).filter(isTurnRow);
  const times = rows.map((r) => Date.parse(r.timestamp ?? ""));
  const back = times.findIndex((t, i) => i > 0 && t < Math.max(...times.slice(0, i).filter(Number.isFinite)));
  const shape = (r) =>
    `${r.type}${r.subtype ? `/${r.subtype}` : ""}${r.payload?.type ? `/${r.payload.type}` : ""} ${r.timestamp}`;
  if (back > 0)
    problems.push(
      `transcript row ${back + 1} (${shape(rows[back])}) is stamped before a row above it: ${rows.slice(0, back).map(shape).join(", ")}`,
    );
  const on = rows.findIndex(isOnRow);
  const end = view.spans.at(-1)?.[1];
  if (on < 0 || !Number.isFinite(times[on]) || !Number.isFinite(end)) {
    problems.push("no stamped on-record row, or no closed span in the session record");
  } else {
    const ms = times[on] - end;
    notes.push(`the on-record row is stamped ${ms < 0 ? "before" : "at or after"} the end its hook wrote (${ms} ms)`);
  }
  notes.push(`${rows.length} turn rows of the transcript in time order: ${back < 0 ? "yes" : "no"}`);
  return notes;
}

/** The text blocks of a Claude Code transcript row. */
const rowText = (r) =>
  typeof r.message?.content === "string"
    ? r.message.content
    : (r.message?.content || []).map((b) => b.text || "").join("\n");

/** The --switch turns under Claude Code: one `-p` run each, every later one
 *  resuming the session, with the Loom server's tools allowed so only the
 *  tool hold can refuse the search. A `-p /clear` run ends the session and
 *  starts the one the later turns resume. */
async function claudeSwitch(opts, box, url, fake) {
  const home = await claudeHome(opts, box, url);
  if (home.problems.length) return home;
  const { env } = home;
  // The model is handed the Loom tool itself, not through a tool search.
  env.ENABLE_TOOL_SEARCH = "false";
  let sid = crypto.randomUUID();
  const problems = [];
  const outputs = [];
  const claude = async (phase, prompt) => {
    const r = await run(
      opts.bin,
      [
        "-p",
        prompt,
        phase === "greet" ? "--session-id" : "--resume",
        sid,
        "--allowedTools",
        "mcp__plugin_clickhouse-loom_loom",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-hook-events",
      ],
      { env, cwd: box.work },
    );
    outputs.push(`--- ${phase}: ${prompt}\n${r.stdout}${r.stderr}`);
    return jsonLines(r.stdout);
  };
  const answered = (events, event, text) =>
    events.some(
      (e) =>
        e.type === "system" &&
        e.subtype === "hook_response" &&
        e.hook_event === event &&
        JSON.stringify(e).includes(text),
    );
  for (const [phase, prompt] of SWITCH_TURNS) {
    fake.state.phase = phase;
    if (phase === "clear") {
      const events = await claude(phase, "/clear");
      const cleared = events.findLast((e) => e.type === "system" && e.subtype === "init")?.session_id;
      if (!cleared || cleared === sid)
        return { problems: [...problems, "/clear started no session"], transcript: outputs.join("\n") };
      sid = cleared;
      if (!answered(events, "SessionStart", "still off the record after /clear"))
        problems.push("SessionStart never said the session /clear started is still off");
    }
    const events = await claude(phase, prompt);
    if (phase === "greet") await settle(fake);
    // The launcher blocks a prompt that is only a switch: no model request carries it.
    if (phase === "off" && !answered(events, "UserPromptSubmit", "off the record from this prompt on"))
      problems.push("UserPromptSubmit never answered the off switch");
  }
  const said = (s) => {
    const last = (JSON.parse(s.body || "{}").messages || []).findLast((m) => m.role === "user")?.content ?? "";
    return (typeof last === "string" ? [last] : last.map((b) => b.text || "")).map((t) => t.trim());
  };
  if (fake.seen.some((s) => s.phase === "off" && s.body && said(s).includes("loom: off-record")))
    problems.push("the off switch reached the model");
  const notes = switchChecks({
    fake,
    problems,
    sid,
    env,
    transcript: findFile(path.join(box.home, ".claude", "projects"), `${sid}.jsonl`),
    // As the capture reads turns: not text the client wrote, such as the
    // `/clear` echo, stamped when typed, below the caveat row written after it.
    isTurnRow: (r) => (r.type === "user" || r.type === "assistant") && !r.isMeta && !rowText(r).startsWith("<"),
    isOnRow: (r) => r.type === "user" && !r.isMeta && rowText(r).includes("loom: on-record"),
  });
  return { problems, notes, transcript: outputs.join("\n") };
}

/** The --switch turns under Codex: `exec` and `exec resume` for the greeting
 *  and the off line, then one app-server for the rest, as in Codex's TUI: a
 *  prompt of the resumed thread (Codex runs a thread's SessionStart with its
 *  first prompt in a process), `/clear`, which starts a thread whose start
 *  source is "clear", and that thread's prompts. Codex cannot block a
 *  prompt: the model is told the off line instead. */
async function codexSwitch(opts, box, url, fake) {
  const home = await codexHome(opts, box, url);
  if (home.problems.length) return home;
  const { env } = home;
  const problems = [];
  const outputs = [];
  let thread = "";
  const flags = [
    "--json",
    "--skip-git-repo-check",
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-bypass-hook-trust",
  ];
  for (const [phase, prompt] of SWITCH_TURNS.slice(0, 2)) {
    fake.state.phase = phase;
    const args = phase === "greet" ? ["exec", ...flags, prompt] : ["exec", "resume", ...flags, thread, prompt];
    const r = await run(opts.bin, args, { env, cwd: box.work });
    outputs.push(`--- ${phase}\n${r.stdout}${r.stderr}`);
    if (r.status !== 0) problems.push(`codex ${phase} turn exited ${r.status}`);
    thread ||= jsonLines(r.stdout).find((e) => e.type === "thread.started")?.thread_id || "";
    if (!thread) return { problems: [...problems, "codex exec named no thread"], transcript: outputs.join("\n") };
    if (phase === "greet") await settle(fake);
  }
  const server = appServer(opts.bin, { env, cwd: box.work });
  const params = { cwd: box.work, approvalPolicy: "never", sandbox: "danger-full-access" };
  try {
    await server.open({ trustHooks: true });
    await server.call("thread/resume", { threadId: thread, ...params });
    for (const [phase, prompt] of SWITCH_TURNS.slice(2)) {
      fake.state.phase = phase;
      if (phase === "clear")
        thread = (await server.call("thread/start", { ...params, sessionStartSource: "clear" })).thread.id;
      await server.turn(thread, prompt);
    }
  } catch (e) {
    problems.push(`codex app-server: ${e.message}`);
  } finally {
    outputs.push(`--- app-server\n${await server.close()}`);
  }
  const told = (phase, text) => fake.seen.some((s) => s.phase === phase && s.body.includes(text));
  if (!told("off", "off the record from this prompt on"))
    problems.push("the model was never told the session is off the record");
  if (!told("clear", "still off the record after /clear"))
    problems.push("the model was never told the session /clear started is still off");
  const notes = switchChecks({
    fake,
    problems,
    sid: thread,
    env,
    transcript: findFile(path.join(box.home, ".codex", "sessions"), `${thread}.jsonl`),
    isTurnRow: (r) => (r.type === "response_item" && r.payload?.type === "message") || r.type === "compacted",
    isOnRow: (r) =>
      r.type === "response_item" &&
      r.payload?.role === "user" &&
      JSON.stringify(r.payload.content ?? "").includes("loom: on-record"),
  });
  return { problems, notes, transcript: outputs.join("\n") };
}

/** A Loom call only one event's hooks make, by that event: the primer's
 *  startup pack, the run the first prompt opens, the tool call's record, the
 *  turns the Stop reports and the call that ends the turn or the run: under
 *  Codex the Stop's report of the turn's end, under Claude Code the run's
 *  close, which its SessionEnd hook hands to a detached process, so the call
 *  comes from a process the client's exit did not end. PreToolUse sends
 *  nothing outside an indexed checkout; Claude Code reports its hook results
 *  instead. */
function expectedCalls(agent) {
  return {
    SessionStart: (s) => s.path === "/v1/context.pack" && s.mode === "startup",
    UserPromptSubmit: (s) => s.path === "/v1/run.begin",
    PostToolUse: (s) => s.path === "/v1/observe.record",
    // Claude Code also appends the conversation at SessionEnd; its usage
    // hook runs at Stop alone.
    Stop: (s) => s.path === (agent === "claude" ? "/v1/cost.record_turns" : "/v1/conversation.append"),
    // Codex waits for the Stop hook that reports the turn's end. Claude Code's
    // Stop hands the report to a detached copy, and a session that ends at once
    // can close the run first: a closed run takes no report, so the close is
    // the call it owes.
    ...(agent === "claude"
      ? { SessionEnd: (s) => s.path === "/v1/run.complete" }
      : { "Stop's run report": (s) => s.path === "/v1/run.progress" && s.progress?.turn_open === false }),
  };
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const fake = await startFake(opts.port, { mcp: opts.switch });
  const url = fake.url;
  const box = scratch({ tokenFile: !opts.tokenEnv });
  const EXPECTED_CALLS = opts.switch ? {} : expectedCalls(opts.agent);
  const session = opts.switch
    ? { claude: claudeSwitch, codex: codexSwitch }[opts.agent]
    : { claude: claudeSession, codex: codexSession }[opts.agent];
  let result;
  try {
    result = await session(opts, box, url, fake);
    // Stop and SessionEnd hand their posts to detached processes: give them time to land.
    const deadline = opts.noNode || opts.switch ? 0 : Date.now() + 20000;
    const landed = () => Object.values(EXPECTED_CALLS).every((call) => fake.seen.some(call));
    while (Date.now() < deadline && !landed()) {
      await new Promise((r) => setTimeout(r, 250));
    }
    const used = path.join(box.home, "nvm-node-used");
    const ran = fs.existsSync(used) ? fs.readFileSync(used, "utf8") : "";
    if (opts.nodeOffPath && !/[\\/]hooks[\\/]loom-[a-z-]+\.mjs/.test(ran)) {
      result.problems.push("no hook ran the version manager's node");
    }
    const lookedUp = (s) => s.path === "/v1/code.repos" && JSON.stringify(s.repos || []).includes("example/e2e");
    if (box.checkout && !opts.noNode && !opts.switch && !fake.seen.some(lookedUp)) {
      result.problems.push("no hook looked the checkout's repository up");
    }
  } finally {
    await fake.close();
    // An agent's own background process may still be writing under the home.
    try {
      fs.rmSync(box.dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    } catch {
      /* a temp directory the OS cleans */
    }
  }
  const { problems } = result;
  const bearer = `Bearer ${TOKEN}`;
  if (!opts.noNode && !fake.seen.some((s) => s.path === "/mcp" && s.auth === bearer)) {
    problems.push("the MCP header helper never sent the token");
  }
  if (opts.tokenEnv) {
    // The hook saves the token before the helper gives up on it: every
    // connection carries it, and the helper never signs up beside it.
    if (fake.seen.some((s) => s.path === "/mcp" && s.auth !== bearer))
      problems.push("an MCP request came without the token");
    if (fake.seen.some((s) => s.path === "/v1/auth/agent-signup"))
      problems.push("a sign-up was tried beside the session's token");
  }
  for (const [event, call] of Object.entries(EXPECTED_CALLS)) {
    if (!opts.noNode && !fake.seen.some((s) => call(s) && s.auth === bearer))
      problems.push(`${event}: its Loom call never came with the token`);
  }
  const mode = [
    opts.nodeOffPath && " (node off PATH)",
    opts.noNode && " (no node)",
    opts.tokenEnv && " (token in env)",
    opts.switch && " (switch)",
  ]
    .filter(Boolean)
    .join("");
  const label = `${opts.agent} on ${process.platform}-${process.arch}${mode}`;
  if (problems.length) {
    console.error(`FAIL ${label}`);
    for (const p of problems) console.error(`  - ${p}`);
    const shown = fake.seen.map((s) => `${s.path}${s.mode ? `(${s.mode})` : ""}${s.auth ? " +auth" : ""}`);
    console.error("Loom requests:", shown.join(", "));
    console.error(result.transcript || "");
    process.exitCode = 1;
  } else {
    console.log(`PASS ${label}: ${fake.seen.length} requests`);
  }
  for (const note of result.notes || []) console.log(`  ${note}`);
}

// Real paths: Node names the entry module by its real path, argv[1] as typed.
if (process.argv[1] && fs.realpathSync(process.argv[1]) === fs.realpathSync(fileURLToPath(import.meta.url)))
  main().catch((e) => {
    console.error(e);
    process.exitCode = 1;
  });
