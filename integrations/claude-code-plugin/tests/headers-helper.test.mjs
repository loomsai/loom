// The plugin's MCP block authenticates from the places its hooks do that
// reach the helper. The helper is run the way Claude Code runs it — as a
// process, stdout is one JSON object — under each token source and under none.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
process.env.LOOM_HOOK_NO_MAIN = "1";
import {
  checkoutScope,
  connectionHeaders,
  connectionScope,
  connectionToken,
  conversationHeader,
  headersFor,
  helperProject,
  hookToken,
  loadingHeader,
  repoDir,
  runHeader,
} from "../bin/loom-mcp-headers.mjs";
import { instructionBlock } from "../lib/agent-instructions.mjs";
import { projectReceiptKey, publishProject, sessionProject } from "../lib/mcp-project.mjs";
import { projectContextOn, repoContextOn, sessionContextOn } from "../lib/plugin-options.mjs";
import { loomConfigPath, repoIdentity, resolveServerUrl } from "../lib/loom-client.mjs";
import { cachePathFor, headerCarries, scopeHeader, writeCache } from "../lib/repo-scope.mjs";
import { execSync } from "node:child_process";
import { hostEnv, withTmpdir } from "./host-env.mjs";

const HELPER = fileURLToPath(new URL("../bin/loom-mcp-headers.mjs", import.meta.url));
// The Codex plugin's copy, whose plugin-defaults.json makes its entry the fixed one.
const CODEX_HELPER = fileURLToPath(new URL("../../codex-plugin/bin/loom-mcp-headers.mjs", import.meta.url));

// Hermetic: every test gets its own TMPDIR (which holds the repository
// cache), HOME and working directory, never the machine's or another
// test's, where a live session may have cached a code scope for the
// checkout the tests run from. The helper runs outside any checkout unless
// a test hands it one.
function sandbox() {
  const mk = (p) => fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), p)));
  return { tmp: mk("loom-headers-tmp-"), home: mk("loom-headers-home-"), cwd: mk("loom-headers-cwd-") };
}

// A helper that waits for a session context can take Node's start, three
// process queries of up to 1 s each (WMI on Windows) and the 1.5 s context wait.
const CONTEXT_WAIT_TIMEOUT_MS = 15000;

function run(env, box = sandbox(), { timeout = 5000, helper = HELPER } = {}) {
  const out = execFileSync(process.execPath, [helper], {
    encoding: "utf8",
    env: hostEnv({ PATH: process.env.PATH, HOME: box.home, TMPDIR: box.tmp, LOOM_MCP_HOOK_WAIT_MS: "0", ...env }),
    cwd: box.cwd,
    timeout,
  });
  const client = helper === CODEX_HELPER ? "codex" : "claude-code";
  return { ...box, out, parsed: withoutCallHeaders(JSON.parse(out), client) };
}

// Every answer declares the agent's tool calls and the entry's client; the tests compare the rest.
function withoutCallHeaders(parsed, client = "claude-code") {
  const { "X-Loom-Call-Origin": origin, "X-Loom-Caller-Type": caller, "X-Loom-Client": named, ...rest } = parsed;
  assert.deepEqual([origin, caller, named], ["tool", "agent", client]);
  return rest;
}

// The client the entry names on every connection.
const CLIENT = { "X-Loom-Client": "claude-code" };

test("headersFor: a bearer for a token, none without, and the entry's client either way", () => {
  assert.deepEqual(headersFor("abc"), { Authorization: "Bearer abc", ...CLIENT });
  assert.deepEqual(headersFor("  abc "), { Authorization: "Bearer abc", ...CLIENT });
  assert.deepEqual(headersFor(""), CLIENT);
  assert.deepEqual(headersFor("   "), CLIENT);
  assert.deepEqual(headersFor(undefined), CLIENT);
  assert.deepEqual(headersFor("", null, null, { fixed: true }), { "X-Loom-Client": "codex" });
});

test("LOOM_API_KEY wins", () => {
  const { parsed } = run({ LOOM_API_KEY: "env.tok" });
  assert.deepEqual(parsed, { Authorization: "Bearer env.tok" });
});

test("~/.loom/config.json token when the env var is unset", () => {
  const box = sandbox();
  fs.mkdirSync(path.join(box.home, ".loom"));
  fs.writeFileSync(path.join(box.home, ".loom", "config.json"), JSON.stringify({ token: "cfg.tok", url: "https://x" }));
  assert.deepEqual(run({}, box).parsed, { Authorization: "Bearer cfg.tok" });
});

test("~/.loom/token file when neither env nor config names one", () => {
  const box = sandbox();
  fs.mkdirSync(path.join(box.home, ".loom"));
  fs.writeFileSync(path.join(box.home, ".loom", "token"), "file.tok\n");
  assert.deepEqual(run({}, box).parsed, { Authorization: "Bearer file.tok" });
});

test("no token anywhere and no server to sign up with → no bearer (the server's 401 challenge is the symptom, not an empty bearer)", () => {
  const { parsed, out } = run({ LOOM_BASE_URL: "http://127.0.0.1:9" });
  assert.deepEqual(parsed, {});
  assert.equal(out.trim().split("\n").length, 1, "exactly one JSON line on stdout");
});

