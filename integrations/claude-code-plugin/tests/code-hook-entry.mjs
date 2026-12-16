// Helpers for the adapter tests: payload fixtures in each client's shape;
// each client's tool list, and for Gemini CLI and OpenCode a refusal as their
// model got it, recorded from live sessions (the checkout is `{cwd}`, the
// client's home `{home}`, and an OpenCode event's `info` keeps its name, id
// and options); the code hook's entry run as its client starts it, either
// from the plugin or from a temp copy with some of its modules replaced (a
// crash or a stall injected); and a throwaway indexed checkout with a stub
// server for the entry, or OpenCode's plugin, to judge real calls in.
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { hostEnv } from "./host-env.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";

export const PLUGIN = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const FIXTURES = path.join(PLUGIN, "tests", "fixtures");

/** The fixture `name` of `client`, its `{cwd}` placeholders set to `cwd`. */
export function payload(client, name, cwd) {
  const text = fs.readFileSync(path.join(FIXTURES, "hook-payloads", client, `${name}.json`), "utf8");
  return JSON.parse(text.replaceAll("{cwd}", cwd.replace(/\\/g, "/")));
}

const clientFixture = (client, name) =>
  JSON.parse(fs.readFileSync(path.join(FIXTURES, "hook-clients", client, `${name}.json`), "utf8"));

/** The tools `client`'s model sees, Loom's MCP tools among them
 *  (tests/fixtures/hook-clients/<client>/tools.json). */
export function clientTools(client) {
  return clientFixture(client, "tools").tools;
}

/** What `client`'s model got for a call the code hook refused, as recorded. */
export function clientRefusal(client) {
  return clientFixture(client, "refusal").model_sees;
}

/** What `client`'s model got of shell commands whose output it cut, as recorded. */
export function clientShellOutputs(client) {
  return clientFixture(client, "shell-output").outputs;
}

/** A temp copy of the plugin's entry, its OpenCode module and its library,
 *  with each file `replaced` names (relative to the plugin, as
 *  `lib/code-policy.mjs`) holding the text given. Returns the copy's entry
 *  and OpenCode module paths; `cleanup` removes the copy. */
export function pluginCopy(replaced = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-"));
  fs.mkdirSync(path.join(root, "hooks"));
  fs.copyFileSync(path.join(PLUGIN, "hooks", "loom-code-shunt.mjs"), path.join(root, "hooks", "loom-code-shunt.mjs"));
  for (const dir of ["lib", "opencode"]) fs.cpSync(path.join(PLUGIN, dir), path.join(root, dir), { recursive: true });
  for (const [rel, text] of Object.entries(replaced)) fs.writeFileSync(path.join(root, rel), text);
  return {
    entry: path.join(root, "hooks", "loom-code-shunt.mjs"),
    opencode: path.join(root, "opencode", "plugin.mjs"),
    cleanup: () => fs.rmSync(root, { recursive: true }),
  };
}

/** 900 one-line functions: a file the hook answers instead of reading whole. */
const BIG = Array.from({ length: 900 }, (_, i) => `int f${i}() { return ${i}; }`).join("\n") + "\n";

/** A throwaway git checkout with src/a.cpp (BIG) and src/a.h in one commit: {dir, head}. */
export function checkout() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-repo-")));
  fs.mkdirSync(path.join(dir, "src"));
  fs.writeFileSync(path.join(dir, "src", "a.cpp"), BIG);
  fs.writeFileSync(path.join(dir, "src", "a.h"), "bool renameTempPartAndAdd(\n");
  const git = (...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir, stdio: "pipe" })
      .toString()
      .trim();
  git("init", "-q");
  git("add", ".");
  git("commit", "-qm", "c");
  return { dir, head: git("rev-parse", "HEAD") };
}

/** A local server that answers each request path with `answers[path]` ({}
 *  for any other) and keeps every request in `seen` as {url, headers, body},
 *  a form's body (the agent token exchange's) as its fields. */
export async function stub(answers) {
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const form = req.headers["content-type"] === "application/x-www-form-urlencoded";
      const body = !raw ? {} : form ? Object.fromEntries(new URLSearchParams(raw)) : JSON.parse(raw);
      seen.push({ url: req.url, headers: req.headers, body });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(answers[req.url] || {}));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { url: `http://127.0.0.1:${server.address().port}`, seen, close: () => server.close() };
}

