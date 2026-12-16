#!/usr/bin/env node
// The leak canary's session: one coding session of a plugin, played the way
// its host starts the hooks (the plugin's hooks/hooks.json: every hook an
// event takes, all at once, the same stdin to each), with the transcript
// rows the host writes, against a recorder that logs every request and
// forwards it to a real Loom server. The session says something on the
// record, goes off the record, does what could leak (a prompt, the agent's
// Loom tool calls, a code search, a compaction, a reply), comes back on, says
// something else and ends. tests/integration/test_off_record_canary.py runs
// it and looks for the off sentinel in every ClickHouse table.
//
//   node off-record-canary.mjs --plugin claude-code|codex --server <url>
//     --org <org> --namespace <ns> --sentinels <ON_A>,<OFF>,<ON_B> --report <file>
//
// LOOM_API_KEY holds the token. The report is {session_id, off_ms, on_ms,
// requests: [{at_ms, method, path, body}], holds: [{tool, answer}]}: the off
// window is [off_ms, on_ms), and `holds` is each answer to the agent's Loom
// tool calls. It is written once the session has drained: no job file left
// in its temp directory in two looks a second apart, no request in flight,
// then six seconds more, a bound past any fire-and-forget post
// (LOOM_HOOK_TIMEOUT_MS=5000).
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { hostEnv } from "../host-env.mjs";
import { codexManifest, runHook, wired } from "../mode-session.mjs";

const CC = fileURLToPath(new URL("../..", import.meta.url));
const CX = path.join(CC, "..", "codex-plugin");
const ORIGIN = "https://github.com/loom-canary/app.git";
// A flusher job, or a payload handed to the recording launcher.
const JOB_RE = /^loom-(?:record-\w+|flush)-\d+-\d+\.json$/;

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 2) {
    const key = /^--([a-z]+)$/.exec(argv[i])?.[1];
    if (!key || argv[i + 1] === undefined) throw new Error(`bad argument ${argv[i]}`);
    out[key] = argv[i + 1];
  }
  const [onA, off, onB] = String(out.sentinels || "").split(",");
  if (
    !["claude-code", "codex"].includes(out.plugin) ||
    !out.server ||
    !out.org ||
    !out.namespace ||
    !onB ||
    !out.report
  )
    throw new Error(
      "usage: off-record-canary.mjs --plugin claude-code|codex --server <url> --org <org> --namespace <ns> --sentinels <ON_A>,<OFF>,<ON_B> --report <file>",
    );
  return { ...out, onA, off, onB };
}