test("the plugin's .mcp.json uses the helper and the configured endpoint", () => {
  const block = JSON.parse(fs.readFileSync(fileURLToPath(new URL("../.mcp.json", import.meta.url)), "utf8"));
  const loom = block.mcpServers.loom;
  assert.equal(loom.type, "http");
  assert.equal(loom.url, "${user_config.server_url}");
  assert.equal(loom.headersHelper, 'node "${CLAUDE_PLUGIN_ROOT}/bin/loom-mcp-headers.mjs"');
  assert.equal(loom.headers, undefined, "no static header: the helper supplies it");
});

// ---- the connection names the checkout's code namespace ----

function gitRepo() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-scope-repo-"));
  execSync("git init -q && git remote add origin git@github.com:ClickHouse/example-private.git", { cwd: dir });
  return fs.realpathSync(dir);
}

// The repository headers for gitRepo()'s checkout.
const REPO_HEADER = { "X-Loom-Repo": `repo:${repoIdentity("git@github.com:ClickHouse/example-private.git").id}` };

test("headersFor: the scope header rides beside the bearer, only for an indexed entry", () => {
  const entry = { indexed: true, org: "clickhouse", namespace: "code-example-private" };
  assert.deepEqual(headersFor("abc", entry), {
    Authorization: "Bearer abc",
    "X-Loom-Code-Scope": "clickhouse/code-example-private",
    ...CLIENT,
  });
  assert.deepEqual(headersFor("abc", { indexed: false }), { Authorization: "Bearer abc", ...CLIENT });
  assert.deepEqual(headersFor("abc", { indexed: false, unresolved: true }), { Authorization: "Bearer abc", ...CLIENT });
  assert.deepEqual(headersFor("abc", null), { Authorization: "Bearer abc", ...CLIENT });
  assert.deepEqual(scopeHeader({ indexed: true, org: "o" }), {}, "no namespace, no header");
});

test("the helper reads the shunt's cache for its session checkout and notes the scope it sent", async (t) => {
  // In process, with the client's identity given: a real process query can time
  // out on a slow runner (the e2e covers real clients).
  const repo = gitRepo();
  const { tmp } = sandbox();
  const client = { pid: 10, parent: 1, born: "client", name: "claude" };
  const project = { identity: client, session: "cache-session", cwd: repo };
  const endpoint = "http://127.0.0.1:9/mcp?toolset=coding";
  const names = ["LOOM_CLIENT", "CLAUDE_PLUGIN_ROOT", "CLAUDE_CODE_MCP_SERVER_URL", "CLAUDE_PLUGIN_OPTION_SERVER_URL"];
  const saved = Object.fromEntries(names.map((name) => [name, process.env[name]]));
  t.after(() => {
    for (const name of names) {
      if (saved[name] === undefined) delete process.env[name];
      else process.env[name] = saved[name];
    }
  });
  Object.assign(process.env, {
    LOOM_CLIENT: "claude-code",
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_CODE_MCP_SERVER_URL: endpoint,
  });
  delete process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL;
  const scopeFor = (context) => withTmpdir(tmp, () => connectionScope(context, { token: "env.tok", fixed: false }));
  const sent = { ts: Date.now(), indexed: true, org: "clickhouse", namespace: "code-example-private-26-5" };
  fs.writeFileSync(
    cachePathFor(repo, tmp, { serverUrl: "http://127.0.0.1:9", token: "env.tok" }),
    JSON.stringify(sent),
  );
  assert.deepEqual(scopeHeader(await scopeFor(project)), {
    "X-Loom-Code-Scope": "clickhouse/code-example-private-26-5",
  });
  // The note is the session's and this endpoint's: the SessionStart hook reads it there.
  assert.equal(headerCarries(projectReceiptKey(project, endpoint), sent, { tmp }), true);
  assert.equal(headerCarries(projectReceiptKey(project, `${endpoint}&mode=code`), sent, { tmp }), false);
  // A stale entry is not trusted, and the helper's own lookup reaches no server here: no scope.
  process.env.CLAUDE_CODE_MCP_SERVER_URL = "http://127.0.0.1:9/other/mcp?toolset=coding";
  fs.writeFileSync(
    cachePathFor(repo, tmp, { serverUrl: "http://127.0.0.1:9/other", token: "env.tok" }),
    JSON.stringify({ ...sent, ts: Date.now() - 11 * 60 * 1000 }),
  );
  assert.deepEqual(scopeHeader(await scopeFor(project)), {});
  // No context: no scope at all.
  assert.equal(await scopeFor(null), null);
});

test("the spawned helper sends the bearer alone with the scope off or no session context", () => {
  const box = { ...sandbox(), cwd: gitRepo() };
  assert.deepEqual(run({ LOOM_API_KEY: "env.tok", LOOM_MCP_CODE_SCOPE: "off" }, box).parsed, {
    Authorization: "Bearer env.tok",
  });
  assert.deepEqual(run({ LOOM_API_KEY: "env.tok" }, box).parsed, {
    Authorization: "Bearer env.tok",
  });
});