/** The index's outline of src/a.cpp at commit `head`, as code.outline answers it. */
export const outlineAt = (head) => ({
  entries: [{ kind: "function", qualified_name: "f0", signature: "int f0()", start_line: 1, end_line: 1 }],
  total: 1,
  returned: 1,
  elided: 0,
  as_of: { commit: head },
});

/** A policy that answers every call at once with a refusal naming it. */
export const DENYING_POLICY =
  "export async function judge(call) {\n" +
  "  return { action: 'deny', text: `judged ${call.client} ${call.kind}`, events: [], scope: {} };\n" +
  "}\n";

/** A module that never finishes: it keeps the process alive and never settles. */
export const STALLING_MODULE =
  "setInterval(() => {}, 1000);\n" + "export async function judge() {\n" + "  await new Promise(() => {});\n" + "}\n";

/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

/** Run `entry` with `args` after the script, `input` (an object, sent as
 *  JSON, or text) on stdin. Resolves to {status, stdout, stderr, ms}.
 *  `closeStdout` closes the hook's stdout before it can write. */
export function runEntry(entry, args, input, { env = {}, closeStdout = false } = {}) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-home-"));
  const started = Date.now();
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [entry, ...args], {
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: home,
        TMPDIR: home,
        LOOM_BASE_URL: "http://127.0.0.1:9",
        LOOM_API_KEY: TOKEN,
        LOOM_SHUNT_REPORT: "off",
        ...env,
      }),
      stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    if (closeStdout) child.stdout.destroy();
    else child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (status) => {
      fs.rmSync(home, { recursive: true, force: true });
      resolve({ status, stdout, stderr, ms: Date.now() - started });
    });
    child.stdin.on("error", () => {});
    child.stdin.end(typeof input === "string" ? input : JSON.stringify(input));
  });
}

/**
 * A throwaway git checkout (src/a.cpp of 900 lines, src/a.h), its repository
 * entry seeded in a fresh TMPDIR (`tmp`) as indexed at HEAD (namespace
 * code-x), and a stub server that answers each path's `answers[path](head)`.
 * The server reads as one without code.hook_events until `takeEvents()`, so
 * the spool keeps every event. `run(args, input, env)` runs `entry` (the
 * plugin's by default) there, `env` added to its environment; `spooled()` the
 * spool lines ({client, session_id, hook_version, ev}); `url` the server's,
 * `seen` the requests it got.
 */
export async function indexedSession(answers, { entry = path.join(PLUGIN, "hooks", "loom-code-shunt.mjs") } = {}) {
  const { dir, head } = checkout();
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-tmp-")));
  const server = await stub(Object.fromEntries(Object.entries(answers).map(([url, at]) => [url, at(head)])));
  const { url } = server;
  seedCache(dir, tmp, {
    ts: Date.now(),
    indexed: true,
    org: "o",
    namespace: "code-x",
    repo: "x/y",
    prefixes: [],
    asOf: head,
  });
  placeCache(tmp, url, TOKEN);
  const n1 = tmpStatePath("code-events-n1", url, { tmp });
  writeJsonFile(n1, { ts: Date.now() });
  const env = { HOME: tmp, TMPDIR: tmp, LOOM_BASE_URL: url, LOOM_SHUNT_REPORT: "on" };
  return {
    dir,
    head,
    tmp,
    url,
    seen: server.seen,
    run: (args, input, extra = {}) => runEntry(entry, args, input, { env: { ...env, ...extra } }),
    spooled: () =>
      fs
        .readdirSync(tmp)
        .filter((n) => /^loom-code-events-[0-9a-f]{12}\.events\.jsonl$/.test(n))
        .flatMap((n) => fs.readFileSync(path.join(tmp, n), "utf8").split("\n").filter(Boolean))
        .map((line) => JSON.parse(line)),
    takeEvents: () => fs.rmSync(n1),
    close: () => {
      server.close();
      fs.rmSync(dir, { recursive: true, force: true });
      fs.rmSync(tmp, { recursive: true, force: true });
    },
  };
}

/** The requests for `url` that `session.seen` holds, once there is one (up to 10 s). */
export async function posted(session, url) {
  const of = () => session.seen.filter((s) => s.url === url);
  for (let i = 0; i < 100 && !of().length; i++) await new Promise((r) => setTimeout(r, 100));
  return of();
}
