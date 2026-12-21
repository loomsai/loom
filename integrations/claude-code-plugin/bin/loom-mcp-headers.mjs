#!/usr/bin/env node
// The MCP entry's headers helper. It authenticates from the places the hooks
// do that reach it: LOOM_API_KEY; for an agent (LOOM_CLIENT_ID with a
// workload token) its exchanged token and nothing else; otherwise the file
// LOOM_API_KEY_FILE names, ~/.loom/config.json, then ~/.loom/token. Claude
// Code gives a plugin's helper neither the install option nor LOOM_API_KEY or
// LOOM_API_KEY_FILE, so there the token comes from the last two; the
// SessionStart hook saves it in the config.
//
// It also names the code namespace of the session's checkout. SessionStart
// publishes its structured cwd in private state; the helper finds only the
// state of its own live client ancestor. A bounded lookup miss leaves the
// connection without an implicit checkout scope, as an unindexed checkout does.
// Claude Code may continue connecting when a headers helper fails.
//
// Every connection names its client (`X-Loom-Client`: codex for the fixed
// entry, claude-code otherwise), so the server attributes the agent's code
// calls to it, and the session it serves (`X-Loom-Conversation-Id`) when the
// session's context resolves, unless LOOM_SHUNT_REPORT is off: that switch
// ties none of the developer's lookups to the session. Claude Code's entry
// also names the session's run (`X-Loom-Run-Id: cc-<session>`), whatever that
// switch says: the run is the session's own. Where the listing
// holds memory tools it also names the checkout's repository (`X-Loom-Repo`),
// so the agent's own memory searches leave out what the repository's
// instruction file already says, as the hooks' requests do (`repoHeader`,
// lib/loom-client.mjs); the client alone hides nothing.
//
// For Claude Code's endpoint on the plugin profile (`schema_profile=plugin`) it
// also asks the server to mark no tool schema to load up front:
// `X-Loom-Tool-Loading: on-demand`. Nothing asks every session for a Loom call
// (the instruction block names the search for code the agent's own search
// misses and for a task that names no file or symbol, and the pre-edit read
// for two or more definitions; where prompts get pointers there is no block,
// and a pointer block asks for a search only when none of its pointers
// fits), and a schema loaded up front is read on every request of a
// session that may never call it; the tools stay listed for the client's tool
// search. An endpoint in memory mode sends no such header: its listing holds no
// code tool and loads none up front.
//
// No token and not an agent → the helper waits for the SessionStart hook,
// which Claude Code runs while it connects the MCP entry and which holds the
// session's token and server, to save that token or the first-session
// credential; only then does it sign up itself, through the same locked
// path, so one account results.
// Sign-up off, refused or unreachable → no bearer: the server then answers 401
// and Claude Code shows the connection as failed, which is the honest state.
// The same for a token that is not printable ASCII, found or handed back:
// no bearer, nobody signed up beside it, and one line on standard error that
// names its source.
// Stdout is exactly one JSON object; nothing else is written to it.
import { isAbsolute } from "node:path";
import { ID_RE } from "../lib/code-contract.mjs";
import { ensureCredential } from "../lib/first-session.mjs";
import { hookClient } from "../lib/hook-client.mjs";
import {
  agentMode,
  claudeEntryInUse,
  envNumber,
  envSwitch,
  gitToplevel,
  loomConfigPath,
  planeEnabled,
  readConfigFile,
  repoHeader,
  repoIdentity,
  resolveRemote,
  resolveServerUrl,
  tokenLookup,
  tokenRefusal,
} from "../lib/loom-client.mjs";
import { claudeEndpoint, claudeEndpointOrNull } from "../lib/mcp-endpoint.mjs";
import { entryIsFixed, projectContextOn, repoContextOn } from "../lib/plugin-options.mjs";
import { runIdFor } from "../lib/run-hook.mjs";
import { CONTEXT_WAIT_MS, projectReceiptKey, sessionProject } from "../lib/mcp-project.mjs";
import { noteHeaderScope, resolveIndexedRepo, scopeHeader, scopeKey } from "../lib/repo-scope.mjs";

/** Bound for the helper's own lookup when the cache is empty: Claude Code
 *  waits on this process for the headers, so it is shorter than
 *  LOOM_SHUNT_RESOLVE_TIMEOUT_MS. A miss costs only the header: the primer's
 *  scope line still carries the namespace. */