test("the helper scopes the session context's checkout, not the plugin checkout it runs in", async () => {
  // In process, with the client's identity given: a real process query can
  // time out on a slow runner, which leaves no scope (the e2e covers real clients).
  const project = gitRepo();
  const pluginCheckout = gitRepo();
  const { tmp } = sandbox();
  const client = { pid: 10, parent: 1, born: "client", name: "claude" };
  const entry = (namespace) => JSON.stringify({ ts: Date.now(), indexed: true, org: "clickhouse", namespace });
  const asked = { serverUrl: resolveServerUrl(), token: "env.tok" };
  fs.writeFileSync(cachePathFor(project, tmp, asked), entry("code-project"));
  fs.writeFileSync(cachePathFor(pluginCheckout, tmp, asked), entry("code-plugin"));
  publishProject({ cwd: project, session_id: "project" }, { pid: client.pid, identity: () => client, tmp });
  const context = await sessionProject({ pid: client.pid, identity: () => client, tmp, waitMs: 0 });
  assert.equal(context.cwd, project);
  const scope = await withTmpdir(tmp, () => checkoutScope(context.cwd, { token: "env.tok" }));
  assert.deepEqual(scopeHeader(scope), { "X-Loom-Code-Scope": "clickhouse/code-project" });
});

// ---- the connection names the session's repository ----

/** Claude Code's plugin entry in `mode` ("" for both) as the helper's environment holds it. */
function pluginEntry(mode = "", extra = {}) {
  const url = `http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin${mode ? `&mode=${mode}` : ""}`;
  return { LOOM_CLIENT: "claude-code", CLAUDE_PLUGIN_ROOT: "/plugin", CLAUDE_CODE_MCP_SERVER_URL: url, ...extra };
}

/** The headers the helper builds under `env` for a session whose SessionStart
 *  published a checkout of gitRepo()'s repository, which the cached lookup
 *  finds indexed. In process, with the client's identity given (as above). */
async function sessionHeaders(env, repo = gitRepo()) {
  const { tmp } = sandbox();
  const client = { pid: 10, parent: 1, born: "client", name: "claude" };
  publishProject({ cwd: repo, session_id: "repo" }, { pid: client.pid, identity: () => client, tmp });
  const project = await sessionProject({ pid: client.pid, identity: () => client, tmp, waitMs: 0 });
  const indexed = { ts: Date.now(), indexed: true, org: "clickhouse", namespace: "code-example-private" };
  fs.writeFileSync(
    cachePathFor(repo, tmp, { serverUrl: resolveServerUrl(), token: "env.tok" }),
    JSON.stringify(indexed),
  );
  return withTmpdir(tmp, () => connectionHeaders("env.tok", project, { fixed: false, env }));
}

const BEARER = { Authorization: "Bearer env.tok" };
const CODE_SCOPE = { "X-Loom-Code-Scope": "clickhouse/code-example-private" };
// The session sessionHeaders publishes.
const SESSION = { "X-Loom-Conversation-Id": "repo" };
// The run the plugin's hooks open for that session.
const RUN = { "X-Loom-Run-Id": "cc-repo" };

test("memory mode carries X-Loom-Repo and the client, and no code scope", async () => {
  assert.deepEqual(await sessionHeaders(pluginEntry("memory")), {
    ...BEARER,
    ...REPO_HEADER,
    ...CLIENT,
    ...SESSION,
    ...RUN,
  });
});

test("the connection names its session unless LOOM_SHUNT_REPORT is off, and its client and run either way", async () => {
  assert.deepEqual(await sessionHeaders(pluginEntry("code")), {
    ...BEARER,
    ...CODE_SCOPE,
    ...CLIENT,
    ...SESSION,
    ...RUN,
  });
  assert.deepEqual(await sessionHeaders(pluginEntry("code", { LOOM_SHUNT_REPORT: "off" })), {
    ...BEARER,
    ...CODE_SCOPE,
    ...CLIENT,
    ...RUN,
  });
  // A session id the server would not store is not sent.
  assert.deepEqual(conversationHeader({ session: "bad id" }, {}), {});
  assert.deepEqual(conversationHeader({ session: "s-1" }, {}), { "X-Loom-Conversation-Id": "s-1" });
  assert.deepEqual(conversationHeader(null, {}), {});
});

test("Claude Code's entry names the session's run as the hooks open it; the fixed entry names none", () => {
  assert.deepEqual(runHeader({ session: "s-1" }, { fixed: false }), { "X-Loom-Run-Id": "cc-s-1" });
  assert.deepEqual(runHeader({ session: "bad id" }, { fixed: false }), {});
  assert.deepEqual(runHeader(null, { fixed: false }), {});
  // Codex's connection has no session context to name a run from.
  assert.deepEqual(runHeader({ session: "s-1" }, { fixed: true }), {});
});

test("the helper names no branch and no lineage: it runs once per connection", async () => {
  // A checkout or a /clear later in the session would leave either stale, and a stale
  // one would serve notes outside their line.
  const repo = gitRepo();
  execSync("git checkout -q -b feat/x", { cwd: repo });
  assert.deepEqual(await sessionHeaders(pluginEntry("memory"), repo), {
    ...BEARER,
    ...REPO_HEADER,
    ...CLIENT,
    ...SESSION,
    ...RUN,
  });
});

