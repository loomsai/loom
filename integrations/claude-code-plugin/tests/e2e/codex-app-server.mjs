#!/usr/bin/env node
// A client of `codex app-server`, the stdio protocol Codex's TUI runs on: the
// end-to-end session drives its turns after `/clear` with it, and
// bench/skill_eval.py runs a task's prompt with it as a person's session runs
// (`--codex-mode app-server`), where `codex exec` runs it headless.
//
//   node codex-app-server.mjs [--bin codex] [--cwd <dir>] [--sandbox read-only]
//     [--timeout-ms 600000] [-c key=value ...] < prompt
//
// Run directly, it starts one thread in --cwd, runs the prompt on standard
// input as one turn to its end, and prints every line the app-server wrote,
// its notifications included; `-c` passes a config override to Codex. Exit 1
// when a request failed or the server exited first. It trusts no hook: the
// plugin's hooks run only where the person trusted them in Codex.
import { spawn } from "node:child_process";
import fs from "node:fs";
import { pathToFileURL } from "node:url";

/** The JSON objects among an agent's output lines. */
export function jsonLines(text) {
  const out = [];
  for (const line of text.split("\n")) {
    if (!line.startsWith("{")) continue;
    try {
      out.push(JSON.parse(line));
    } catch {
      /* a log line that starts with a brace */
    }
  }
  return out;
}

/** `codex app-server` over stdio. `call` answers a request's result, `turn`
 *  runs one prompt of a thread to its end, `close` ends the server and
 *  answers what it printed. A request still waiting when the server exits
 *  fails. `config`: `-c` overrides, given before the subcommand. */
export function appServer(bin, { env, cwd, timeoutMs = 180000, config = [] }) {
  const args = [...config.flatMap((c) => ["-c", c]), "app-server"];
  const child = spawn(bin, args, { env, cwd, stdio: ["pipe", "pipe", "pipe"], windowsHide: true });
  // A request's id, or `turn:<thread id>` for the end of its running turn.
  const waiting = new Map();
  let next = 0;
  let out = "";
  let partial = "";
  const timer = setTimeout(() => child.kill("SIGKILL"), timeoutMs);
  const exited = new Promise((resolve) => {
    const stop = (error) => {
      clearTimeout(timer);
      for (const [, reject] of waiting.values()) reject(new Error(`the app-server exited: ${error?.message ?? ""}`));
      waiting.clear();
      resolve();
    };
    child.on("error", stop);
    child.on("close", () => stop());
  });
  // A write after the server exited: its requests fail as it exits.
  child.stdin.on("error", () => {});
  child.stderr.on("data", (d) => (out += d));
  child.stdout.on("data", (d) => {
    out += d;
    const lines = (partial + d).split("\n");
    partial = lines.pop();
    for (const m of jsonLines(lines.join("\n"))) {
      // A notification or a request of the server's, but for a turn's end, waits on nothing.
      const key = m.method === "turn/completed" ? `turn:${m.params?.threadId}` : m.method ? null : m.id;
      const [resolve, reject] = waiting.get(key) ?? [];
      waiting.delete(key);
      if (m.error) reject?.(new Error(JSON.stringify(m.error)));
      else resolve?.(m.result ?? m.params);
    }
  });
  const wait = (key) => new Promise((resolve, reject) => waiting.set(key, [resolve, reject]));
  const send = (message) => child.stdin.write(`${JSON.stringify(message)}\n`);
  const call = (method, params) => {
    const answer = wait(++next);
    send({ id: next, method, params });
    return answer;
  };
  return {
    call,
    /** Initializes the connection; with `trustHooks`, trusts every hook, as
     *  the person would in /hooks: no flag of the app-server skips hook trust. */
    async open({ trustHooks = false } = {}) {
      await call("initialize", { clientInfo: { name: "loom-e2e", version: "0" } });
      send({ method: "initialized" });
      if (!trustHooks) return;
      const { data } = await call("hooks/list", { cwds: [cwd] });
      const edits = data
        .flatMap((c) => c.hooks)
        .filter((h) => h.trustStatus !== "trusted")
        .map((h) => ({
          keyPath: `hooks.state.${JSON.stringify(h.key)}.trusted_hash`,
          value: h.currentHash,
          mergeStrategy: "replace",
        }));
      await call("config/batchWrite", { edits });
    },
    turn(threadId, text) {
      const done = wait(`turn:${threadId}`);
      return Promise.all([call("turn/start", { threadId, input: [{ type: "text", text, text_elements: [] }] }), done]);
    },
    async close() {
      child.stdin.end();
      await exited;
      return out;
    },
  };
}

function parseArgs(argv) {
  const opts = { bin: "codex", cwd: process.cwd(), sandbox: "read-only", timeoutMs: 600000, config: [] };
  for (let i = 0; i < argv.length; i += 2) {
    const [flag, value] = [argv[i], argv[i + 1]];
    if (value === undefined) throw new Error(`no value for ${flag}`);
    if (flag === "-c") opts.config.push(value);
    else if (flag === "--bin") opts.bin = value;
    else if (flag === "--cwd") opts.cwd = value;
    else if (flag === "--sandbox") opts.sandbox = value;
    else if (flag === "--timeout-ms") opts.timeoutMs = Number(value);
    else throw new Error(`unknown argument ${flag}`);
  }
  return opts;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const prompt = fs.readFileSync(0, "utf8");
  if (!prompt.trim()) throw new Error("no prompt on standard input");
  const server = appServer(opts.bin, {
    env: process.env,
    cwd: opts.cwd,
    timeoutMs: opts.timeoutMs,
    config: opts.config,
  });
  let failed = "";
  try {
    await server.open();
    const params = { cwd: opts.cwd, approvalPolicy: "never", sandbox: opts.sandbox };
    const { thread } = await server.call("thread/start", params);
    await server.turn(thread.id, prompt);
  } catch (e) {
    failed = e.message;
  }
  process.stdout.write(await server.close());
  if (failed) {
    process.stderr.write(`codex app-server: ${failed}\n`);
    process.exitCode = 1;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((e) => {
    process.stderr.write(`${e.message}\n`);
    process.exitCode = 1;
  });
}