export const HELPER_LOOKUP_MS = 2500;

/** The entry's calls are the agent's own tool calls, with or without a token. */
export const TOOL_CALL_HEADERS = { "X-Loom-Call-Origin": "tool", "X-Loom-Caller-Type": "agent" };

/** The bearer, the code scope header, the client and, for a repository
 *  ({id} from repoIdentity), its repository header. The client is the
 *  entry's: Codex ships the fixed entry, Claude Code the configurable one. */
export function headersFor(token, scope = null, repo = null, { fixed = entryIsFixed() } = {}) {
  const t = String(token || "").trim();
  const out = t ? { Authorization: `Bearer ${t}` } : {};
  const client = fixed ? "codex" : "claude-code";
  return { ...out, ...scopeHeader(scope), ...repoHeader({ repo }, client), "X-Loom-Client": client };
}

/** `X-Loom-Conversation-Id` for the session of `project` (helperProject),
 *  {} when there is none, its id is not one the server stores, or
 *  LOOM_SHUNT_REPORT is off. */
export function conversationHeader(project, env = process.env) {
  const session = String(project?.session || "");
  return session && ID_RE.test(session) && envSwitch("LOOM_SHUNT_REPORT", true, env)
    ? { "X-Loom-Conversation-Id": session }
    : {};
}

/** `X-Loom-Run-Id` with the run the plugin's hooks open for the session of
 *  `project` (helperProject), `cc-<session>`; {} for the fixed entry (Codex's
 *  connection has no session context), without a session or for an id the
 *  server does not store. */
export function runHeader(project, { fixed = entryIsFixed() } = {}) {
  const session = String(project?.session || "");
  return !fixed && session && ID_RE.test(session) ? { "X-Loom-Run-Id": runIdFor(session, "claude-code") } : {};
}

/** `X-Loom-Tool-Loading: on-demand` for Claude Code's endpoint on the plugin
 *  profile, {} for another profile, memory mode or an invalid endpoint. */
export function loadingHeader(env = process.env) {
  const endpoint = claudeEntryInUse(env) ? claudeEndpointOrNull(env) : null;
  return endpoint?.schemaProfile === "plugin" && endpoint.mode !== "memory"
    ? { "X-Loom-Tool-Loading": "on-demand" }
    : {};
}

/** The session's indexed repository for the project directory `dir`: the
 *  shared cache (`resolveIndexedRepo`: an unanswered lookup only when it had
 *  HELPER_LOOKUP_MS or longer), else one bounded lookup (which also fills the
 *  cache, and which the session's first hook shares when it asks in the same
 *  instant).
 *  Outside a checkout the repository named by LOOM_CODE_REPO / `code_repo`
 *  stands in; null when there is neither, without a token, in memory mode,
 *  or when disabled. */
export async function checkoutScope(dir = process.cwd(), { env = process.env, token = "", post } = {}) {
  if (!planeEnabled("code", env) || !envSwitch("LOOM_MCP_CODE_SCOPE", true, env)) return null;
  // Only an absolute directory: git would read "" against the helper's own directory.
  const root = isAbsolute(dir) ? gitToplevel(dir) : "";
  const key = scopeKey(root, env);
  if (!key) return null;
  const opts = { env, token, timeoutMs: HELPER_LOOKUP_MS, consumer: "claude-code-mcp-headers" };
  if (post) opts.post = post;
  // The cached answer is the one this server gave this token.
  return token ? resolveIndexedRepo(root, opts) : null;
}

/** The token of a first-session sign-up, "" when none happened. */
export async function signedUpToken(opts = {}) {
  const r = await ensureCredential({
    hasToken: false,
    client: hookClient(),
    serverUrl: resolveServerUrl(),
    ...opts,
  });
  return r.status === "created" ? r.token : "";
}

/** Bound for waiting on the token the SessionStart hook saves
 *  (LOOM_MCP_HOOK_WAIT_MS overrides). */
export const HOOK_TOKEN_WAIT_MS = 5000;

/** The session context SessionStart publishes, waited for up to
 *  LOOM_MCP_CONTEXT_WAIT_MS; null where none is published: waiting there only
 *  delays the connection. */
export async function helperProject({
  env = process.env,
  waitMs = envNumber("LOOM_MCP_CONTEXT_WAIT_MS", CONTEXT_WAIT_MS, { min: 0, env }),
  find = sessionProject,
} = {}) {
  return projectContextOn(env) ? await find({ waitMs }) : null;
}