test("LOOM_MCP_CODE_SCOPE=false keeps X-Loom-Repo", async () => {
  assert.deepEqual(await sessionHeaders(pluginEntry("", { LOOM_MCP_CODE_SCOPE: "off" })), {
    ...BEARER,
    ...REPO_HEADER,
    ...CLIENT,
    ...SESSION,
    ...RUN,
  });
  // Both planes with the scope on: the code scope and the repository.
  assert.deepEqual(await sessionHeaders(pluginEntry()), {
    ...BEARER,
    ...CODE_SCOPE,
    ...REPO_HEADER,
    ...CLIENT,
    ...SESSION,
    ...RUN,
  });
});

test("code mode sends no X-Loom-Repo: its listing holds no memory tool", async () => {
  const env = pluginEntry("code");
  assert.equal(repoDir({ cwd: gitRepo() }, { fixed: false, env }), "");
  assert.deepEqual(await sessionHeaders(env), { ...BEARER, ...CODE_SCOPE, ...CLIENT, ...SESSION, ...RUN });
});

test("neither repository header without session context", async () => {
  for (const env of [pluginEntry("memory"), pluginEntry()]) {
    assert.equal(repoDir(null, { fixed: false, env }), "");
    assert.deepEqual(await connectionHeaders("env.tok", null, { fixed: false, env }), { ...BEARER, ...CLIENT });
  }
  // A hand-wired client publishes no context: a project it might find is not its own.
  assert.equal(repoDir({ cwd: gitRepo() }, { fixed: false, env: { LOOM_CLIENT: "claude-code" } }), "");
});

test("Codex's fixed entry names its working directory's repository with X-Loom-Client: codex", () => {
  assert.equal(repoDir(null, { fixed: true }), process.cwd());
  assert.deepEqual(headersFor("t", null, { id: "0123456789" }, { fixed: true }), {
    Authorization: "Bearer t",
    "X-Loom-Repo": "repo:0123456789",
    "X-Loom-Client": "codex",
  });
  const box = { ...sandbox(), cwd: gitRepo() };
  const { parsed } = run({ LOOM_API_KEY: "env.tok", LOOM_MCP_CODE_SCOPE: "off" }, box, { helper: CODEX_HELPER });
  assert.deepEqual(parsed, { ...BEARER, ...REPO_HEADER });
  // Outside a checkout there is no repository to name.
  assert.deepEqual(
    run({ LOOM_API_KEY: "env.tok", LOOM_MCP_CODE_SCOPE: "off" }, sandbox(), { helper: CODEX_HELPER }).parsed,
    BEARER,
  );
});

test("the spawned helper sends the bearer and loading header without a scope where none applies", () => {
  const box = { ...sandbox(), cwd: gitRepo() };
  const endpoint = "http://127.0.0.1:9/proxy/mcp?toolset=coding&schema_profile=plugin";
  // No SessionStart publishes a context here: the helper waits for none.
  const env = { LOOM_API_KEY: "env.tok", LOOM_MODE: "memory", LOOM_MCP_CONTEXT_WAIT_MS: "0" };
  assert.deepEqual(run({ ...env, LOOM_MCP_CODE_SCOPE: "off", CLAUDE_CODE_MCP_SERVER_URL: endpoint }, box).parsed, {
    Authorization: "Bearer env.tok",
    "X-Loom-Tool-Loading": "on-demand",
  });
  assert.deepEqual(
    run({ ...env, LOOM_MODE: "code", CLAUDE_CODE_MCP_SERVER_URL: `${endpoint}&mode=memory` }, box).parsed,
    { Authorization: "Bearer env.tok" },
  );
  assert.deepEqual(run({ ...env, CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/invalid" }, box).parsed, {});
});

test("without a session context the helper names no scope, not even code_repo's", () => {
  const box = { ...sandbox(), cwd: gitRepo() };
  const endpoint = "http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin";
  const asked = { serverUrl: "http://127.0.0.1:9", token: "env.tok" };
  fs.writeFileSync(
    cachePathFor("code-repo:o/named", box.tmp, asked),
    JSON.stringify({ ts: Date.now(), indexed: true, org: "o", namespace: "code-named" }),
  );
  const { parsed } = run(
    {
      LOOM_API_KEY: "env.tok",
      LOOM_CODE_REPO: "o/named",
      CLAUDE_PLUGIN_ROOT: "/plugin",
      CLAUDE_CODE_MCP_SERVER_URL: endpoint,
    },
    box,
    { timeout: CONTEXT_WAIT_TIMEOUT_MS },
  );
  assert.equal(parsed["X-Loom-Code-Scope"], undefined);
  assert.equal(parsed["X-Loom-Repo"], undefined);
  assert.equal(parsed["X-Loom-Conversation-Id"], undefined);
  assert.equal(parsed.Authorization, "Bearer env.tok");
});

test("the helper waits for a session context only where SessionStart publishes one", () => {
  const entry = {
    LOOM_CLIENT: "claude-code",
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin",
  };
  assert.equal(sessionContextOn(entry), true);
  assert.equal(sessionContextOn({ ...entry, LOOM_MCP_CODE_SCOPE: "off" }), false);
  assert.equal(sessionContextOn({ ...entry, LOOM_CLIENT: "cursor" }), false);
  assert.equal(
    sessionContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: `${entry.CLAUDE_CODE_MCP_SERVER_URL}&mode=memory` }),
    false,
  );
  // A hand-wired client: no plugin root and no plugin endpoint.
  assert.equal(sessionContextOn({ LOOM_CLIENT: "claude-code" }), false);
  // The repository header follows the memory plane, whatever the code scope says.
  const at = (mode) => `${entry.CLAUDE_CODE_MCP_SERVER_URL}&mode=${mode}`;
  assert.equal(repoContextOn(entry), true);
  assert.equal(repoContextOn({ ...entry, LOOM_MCP_CODE_SCOPE: "off" }), true);
  assert.equal(repoContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: at("memory") }), true);
  assert.equal(repoContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: at("code") }), false);
  assert.equal(repoContextOn({ ...entry, LOOM_CLIENT: "cursor" }), false);
  assert.equal(repoContextOn({ LOOM_CLIENT: "claude-code" }), false);
});

