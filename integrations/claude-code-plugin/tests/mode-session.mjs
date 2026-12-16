// One scripted session through the hooks a plugin directory wires in
// hooks/hooks.json, the way Claude Code starts them (one `node <script>
// <Event>` per wired hook, the payload on stdin), against a stub Loom server
// that reports the checkout as indexed, as in no index, or as matching the
// index of another repository, and answers every other op with an empty
// result. No client, no model and no Loom server.
//
// The session: the MCP entry's headers helper, start, then for each prompt a
// whole-file read, a one-file grep, an edit, a test run and a stop, and the
// session's end. `runSession` returns the ops the stub received, each request
// with its body, and what the hooks printed for the first request: the
// SessionStart text and the prompt's additional context.
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { instructionBlock, promptsGetPointers } from "../lib/agent-instructions.mjs";
import { promptPointersSetting, repoIdentity } from "../lib/loom-client.mjs";
import { hostStarts } from "./hook-if.mjs";
import { hostEnv } from "./host-env.mjs";
import { switchesShown } from "./shown-notices.mjs";

const PLUGIN = fileURLToPath(new URL("..", import.meta.url));

const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev", jti: "dev-1" })}.sig`;
/** What the stub's token endpoint gives an agent for its workload token. */
export const AGENT_TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "agent", jti: "agent-1" })}.sig`;

// A flusher job, or a payload handed to the recording launcher.
const JOB_RE = /^loom-(?:flush|record-[A-Za-z]+|code-events-job)-\d+-\d+\.json$/;

/** The row the stub's code.repos lists for the repository example/app. */
export const LISTED = {
  repo: "example/app",
  repo_key: "github.com/example/app",
  org: "acme",
  namespace: "code-app",
  branch: "main",
  readable: true,
};

/** The stub server. Its code.repos lists `listed`, a row or null for none;
 *  its code.index_status names `indexed.head` as the indexed commit; its
 *  token endpoint gives an agent the session's token. */
async function stub(listed) {
  const indexed = { head: "" };
  const ops = [];
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (d) => (raw += d));
    req.on("end", () => {
      const op = (req.url || "").replace(/^\/v1\//, "");
      ops.push(op);
      requests.push({ op, raw, method: req.method, auth: req.headers.authorization || "" });
      let body = {};
      try {
        body = JSON.parse(raw || "{}");
      } catch {
        /* answered as an empty body */
      }
      let answer = {};
      if (op === "code.repos") {
        answer = { repos: listed ? [listed] : [] };
      } else if (op === "code.index_status") {
        answer = { repo: "example/app", git_head: indexed.head, branch: "main", path_prefixes: [], indexed_files: 2 };
      } else if (op === "run.begin") answer = { run_id: body.run_id };
      else if (op === "/oauth/token") answer = { access_token: AGENT_TOKEN, token_type: "Bearer", expires_in: 3600 };
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(answer));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    indexed,
    ops,
    requests,
    close: () => {
      server.closeAllConnections();
      server.close();
    },
  };
}

/** A checkout of `origin` set up for Loom: its instruction files hold the
 *  block, or there is none where its prompts get pointers (`pointers`). The
 *  home's config holds `offerState` as the repository's rules offer state. */
function sandbox(pointers, origin, offerState) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-mode-session-")));
  const home = path.join(dir, "home");
  const tmp = path.join(dir, "tmp");
  const cwd = path.join(dir, "work");
  for (const d of [path.join(home, ".loom"), tmp, path.join(cwd, "src"), path.join(cwd, "tests")]) {
    fs.mkdirSync(d, { recursive: true });
  }
  fs.writeFileSync(path.join(home, ".loom", "token"), TOKEN, { mode: 0o600 });
  // Without it, SessionStart's rules offer would start a background plan whose
  // `git ls-remote` reaches the origin's host, at a time no session waits for.
  const offers = { instructions_offer: { [repoIdentity(origin).id]: offerState } };
  fs.writeFileSync(path.join(home, ".loom", "config.json"), JSON.stringify(offers), { mode: 0o600 });
  switchesShown(home);
  // Longer than the shunt's whole-file cap, so the read asks the index for an outline.
  const body = Array.from({ length: 900 }, (_, i) => `def f${i}():\n    return ${i}\n`).join("");
  fs.writeFileSync(path.join(cwd, "src", "app.py"), body);
  fs.writeFileSync(path.join(cwd, "tests", "test_app.py"), "def test_f0():\n    assert True\n");
  for (const name of pointers ? [] : ["CLAUDE.md", "AGENTS.md"])
    fs.writeFileSync(path.join(cwd, name), `${instructionBlock()}\n`);
  const git = (...a) => execFileSync("git", a, { cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", origin);
  git("add", "-A");
  git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base");
  return { dir, home, tmp, cwd, transcript: path.join(dir, "session.jsonl") };
}

/** The hooks hooks.json wires for `event` whose matcher takes `tool` (at
 *  SessionStart, the start's source), and whose `if`, where one has it,
 *  takes the call's `input`. */
export function wired(manifest, event, tool, input) {
  return (manifest.hooks[event] || [])
    .filter((g) => !g.matcher || g.matcher === "*" || (tool && new RegExp(`^(?:${g.matcher})$`).test(tool)))
    .flatMap((g) => g.hooks)
    .filter((h) => hostStarts(h, tool, input));
}

// A Codex hook's command: `sh ".../bin/loom-node" ".../hooks/<script>" <Event> codex`.
const CODEX_COMMAND_RE = /hooks\/([\w-]+\.mjs)" (\w+) codex/;

/** Codex's hooks.json in the shape `wired` and `runHook` read: each command
 *  as the node argv it runs, `[<plugin>/hooks/<script>, <Event>, "codex"]`. */
export function codexManifest(manifest) {
  const hooks = {};
  for (const [event, groups] of Object.entries(manifest.hooks)) {
    hooks[event] = groups.map((g) => ({
      ...g,
      hooks: g.hooks.map((h) => {
        const [, script, named] = CODEX_COMMAND_RE.exec(h.command);
        return { ...h, args: [`\${CLAUDE_PLUGIN_ROOT}/hooks/${script}`, named, "codex"] };
      }),
    }));
  }
  return { hooks };
}

export function runHook(hook, plugin, env, cwd, stdin) {
  return new Promise((resolve) => {
    const argv = hook.args.map((a) => a.replace("${CLAUDE_PLUGIN_ROOT}", plugin));
    const child = spawn(process.execPath, argv, { env, cwd, stdio: ["pipe", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) => resolve({ script: path.basename(argv[0], ".mjs"), code, stdout, stderr }));
    child.stdin.on("error", () => {});
    child.stdin.end(stdin);
  });
}

/** Every detached job is done and the stub has heard nothing for half a second. */
async function settled(box, server, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  let seen = -1;
  let quietSince = 0;
  for (;;) {
    const jobs = fs.readdirSync(box.tmp).filter((name) => JOB_RE.test(name));
    const quiet = jobs.length === 0 && server.ops.length === seen;
    seen = server.ops.length;
    if (!quiet) quietSince = 0;
    else if (!quietSince) quietSince = Date.now();
    if (quietSince && Date.now() - quietSince >= 500) return;
    if (Date.now() > deadline) throw new Error(`the session did not settle: ${JSON.stringify(jobs)}`);
    await delay(25);
  }
}

/** Make `dir` and every directory under it writable, so the box can be removed: a
 *  seed may leave a directory the hooks cannot write to. A walk, not a recursive
 *  readdir, which Node 18 cannot give with each entry's directory. */
function unseal(dir) {
  fs.chmodSync(dir, 0o700);
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory()) unseal(path.join(dir, entry.name));
  }
}

/**
 * Run the scripted session with an owned endpoint unless `owned` is false.
 * `mode` is the endpoint's `mode` (unset when undefined); `pointers` is the
 * `prompt_pack` option, `auto`, `on` or `off` (unset when undefined, which
 * reads as `auto`); `indexed` false runs it in a checkout no index holds;
 * `origin` is the checkout's origin remote and `listed` the row the server's
 * code.repos lists, which together make the index the checkout's own
 * repository's (`own`, the default) or another's; `plugin` is the plugin
 * directory, this checkout's by default; `offerState` is the repository's
 * rules offer state, off by default (no session starts its refresh); `codex`
 * runs the Codex plugin's hooks as its hooks.json wires them
 * (`codexManifest`) instead; `helper` false starts no MCP headers helper;
 * `prompt` is the session's one prompt, `prompts` its prompts where it has
 * more, each with its own tool calls, reply and stop; `writer` "first" or
 * "last" runs the Codex switch writer (loom-session-switch) before or after
 * the prompt's other hooks, instead of beside them; `transcript` false names
 * no transcript, so the hooks read the turn journal; `seed({home, tmp, sid})`
 * runs before the first hook, to set up the session's client state.
 * Resolves to {ops, requests, rounds, startText, promptContext,
 * promptContexts, outputs}: the distinct ops the stub received, sorted,
 * without the health probe; every request as {op, raw, method, auth}, its
 * body as sent; the requests of each prompt, from the prompt to its settled
 * stop; the SessionStart text; the first prompt's additional context, and
 * each prompt's; and the scripts that printed, per event.
 */
export async function runSession({
  mode,
  pointers,
  owned = true,
  indexed = true,
  origin = "https://github.com/example/app.git",
  listed = LISTED,
  own = true,
  plugin = PLUGIN,
  offerState = { off: true },
  env: extra = {},
  codex = false,
  helper = true,
  prompt = "Fix f1 in src/app.py so it returns its index plus one. Keep the public behaviour.",
  prompts = [prompt],
  writer,
  transcript = true,
  seed = () => {},
} = {}) {
  if (codex) plugin = path.join(PLUGIN, "..", "codex-plugin");
  const read = JSON.parse(fs.readFileSync(path.join(plugin, "hooks", "hooks.json"), "utf8"));
  const manifest = codex ? codexManifest(read) : read;
  const server = await stub(indexed ? listed : null);
  // What setup leaves for the setting in this checkout.
  const setting = promptPointersSetting({ CLAUDE_PLUGIN_OPTION_PROMPT_PACK: pointers });
  const box = sandbox(promptsGetPointers(setting, { indexed, own }), origin, offerState);
  // The index holds the checkout's commit, so the code hook answers its files.
  server.indexed.head = execFileSync("git", ["rev-parse", "HEAD"], { cwd: box.cwd }).toString().trim();
  const sid = `mode-${process.pid}-${Date.now()}`;
  seed({ home: box.home, tmp: box.tmp, sid });
  const endpoint = new URL(`${server.url}/mcp?toolset=coding&schema_profile=plugin`);
  if (mode !== undefined) endpoint.searchParams.set("mode", mode);
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: box.home,
    TMPDIR: box.tmp,
    LOOM_BASE_URL: server.url,
    ...(owned ? { CLAUDE_PLUGIN_ROOT: plugin, CLAUDE_PLUGIN_OPTION_SERVER_URL: endpoint.href } : {}),
    LOOM_AUTO_SIGNUP: "off",
    ...(pointers === undefined ? {} : { CLAUDE_PLUGIN_OPTION_PROMPT_PACK: pointers }),
    ...extra,
  });
  const outputs = [];
  let n = 0;
  const line = (obj) =>
    fs.appendFileSync(
      box.transcript,
      JSON.stringify({ uuid: `u${n++}`, timestamp: new Date().toISOString(), sessionId: sid, ...obj }) + "\n",
    );
  const fire = async (event, payload = {}, tool = "") => {
    const stdin = JSON.stringify({
      hook_event_name: event,
      session_id: sid,
      ...(transcript ? { transcript_path: box.transcript } : {}),
      cwd: box.cwd,
      ...payload,
    });
    const hooks = wired(manifest, event, event === "SessionStart" ? payload.source : tool, payload.tool_input);
    const isWriter = (h) => h.args[0].endsWith("/loom-session-switch.mjs");
    const order =
      event === "UserPromptSubmit" && writer ? [hooks.filter(isWriter), hooks.filter((h) => !isWriter(h))] : [hooks];
    if (writer === "last") order.reverse();
    const done = [];
    for (const group of order)
      done.push(...(await Promise.all(group.map((h) => runHook(h, plugin, env, box.cwd, stdin)))));
    for (const d of done) {
      if (d.code !== 0 || d.stderr.trim()) throw new Error(`${d.script} ${event}: exit ${d.code} ${d.stderr}`);
      if (d.stdout.trim()) outputs.push({ event, tool, script: d.script, stdout: d.stdout });
    }
    return done;
  };
  const call = async (i, tool, input, response, act = () => {}) => {
    line({
      type: "assistant",
      message: {
        id: `msg_${i}`,
        model: "claude-test",
        role: "assistant",
        content: [{ type: "tool_use", id: `toolu_${i}`, name: tool, input }],
        usage: { input_tokens: 900, output_tokens: 120, cache_read_input_tokens: 17000 },
      },
    });
    await fire("PreToolUse", { tool_name: tool, tool_input: input }, tool);
    act();
    line({
      type: "user",
      message: { role: "user", content: [{ type: "tool_result", tool_use_id: `toolu_${i}`, content: "ok" }] },
    });
    await fire("PostToolUse", { tool_name: tool, tool_input: input, tool_response: response }, tool);
  };

  try {
    const connected =
      owned && helper
        ? new Promise((resolve, reject) => {
            const headers = spawn(process.execPath, [path.join(plugin, "bin", "loom-mcp-headers.mjs")], {
              env: { ...env, CLAUDE_CODE_MCP_SERVER_URL: endpoint.href },
              cwd: plugin,
              stdio: "ignore",
            });
            headers.once("error", reject);
            headers.once("close", (code) => {
              if (code === 0) resolve();
              else reject(new Error(`loom-mcp-headers.mjs: exit ${code}`));
            });
          })
        : Promise.resolve();
    const [start] = await Promise.all([fire("SessionStart", { source: "startup" }), connected]);
    const file = path.join(box.cwd, "src", "app.py");
    const contextOf = (done) =>
      done
        .map((d) => {
          try {
            return JSON.parse(d.stdout).hookSpecificOutput.additionalContext || "";
          } catch {
            return "";
          }
        })
        .join("");
    const promptContexts = [];
    const rounds = [];
    for (const [r, text] of prompts.entries()) {
      const from = server.requests.length;
      promptContexts.push(contextOf(await fire("UserPromptSubmit", { prompt: text })));
      line({ type: "user", message: { role: "user", content: text } });
      const id = (i) => r * 4 + i;
      await call(id(0), "Read", { file_path: file }, { type: "text", file: { filePath: file, content: "def f0():" } });
      await call(id(1), "Grep", { pattern: "f1", path: file, output_mode: "content" }, { content: "def f1():" });
      await call(
        id(2),
        "Edit",
        { file_path: file, old_string: "    return 1\n", new_string: "    return 1 + 1\n" },
        { filePath: file, structuredPatch: [] },
        () => fs.writeFileSync(file, fs.readFileSync(file, "utf8").replace("    return 1\n", "    return 1 + 1\n")),
      );
      await call(
        id(3),
        "Bash",
        { command: "python3 -m pytest tests/test_app.py -q", description: "run the tests" },
        { stdout: "1 passed in 0.01s\n", stderr: "", interrupted: false },
      );
      const reply = r ? `Reply ${r + 1}: done.` : "f1 now returns its index plus one, and the tests pass.";
      line({
        type: "assistant",
        message: {
          id: `msg_done_${r}`,
          model: "claude-test",
          role: "assistant",
          content: [{ type: "text", text: reply }],
          usage: { input_tokens: 950, output_tokens: 60, cache_read_input_tokens: 17500 },
        },
      });
      await fire("Stop", { stop_hook_active: false, last_assistant_message: reply });
      // Let the detached prompt and recording jobs finish before the next prompt or the run's close.
      await settled(box, server);
      rounds.push(server.requests.slice(from).filter((q) => q.op !== "health"));
    }
    await fire("SessionEnd", { reason: "exit" });
    await settled(box, server);
    return {
      // A bug report's reads of the command conventions row and of the command
      // cost row are left out of `ops`: they are not sent on Windows
      // (plugin-modes.test.mjs counts them from `requests`, and
      // command-flags.test.mjs and command-cost.test.mjs hold them).
      ops: [...new Set(server.requests.filter((r) => !/\/command-(?:flags|cost)\//.test(r.raw)).map((r) => r.op))]
        .filter((op) => op !== "health")
        .sort(),
      requests: server.requests.filter((r) => r.op !== "health"),
      rounds,
      startText: start.map((d) => d.stdout).join(""),
      promptContext: promptContexts[0],
      promptContexts,
      outputs,
    };
  } finally {
    server.close();
    unseal(box.dir);
    fs.rmSync(box.dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  }
}