/** The checkout X-Loom-Repo names: Codex's fixed entry → its cwd (its listing
 *  does not follow LOOM_MODE, so it keeps the memory tools in every mode);
 *  Claude Code → the published project's cwd when repoContextOn; else "" (a
 *  guessed repository would hide memories in another one). */
export function repoDir(project, { fixed = entryIsFixed(), env = process.env } = {}) {
  if (fixed) return process.cwd();
  return project && repoContextOn(env) ? project.cwd : "";
}

/** The token the SessionStart hook saves to ~/.loom/config.json. The helper
 *  may be given neither the install options nor LOOM_API_KEY, so with no
 *  token it waits for the hook instead of signing up beside a token it was
 *  not shown or against a guessed server. Under Codex's fixed entry it also
 *  adopts the URL the hook saved with the token; Claude Code's helper takes
 *  its server from the endpoint alone. */
export async function hookToken({
  env = process.env,
  waitMs = envNumber("LOOM_MCP_HOOK_WAIT_MS", HOOK_TOKEN_WAIT_MS, { min: 0 }),
  pollMs = 200,
  read = () => readConfigFile(loomConfigPath(env)),
} = {}) {
  if (agentMode(env)) return ""; // an agent never takes the person's saved token
  const deadline = Date.now() + waitMs;
  for (;;) {
    const cfg = read();
    const token = String(cfg.token || "").trim();
    if (token) {
      if (entryIsFixed() && cfg.url && !env.LOOM_BASE_URL) env.LOOM_BASE_URL = String(cfg.url);
      return token;
    }
    if (Date.now() >= deadline) return "";
    await new Promise((r) => setTimeout(r, pollMs));
  }
}

/** The token the connection carries: the lookup's; with none, the one the
 *  SessionStart hook saves, then a first-session sign-up's. A token the lookup
 *  refuses as a header value is still a token: "" is answered, no saved one
 *  is waited for and nobody is signed up beside it. What the hook saves or a
 *  sign-up hands back is in the config file, and is judged as the lookup
 *  judges the one it finds there. */
export async function connectionToken({ lookup = tokenLookup, hook = hookToken, signUp = signedUpToken } = {}) {
  const found = lookup();
  if (found.token || found.refusal) return found.token;
  const saved = String((await hook()) || (await signUp()) || "").trim();
  const refusal = tokenRefusal(saved, "config");
  if (refusal) process.stderr.write(`${refusal}\n`);
  return refusal ? "" : saved;
}

/** The scope this connection carries, noted under the session's receipt for
 *  the SessionStart hook. Without the session's context, no scope: a checkout
 *  or `code_repo` guessed here could bind the connection to another repository
 *  than the session's. Codex's fixed entry has no context: its checkout is the cwd. */
export async function connectionScope(project, { token, fixed = entryIsFixed(), env = process.env } = {}) {
  const scope = fixed || project ? await checkoutScope(fixed ? process.cwd() : project.cwd, { env, token }) : null;
  // Claude Code passes its helper the entry's URL alone, so this is the endpoint.
  if (project && scope) noteHeaderScope(projectReceiptKey(project, claudeEndpoint(env).url), scope);
  return scope;
}

/** The connection's headers for the session context `project` (null: none):
 *  the bearer, the checkout's code scope, its repository, the client, the
 *  session and its run. */
export async function connectionHeaders(token, project, { fixed = entryIsFixed(), env = process.env } = {}) {
  const scope = await connectionScope(project, { token, fixed, env });
  const dir = repoDir(project, { fixed, env });
  const repo = dir ? repoIdentity(resolveRemote(dir)) : null;
  return {
    ...headersFor(token, scope, repo, { fixed }),
    ...conversationHeader(project, env),
    ...runHeader(project, { fixed }),
  };
}

async function main() {
  let token = "";
  let out = {};
  try {
    // An invalid endpoint throws here: the helper then sends no token.
    resolveServerUrl();
    const fixed = entryIsFixed();
    token = await connectionToken();
    out = await connectionHeaders(token, await helperProject(), { fixed });
  } catch {
    out = headersFor(token);
  }
  process.stdout.write(JSON.stringify({ ...out, ...loadingHeader(), ...TOOL_CALL_HEADERS }) + "\n");
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") main();