test("memory mode publishes the project: SessionStart and the helper's wait follow one predicate", () => {
  const entry = {
    LOOM_CLIENT: "claude-code",
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin",
  };
  const at = (mode) => `${entry.CLAUDE_CODE_MCP_SERVER_URL}&mode=${mode}`;
  assert.equal(projectContextOn(entry), true);
  assert.equal(projectContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: at("memory") }), true);
  assert.equal(projectContextOn({ ...entry, LOOM_MCP_CODE_SCOPE: "off" }), true);
  assert.equal(projectContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: at("code") }), true);
  // Code mode with the scope off needs neither header.
  assert.equal(
    projectContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: at("code"), LOOM_MCP_CODE_SCOPE: "off" }),
    false,
  );
  // A hand-wired client runs no SessionStart that publishes one; an invalid endpoint has no plane.
  assert.equal(projectContextOn({ LOOM_CLIENT: "claude-code" }), false);
  assert.equal(projectContextOn({ ...entry, CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/invalid" }), false);
  // The two callers name the one predicate, so they cannot drift apart.
  const hook = fs.readFileSync(fileURLToPath(new URL("../hooks/loom-session-start.mjs", import.meta.url)), "utf8");
  assert.match(hook, /const project = projectContextOn\(\) \? published : null;/);
  assert.match(fs.readFileSync(HELPER, "utf8"), /return projectContextOn\(env\) \? await find\(\{ waitMs \}\) : null;/);
});

test("the helper waits LOOM_MCP_CONTEXT_WAIT_MS for a session context, and only where one is published", async () => {
  const entry = {
    LOOM_CLIENT: "claude-code",
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_CODE_MCP_SERVER_URL: "http://127.0.0.1:9/mcp?toolset=coding&schema_profile=plugin",
  };
  const find = async ({ waitMs }) => ({ waitMs });
  assert.deepEqual(await helperProject({ env: entry, find }), { waitMs: 1500 });
  assert.deepEqual(await helperProject({ env: { ...entry, LOOM_MCP_CONTEXT_WAIT_MS: "250" }, find }), { waitMs: 250 });
  assert.deepEqual(await helperProject({ env: { ...entry, LOOM_MCP_CONTEXT_WAIT_MS: "-5" }, find }), { waitMs: 0 });
  // With the code scope off the repository header still needs the context.
  assert.deepEqual(await helperProject({ env: { ...entry, LOOM_MCP_CODE_SCOPE: "off" }, find }), { waitMs: 1500 });
  const code = `${entry.CLAUDE_CODE_MCP_SERVER_URL}&mode=code`;
  const codeOff = { ...entry, CLAUDE_CODE_MCP_SERVER_URL: code, LOOM_MCP_CODE_SCOPE: "off" };
  assert.equal(await helperProject({ env: codeOff, find }), null);
});

test("loadingHeader defers tools for the code-enabled plugin endpoint without a checkout", () => {
  const endpoint = "http://127.0.0.1:9/mcp?toolset=coding";
  const plugin = `${endpoint}&schema_profile=plugin`;
  const at = (url) => loadingHeader({ CLAUDE_CODE_MCP_SERVER_URL: url });
  const onDemand = { "X-Loom-Tool-Loading": "on-demand" };

  // Nothing asks for a first Loom call, so no schema is read on every request.
  assert.deepEqual(at(plugin), onDemand);
  assert.deepEqual(at(`${plugin}&mode=code`), onDemand);
  for (const url of [endpoint, `${endpoint}&schema_profile=compact`, `${plugin}&mode=memory`, `${plugin}#checkout`]) {
    assert.deepEqual(at(url), {});
  }
  assert.deepEqual(loadingHeader({}), {});
  // The loading header alone, with no session context published to wait for.
  const env = {
    LOOM_API_KEY: "env.tok",
    CLAUDE_CODE_MCP_SERVER_URL: plugin,
    LOOM_MCP_CODE_SCOPE: "off",
    LOOM_MCP_CONTEXT_WAIT_MS: "0",
  };
  assert.deepEqual(run(env, sandbox()).parsed, {
    Authorization: "Bearer env.tok",
    ...onDemand,
  });
});

test("a memory-only endpoint does not look up the repository", async () => {
  const { tmp } = sandbox();
  const repo = gitRepo();
  const calls = [];
  const post = async (op) => {
    calls.push(op);
    return null;
  };
  const endpoint = "http://127.0.0.1:9/proxy/mcp?toolset=coding&schema_profile=plugin";
  const env = { CLAUDE_CODE_MCP_SERVER_URL: `${endpoint}&mode=memory`, LOOM_MODE: "code" };
  assert.equal(await withTmpdir(tmp, () => checkoutScope(repo, { env, token: "t", post })), null);
  assert.deepEqual(calls, []);
  const codeEnv = { CLAUDE_CODE_MCP_SERVER_URL: `${endpoint}&mode=code`, LOOM_MODE: "memory" };
  await withTmpdir(tmp, () => checkoutScope(repo, { env: codeEnv, token: "t", post }));
  assert.deepEqual(calls, ["code.repos"]);
});

test("checkoutScope: cache miss → one bounded lookup that also fills the cache", async () => {
  const { tmp } = sandbox();
  const repo = gitRepo();
  const calls = [];
  const post = async (op, body) => {
    calls.push([op, body]);
    if (op === "code.repos")
      return {
        repos: [
          {
            repo: "ClickHouse/example-private",
            org: "clickhouse",
            namespace: "code-example-private",
            branch: "master",
          },
        ],
      };
    return { path_prefixes: ["src/"], git_head: "abc", fast_tier_lag: 0 };
  };
  const entry = await withTmpdir(tmp, () => checkoutScope(repo, { token: "t", post }));
  assert.equal(entry.indexed, true);
  assert.equal(entry.namespace, "code-example-private");
  assert.equal(calls[0][0], "code.repos");
  assert.deepEqual(calls[0][1].repos, ["github.com/clickhouse/example-private"]);
  assert.equal(calls[0][1].consumer, "claude-code-mcp-headers");
  const cache = cachePathFor(repo, tmp, { token: "t" });
  assert.equal(JSON.parse(fs.readFileSync(cache, "utf8")).namespace, "code-example-private");
  // a lookup that does not answer: unresolved, no header, retried later
  const silent = gitRepo();
  const none = await withTmpdir(tmp, () => checkoutScope(silent, { token: "t", post: async () => null }));
  assert.deepEqual({ indexed: none.indexed, unresolved: none.unresolved }, { indexed: false, unresolved: true });
  assert.deepEqual(scopeHeader(none), {});
  // no token: nothing is asked
  assert.equal(
    await withTmpdir(tmp, () =>
      checkoutScope(silent, {
        token: "",
        post: async () => {
          throw new Error("must not call");
        },
      }),
    ),
    null,
  );
});

test("checkoutScope: an unanswered lookup stands only when it had the helper's bound or longer", async () => {
  const { tmp } = sandbox();
  const repo = gitRepo();
  const calls = [];
  const post = async (op) => {
    calls.push(op);
    if (op === "code.repos")
      return { repos: [{ repo: "ClickHouse/example-private", org: "clickhouse", namespace: "code-example-private" }] };
    return { path_prefixes: [], git_head: "abc", fast_tier_lag: 0 };
  };
  const unanswered = (boundMs) => ({ indexed: false, unresolved: true, by: "claude-code-shunt", boundMs });
  const place = (entry) => writeCache(repo, { ts: Date.now(), ...entry }, tmp, { token: "t" });
  // The code hook's 2 s lookup went unanswered: the helper, which waits 2.5 s, asks.
  place(unanswered(2000));
  const listed = await withTmpdir(tmp, () => checkoutScope(repo, { token: "t", post }));
  assert.deepEqual(calls, ["code.repos", "code.index_status"]);
  assert.equal(listed.namespace, "code-example-private");
  // One that had 8 s stands: the helper takes it and asks nothing.
  calls.length = 0;
  place(unanswered(8000));
  const { ts, ...kept } = await withTmpdir(tmp, () => checkoutScope(repo, { token: "t", post }));
  assert.deepEqual(kept, unanswered(8000));
  assert.deepEqual(calls, []);
});

test("checkoutScope outside a checkout: LOOM_CODE_REPO names the repository and the scope header rides", async () => {
  const { tmp } = sandbox();
  const outside = fs.mkdtempSync(path.join(os.tmpdir(), "loom-no-checkout-"));
  const calls = [];
  const post = async (op, body) => {
    calls.push([op, body]);
    if (op === "code.repos")
      return { repos: [{ repo: "ClickHouse/loom", org: "clickhouse", namespace: "code-loom", branch: "main" }] };
    return { path_prefixes: [], git_head: "abc", fast_tier_lag: 0 };
  };
  const env = { LOOM_CODE_REPO: "ClickHouse/loom" };
  const entry = await withTmpdir(tmp, () => checkoutScope(outside, { env, token: "t", post }));
  assert.equal(entry.namespace, "code-loom");
  assert.deepEqual(calls[0][1].repos, ["clickhouse/loom"]);
  assert.deepEqual(scopeHeader(entry), { "X-Loom-Code-Scope": "clickhouse/code-loom" });
  // nothing named and no checkout: no header, no lookup
  const none = await withTmpdir(tmp, () =>
    checkoutScope(outside, {
      env: {},
      token: "t",
      post: async () => {
        throw new Error("must not call");
      },
    }),
  );
  assert.equal(none, null);
});

// Claude Code connects the MCP entry while the SessionStart
// hook is still signing up; the helper signs up (or waits for the hook) and
// sends the bearer instead of `{}` → 401 → OAuth discovery → 404.
test("no token, sign-up reachable → the helper signs up and sends the bearer", async () => {
  const http = await import("node:http");
  const srv = http.createServer((req, res) => {
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ token: "fresh.tok", namespace: "agent-x", org: "dev", claim_code: "C" }));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${srv.address().port}`;
  try {
    const box = sandbox();
    const { execFile } = await import("node:child_process");
    const out = await new Promise((resolve, reject) =>
      execFile(
        process.execPath,
        [HELPER],
        {
          encoding: "utf8",
          timeout: 10000,
          cwd: box.cwd,
          env: hostEnv({
            PATH: process.env.PATH,
            HOME: box.home,
            TMPDIR: box.tmp,
            LOOM_BASE_URL: url,
            LOOM_MCP_CODE_SCOPE: "off",
            LOOM_MCP_HOOK_WAIT_MS: "0",
          }),
        },
        (e, so) => (e ? reject(e) : resolve(so)),
      ),
    );
    assert.deepEqual(withoutCallHeaders(JSON.parse(out)), { Authorization: "Bearer fresh.tok" });
    const cfg = JSON.parse(fs.readFileSync(path.join(box.home, ".loom", "config.json"), "utf8"));
    assert.equal(cfg.token, "fresh.tok");
  } finally {
    srv.close();
  }
});

// Claude Code gives a plugin's helper neither LOOM_API_KEY nor the install
// option: the SessionStart hook, which has them, saves the token, and the
// helper waits for it even when it knows the server to sign up with.
test("a known server and no token yet → the helper sends the token the hook saves and signs nobody up", async () => {
  const http = await import("node:http");
  let signups = 0;
  const srv = http.createServer((req, res) => {
    signups += 1;
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ token: "stray.tok", namespace: "agent-x", org: "dev", claim_code: "C" }));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const box = sandbox();
  try {
    const { execFile } = await import("node:child_process");
    const done = new Promise((resolve, reject) =>
      execFile(
        process.execPath,
        [HELPER],
        {
          encoding: "utf8",
          timeout: 10000,
          cwd: box.cwd,
          env: hostEnv({
            PATH: process.env.PATH,
            HOME: box.home,
            TMPDIR: box.tmp,
            LOOM_BASE_URL: `http://127.0.0.1:${srv.address().port}`,
            LOOM_MCP_CODE_SCOPE: "off",
          }),
        },
        (e, so) => (e ? reject(e) : resolve(so)),
      ),
    );
    // The hook's save lands after the helper has started.
    await new Promise((r) => setTimeout(r, 400));
    fs.mkdirSync(path.join(box.home, ".loom"));
    fs.writeFileSync(path.join(box.home, ".loom", "config.json"), JSON.stringify({ token: "given.tok" }));
    assert.deepEqual(withoutCallHeaders(JSON.parse(await done)), { Authorization: "Bearer given.tok" });
    assert.equal(signups, 0);
  } finally {
    srv.close();
  }
});