/** Logs each request as it arrives and forwards it to `target` unchanged. */
async function recorder(target) {
  const requests = [];
  let inFlight = 0;
  const server = http.createServer((req, res) => {
    inFlight += 1;
    const entry = { at_ms: Date.now(), method: req.method, path: req.url, body: "" };
    requests.push(entry);
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", async () => {
      const body = Buffer.concat(chunks);
      entry.body = body.toString("utf8");
      const headers = { ...req.headers };
      for (const h of ["host", "connection", "content-length", "transfer-encoding", "keep-alive"]) delete headers[h];
      try {
        const r = await fetch(new URL(req.url, target), {
          method: req.method,
          headers,
          body: ["GET", "HEAD"].includes(req.method) ? undefined : body,
        });
        const answer = Buffer.from(await r.arrayBuffer());
        res.writeHead(r.status, { "content-type": r.headers.get("content-type") || "application/json" });
        res.end(answer);
      } catch {
        res.writeHead(502);
        res.end();
      } finally {
        inFlight -= 1;
      }
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    requests,
    busy: () => inFlight > 0,
    close: () => {
      server.closeAllConnections();
      server.close();
    },
  };
}

/** A home, a temp directory and a checkout of a repository no server indexes. */
function sandbox() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-canary-")));
  const box = { dir, home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of [path.join(box.home, ".loom"), box.tmp, path.join(box.cwd, "src")])
    fs.mkdirSync(d, { recursive: true });
  fs.writeFileSync(path.join(box.cwd, "src", "app.py"), "def f1():\n    return 1\n\ndef f2():\n    return 2\n");
  const git = (...a) => execFileSync("git", a, { cwd: box.cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", ORIGIN);
  git("add", "-A");
  git("-c", "user.name=canary", "-c", "user.email=canary@example.com", "commit", "-q", "-m", "base");
  return { ...box, transcript: path.join(dir, "session.jsonl") };
}

/** No job file in two looks a second apart and nothing in flight, then six seconds more. */
async function drained(box, rec, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  const idle = () => !rec.busy() && !fs.readdirSync(box.tmp).some((n) => JOB_RE.test(n));
  for (;;) {
    if (idle()) {
      await delay(1000);
      if (idle()) break;
    }
    if (Date.now() > deadline) throw new Error(`the session did not drain: ${fs.readdirSync(box.tmp)}`);
    await delay(200);
  }
  await delay(6000);
}

/** The host's transcript rows: Claude Code's, or Codex's rollout items. */
function rows(cx, sid) {
  const at = () => new Date().toISOString();
  let n = 0;
  if (cx) {
    const item = (payload) => ({ timestamp: at(), type: "response_item", payload });
    const text = (role, t) =>
      item({ type: "message", role, content: [{ type: `${role === "user" ? "input" : "output"}_text`, text: t }] });
    return {
      head: () => [{ timestamp: at(), type: "session_meta", payload: { id: sid, cwd: "" } }],
      user: (t) => [text("user", t)],
      reply: (t) => [text("assistant", t)],
      call: (tool, input) => [
        item({ type: "function_call", name: tool, arguments: JSON.stringify(input), call_id: `call_${n++}` }),
      ],
      result: (out) => [item({ type: "function_call_output", call_id: `call_${n - 1}`, output: out })],
      summary: (t) => [{ timestamp: at(), type: "compacted", payload: { message: t } }],
    };
  }
  const row = (type, message, extra = {}) => ({
    uuid: randomUUID(),
    timestamp: at(),
    sessionId: sid,
    type,
    message,
    ...extra,
  });
  return {
    head: () => [],
    user: (t) => [row("user", { role: "user", content: t })],
    reply: (t) => [
      row("assistant", {
        id: `msg_${n++}`,
        model: "claude-canary",
        role: "assistant",
        content: [{ type: "text", text: t }],
        usage: { input_tokens: 10, output_tokens: 5 },
      }),
    ],
    call: (tool, input) => [
      row("assistant", {
        id: `msg_${n++}`,
        model: "claude-canary",
        role: "assistant",
        content: [{ type: "tool_use", id: `toolu_${n}`, name: tool, input }],
        usage: { input_tokens: 10, output_tokens: 5 },
      }),
    ],
    result: (out) => [
      row("user", { role: "user", content: [{ type: "tool_result", tool_use_id: `toolu_${n}`, content: out }] }),
    ],
    summary: (t) => [row("user", { role: "user", content: t }, { isCompactSummary: true })],
  };
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const cx = opts.plugin === "codex";
  const plugin = cx ? CX : CC;
  const read = JSON.parse(fs.readFileSync(path.join(plugin, "hooks", "hooks.json"), "utf8"));
  const manifest = cx ? codexManifest(read) : read;
  const token = process.env.LOOM_API_KEY || "";
  const rec = await recorder(opts.server);
  const box = sandbox();
  const sid = `canary-${opts.plugin}-${randomUUID()}`;
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    LOOM_BASE_URL: rec.url,
    LOOM_API_KEY: token,
    LOOM_ORG: opts.org,
    LOOM_NAMESPACE: opts.namespace,
    LOOM_AUTO_SIGNUP: "off",
    LOOM_HOOK_TIMEOUT_MS: "5000",
    LOOM_CONV_SETTLE_MS: "0",
    ...(cx
      ? {}
      : {
          CLAUDE_PLUGIN_ROOT: plugin,
          CLAUDE_PLUGIN_OPTION_SERVER_URL: `${rec.url}/mcp?toolset=coding&schema_profile=plugin`,
        }),
  });
  const shape = rows(cx, sid);
  const write = (list) => {
    for (const r of list) fs.appendFileSync(box.transcript, `${JSON.stringify(r)}\n`);
  };
  const fire = async (event, payload = {}, tool = "") => {
    const stdin = JSON.stringify({
      hook_event_name: event,
      session_id: sid,
      transcript_path: box.transcript,
      cwd: box.cwd,
      ...payload,
    });
    const matched = event === "SessionStart" ? payload.source : event === "PreCompact" ? payload.trigger : tool;
    const hooks = wired(manifest, event, matched, payload.tool_input);
    const done = await Promise.all(hooks.map((h) => runHook(h, plugin, env, box.cwd, stdin)));
    for (const d of done) {
      if (d.code !== 0 || d.stderr.trim()) throw new Error(`${d.script} ${event}: exit ${d.code} ${d.stderr}`);
    }
    return { hooks, done };
  };
  // Claude Code writes no row for a prompt its hook blocked; Codex cannot block one.
  const prompt = async (text) => {
    const { done } = await fire("UserPromptSubmit", { prompt: text });
    const blocked = done.some((d) => d.stdout.includes('"decision":"block"'));
    if (!blocked) write(shape.user(text));
    return done;
  };
  const turn = async (text, reply) => {
    await prompt(text);
    write(shape.reply(reply));
    await fire("Stop", { stop_hook_active: false, last_assistant_message: reply });
  };
  const call = async (tool, input, output) => {
    write(shape.call(tool, input));
    const pre = await fire("PreToolUse", { tool_name: tool, tool_input: input }, tool);
    write(shape.result(output));
    await fire("PostToolUse", { tool_name: tool, tool_input: input, tool_response: output }, tool);
    return pre;
  };
  const holds = [];
  /** An agent's Loom tool call: a hook's deny holds it; else the host sends it. */
  const loomTool = async (tool, op, body) => {
    const { done } = await fire("PreToolUse", { tool_name: tool, tool_input: body }, tool);
    const answers = done.map((d) => d.stdout.trim()).filter(Boolean);
    const denied = answers.find((a) => a.includes('"permissionDecision":"deny"'));
    holds.push({ tool, answer: denied ? JSON.parse(denied) : null });
    if (denied) return;
    const sent = await fetch(`${rec.url}/v1/${op}`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
      body: JSON.stringify({ org: opts.org, namespace: opts.namespace, ...body }),
    });
    // A refused call would write nothing for the table scan to find.
    if (!sent.ok) throw new Error(`${op} the hold let through answered ${sent.status}: ${await sent.text()}`);
  };
  const mcp = cx ? "mcp__loom__" : "mcp__plugin_clickhouse-loom_loom__";

  let offMs = 0;
  let onMs = 0;
  try {
    write(shape.head());
    await fire("SessionStart", { source: "startup" });
    await turn(`fix f1 ${opts.onA}`, `done ${opts.onA}`);
    // Nothing of the first turn may still be on its way when the off window opens.
    await drained(box, rec);

    offMs = Date.now();
    await prompt("loom: off-record");
    await prompt(`${opts.off} find the deploy key`);
    // memory.set needs an agent: the plugin's own label, as the MCP tool's call carries.
    const agent = cx ? "codex" : "claude-code";
    await loomTool(`${mcp}loom_memory_set`, "memory.set", { agent, memory_key: "canary_note", value: opts.off });
    await loomTool(`${mcp}loom_search`, "search.query", { query: opts.off });
    const found = `src/app.py:1:def ${opts.off}():`;
    if (cx) {
      await call("shell", { command: ["bash", "-lc", `grep -rn ${opts.off} src`] }, found);
    } else {
      await call("Grep", { pattern: `def ${opts.off}`, path: "." }, found);
      await call("Bash", { command: `gh issue list --search ${opts.off}` }, `1 issue: ${opts.off}`);
    }
    await fire("PreCompact", { trigger: "auto" });
    write(shape.reply(`found ${opts.off}`));
    await fire("Stop", { stop_hook_active: false, last_assistant_message: `found ${opts.off}` });

    onMs = Date.now();
    await prompt("loom: on-record");
    await turn(`fix f2 ${opts.onB}`, `done ${opts.onB}`);
    await fire("PreCompact", { trigger: "auto" });
    write(shape.summary(`The session searched for ${opts.off}, then fixed f2 (${opts.onB}).`));
    await fire("SessionStart", { source: "compact" });
    await fire("Stop", { stop_hook_active: false, last_assistant_message: `done ${opts.onB}` });
    await fire("SessionEnd", { reason: "exit" });
    await drained(box, rec);
  } finally {
    rec.close();
    fs.writeFileSync(
      opts.report,
      JSON.stringify({ session_id: sid, off_ms: offMs, on_ms: onMs, requests: rec.requests, holds }),
    );
    fs.rmSync(box.dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }
}

main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