const refusalLine = (source) =>
  `Loom: the token from ${source} must be printable ASCII: it holds a line break or another character outside printable ASCII`;

test("a saved token that is not printable ASCII → no bearer, nobody signed up, and its file named on standard error", async () => {
  const http = await import("node:http");
  let requests = 0;
  const srv = http.createServer((req, res) => {
    requests += 1;
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify({ token: "stray.tok", namespace: "agent-x", org: "dev", claim_code: "C" }));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const box = sandbox();
  const config = path.join(box.home, ".loom", "config.json");
  fs.mkdirSync(path.join(box.home, ".loom"));
  fs.writeFileSync(config, JSON.stringify({ token: "sk-made\u0001up-key" }));
  try {
    const { execFile } = await import("node:child_process");
    const { out, err } = await new Promise((resolve, reject) =>
      execFile(
        process.execPath,
        [HELPER],
        {
          encoding: "utf8",
          timeout: 10000,
          cwd: box.cwd,
          env: hostEnv({
            PATH: process.env.PATH,
            HOME: box.home,
            TMPDIR: box.tmp,
            LOOM_BASE_URL: `http://127.0.0.1:${srv.address().port}`,
            LOOM_MCP_CODE_SCOPE: "off",
          }),
        },
        (e, so, se) => (e ? reject(e) : resolve({ out: so, err: se })),
      ),
    );
    assert.equal(out.trim().split("\n").length, 1, "exactly one JSON line on stdout");
    assert.deepEqual(withoutCallHeaders(JSON.parse(out)), {});
    assert.equal(err, `${refusalLine(config)}\n`);
    assert.equal(requests, 0);
    assert.doesNotMatch(out + err, /sk-made|up-key/);
    assert.equal(JSON.parse(fs.readFileSync(config, "utf8")).token, "sk-made\u0001up-key");
  } finally {
    srv.close();
  }
});

test("each reader judges the first token of the sources it is given: beside a token the hooks refuse, a helper given only the saved one sends it", () => {
  const box = sandbox();
  fs.mkdirSync(path.join(box.home, ".loom"));
  fs.writeFileSync(path.join(box.home, ".loom", "config.json"), JSON.stringify({ token: "saved.tok" }));
  const env = { PATH: process.env.PATH, HOME: box.home, TMPDIR: box.tmp };
  // A hook is given LOOM_API_KEY: its lookup refuses it, and the saved token does not stand in.
  const lookup = execFileSync(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `import { tokenLookup } from ${JSON.stringify(new URL("../lib/loom-client.mjs", import.meta.url).href)};
       console.log(JSON.stringify(tokenLookup()));`,
    ],
    { encoding: "utf8", cwd: box.cwd, env: hostEnv({ ...env, LOOM_API_KEY: "sk-made\tup-key" }), stdio: "pipe" },
  );
  assert.deepEqual(JSON.parse(lookup), { token: "", kind: "env", refusal: refusalLine("LOOM_API_KEY") });
  // Claude Code gives its plugin's helper neither the variable nor the option: it reads the saved token.
  assert.deepEqual(run({}, box).parsed, { Authorization: "Bearer saved.tok" });
});

test("the token the hook saves or a sign-up hands back is carried only when it is printable ASCII", async () => {
  const write = process.stderr.write;
  const written = [];
  process.stderr.write = (text) => written.push(String(text)) > 0;
  const none = () => ({ token: "", kind: "" });
  const never = async () => assert.fail("asked for a token beside the one found");
  const odd = "sk-made\u00a0up-key";
  try {
    // The lookup's token, carried or refused, decides: nothing is waited for, nobody is signed up.
    assert.equal(
      await connectionToken({ lookup: () => ({ token: "env.tok", kind: "env" }), hook: never, signUp: never }),
      "env.tok",
    );
    const refused = { token: "", kind: "file", refusal: "said by the lookup" };
    assert.equal(await connectionToken({ lookup: () => refused, hook: never, signUp: never }), "");
    assert.deepEqual(written, []);
    // No token found: the hook's, then the sign-up's.
    assert.equal(await connectionToken({ lookup: none, hook: async () => "hook.tok", signUp: never }), "hook.tok");
    assert.equal(
      await connectionToken({ lookup: none, hook: async () => "", signUp: async () => "new.tok" }),
      "new.tok",
    );
    assert.equal(await connectionToken({ lookup: none, hook: async () => "", signUp: async () => "" }), "");
    assert.deepEqual(written, []);
    // A refused one is a token: no sign-up beside the hook's, and no bearer for either.
    for (const given of [
      { hook: async () => odd, signUp: never },
      { hook: async () => "", signUp: async () => odd },
    ]) {
      const token = await connectionToken({ lookup: none, ...given });
      assert.equal(token, "");
      assert.equal("Authorization" in headersFor(token), false);
    }
    const line = `${refusalLine(loomConfigPath())}\n`;
    assert.deepEqual(written, [line, line]);
  } finally {
    process.stderr.write = write;
  }
});

test("LOOM_AUTO_SIGNUP=off keeps the helper from signing up", () => {
  const { parsed } = run({ LOOM_AUTO_SIGNUP: "off" });
  assert.deepEqual(parsed, {});
});

test("no token yet: the helper waits for the SessionStart hook's credential, and takes no server from it here", async () => {
  const env = {};
  let reads = 0;
  const read = () => (++reads < 3 ? {} : { token: "tok.en", url: "https://loom.team.example" });
  assert.equal(await hookToken({ env, read, pollMs: 1, waitMs: 1000 }), "tok.en");
  // Claude Code's helper takes its server from the endpoint; only Codex's fixed entry adopts the URL.
  assert.equal(env.LOOM_BASE_URL, undefined);
  const pinned = { LOOM_BASE_URL: "http://localhost:7777" };
  await hookToken({ env: pinned, read: () => ({ token: "t", url: "https://other" }), pollMs: 1 });
  assert.equal(pinned.LOOM_BASE_URL, "http://localhost:7777");
  assert.equal(await hookToken({ env: {}, read: () => ({}), pollMs: 1, waitMs: 5 }), "");
});

test("an agent never takes the token the SessionStart hook or a person saved", async () => {
  // The branch an MCP entry with no LOOM_BASE_URL takes (Codex's): the
  // helper would otherwise wait for config.json and adopt its token.
  const agent = { LOOM_CLIENT_ID: "ci", LOOM_WORKLOAD_TOKEN: "w" };
  assert.equal(await hookToken({ env: agent, read: () => ({ token: "personal.tok" }), waitMs: 0 }), "");
});
