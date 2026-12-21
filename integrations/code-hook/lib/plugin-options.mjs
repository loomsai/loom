// The session's token → the one file every reader knows.
//
// `claude plugin install clickhouse-loom@loom --config server_url=… --config token=…`
// stores the values with Claude Code and exports them to hook processes as
// CLAUDE_PLUGIN_OPTION_SERVER_URL / CLAUDE_PLUGIN_OPTION_TOKEN. The MCP entry
// takes the URL by `${user_config.server_url}` substitution, but its header
// helper is not a hook: Claude Code gives a plugin's helper no option
// (measured on 2.1.273) and removes LOOM_API_KEY and LOOM_API_KEY_FILE from
// its environment (2.1.332), so there it reads ~/.loom/config.json, then
// ~/.loom/token. So the first hook of a session writes the token the hooks
// were given — LOOM_API_KEY, else the option, else the file LOOM_API_KEY_FILE
// names — and the URL beside it into ~/.loom/config.json when no token is
// saved, and the helper waits for it (bin/loom-mcp-headers.mjs). A saved
// token is never replaced (`installTokenNotice` is what the primer says
// then). Idempotent and 0600; an invalid endpoint throws EndpointError.

import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { claudeEndpoint, claudeEndpointOrNull, EndpointError, parseEndpoint } from "./mcp-endpoint.mjs";

import { hookClient } from "./hook-client.mjs";
import {
  agentMode,
  claudeEntryInUse,
  envSwitch,
  loomConfig,
  loomConfigPath,
  loomTokenPath,
  MODES,
  normalizeUrl,
  optionBase,
  planeEnabled,
  pluginDefaults,
  pluginMode,
  promptPointersSetting,
  readConfigFile,
  redactSecrets,
  resolveServerUrl,
  tokenRefusal,
  useHooksBase,
  writeConfigMerged,
} from "./loom-client.mjs";
import { readJsonFile, removeFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

/** The endpoint's control-plane base: an explicit install value, else
 *  the environment default. "" when neither names a server. */
function namedServerUrl(env) {
  if (!claudeCodeHooks(env)) {
    return normalizeUrl(env.LOOM_BASE_URL || optionBase(env.CLAUDE_PLUGIN_OPTION_SERVER_URL));
  }
  return env.CLAUDE_PLUGIN_OPTION_SERVER_URL || env.LOOM_BASE_URL ? claudeEndpoint(env).base : "";
}

/** The control-plane base of Claude Code's MCP endpoint. */
export function mcpServerUrl(env = process.env) {
  return namedServerUrl(env) || "http://localhost:7777";
}

/** Whether these are Claude Code's hooks with its configurable entry, not
 *  Codex's fixed one. */
export function claudeCodeHooks(env = process.env) {
  return !entryIsFixed() && hookClient(process.argv, env) === "claude-code";
}

/** Whether the headers helper names the checkout's code namespace
 *  (X-Loom-Code-Scope): under Claude Code's plugin entry alone (a hand-wired
 *  client runs no SessionStart that publishes the checkout), with the code
 *  plane and the code scope on. */
export function sessionContextOn(env = process.env) {
  return claudeEntryInUse(env) && planeEnabled("code", env) && envSwitch("LOOM_MCP_CODE_SCOPE", true, env);
}

/** Whether the headers helper names the checkout's repository (X-Loom-Repo):
 *  Claude Code's plugin entry with the memory plane on, whatever the code
 *  scope says. Code mode lists no memory tool, so nothing would be hidden. */
export function repoContextOn(env = process.env) {
  return claudeEntryInUse(env) && planeEnabled("memory", env);
}

/** Whether SessionStart publishes the checkout context and the headers helper
 *  waits for it: for the code scope or for the repository header. */
export function projectContextOn(env = process.env) {
  return sessionContextOn(env) || repoContextOn(env);
}

/** The Codex plugin ships a fixed MCP entry (`plugin-defaults.json`), which
 *  the person may replace whole in Codex's own config; these scripts cannot
 *  read that, so under Codex nothing here reasons about the entry's URL. */
export function entryIsFixed() {
  return Boolean(pluginDefaults().server_url);
}

/** Whether the MCP header helper is given neither LOOM_API_KEY nor
 *  LOOM_API_KEY_FILE. Measured only for the entry of Claude Code's plugin,
 *  whose hooks run with CLAUDE_PLUGIN_ROOT; the status script's shell lacks
 *  it and passes what the hook saved as `plugin`. False for a hand-wired
 *  client, whose user-scope entry's helper keeps them, for Codex, which was
 *  not measured, and for an agent, whose tools send its own token. */
export function helperEnvHidden(env = process.env, plugin = Boolean(env.CLAUDE_PLUGIN_ROOT)) {
  return plugin && !entryIsFixed() && !agentMode(env);
}

/** Whether two control-plane bases name one server, including proxy prefixes,
 *  with the loopback spellings and trailing slashes folded: a token saved for
 *  `https://h/proxy/` is one for `https://h/proxy`. Unparsable values compare
 *  as strings. */
export function sameServer(a, b) {
  const base = (u) => {
    const parsed = new URL(parseEndpoint(`${normalizeUrl(u)}/mcp`).url);
    const host = parsed.hostname === "127.0.0.1" || parsed.hostname === "[::1]" ? "localhost" : parsed.hostname;
    return `${parsed.protocol}//${host}${parsed.port ? `:${parsed.port}` : ""}${parsed.pathname.slice(0, -4)}`;
  };
  try {
    return base(a) === base(b);
  } catch {
    return normalizeUrl(a) === normalizeUrl(b);
  }
}

/** One state file per installed plugin: the Codex copy of these scripts
 *  keeps its own, and never writes it (Codex passes no option). */
const PLUGIN_ROOT = fileURLToPath(new URL("..", import.meta.url));
const installStatePath = (tmp) => tmpStatePath("install", PLUGIN_ROOT, { tmp });

/** The SessionStart hook saves, for the status and setup scripts, what the
 *  agent's shell does not carry: the endpoint's URL and mode, the setting of
 *  the prompt's code pointers (`prompt_pack` alone: a session that turns the
 *  prompt's context off leaves the answer as it is), the `prompt_context`,
 *  `prompt_recall`, `native_memory`, `capture_review`, `local_first` and
 *  `pr_decisions` options as written, and whether Claude Code ran the hook as
 *  its plugin's.
 *  A session whose Claude entry is not in use removes a stale file. */
export function saveInstall(env = process.env, { tmp } = {}) {
  if (!claudeCodeHooks(env)) return;
  if (!claudeEntryInUse(env)) {
    removeFile(installStatePath(tmp));
    return;
  }
  const plugin = Boolean(env.CLAUDE_PLUGIN_ROOT);
  const endpoint = claudeEndpointOrNull(env);
  if (!endpoint) {
    writeJsonFile(installStatePath(tmp), { invalid: true, plugin });
    throw new EndpointError();
  }
  // The base the hooks use, the option's or the environment default's, so the
  // agent's shell reads the lookup their server answered.
  writeJsonFile(installStatePath(tmp), {
    url: endpoint.base,
    mode: endpoint.mode,
    plugin,
    pointers: promptPointersSetting(env),
    context: String(env.CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT || ""),
    recall: String(env.CLAUDE_PLUGIN_OPTION_PROMPT_RECALL || ""),
    native: String(env.CLAUDE_PLUGIN_OPTION_NATIVE_MEMORY || ""),
    review: String(env.CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW || ""),
    localFirst: String(env.CLAUDE_PLUGIN_OPTION_LOCAL_FIRST || ""),
    prDecisions: String(env.CLAUDE_PLUGIN_OPTION_PR_DECISIONS || ""),
  });
}

/** The primer's line for a LOOM_MODE the installed endpoint overrides: under
 *  Claude Code's plugin the endpoint's `mode` alone selects the planes. "" when
 *  the variable is unset or agrees, and under Codex, where it is the mode. The
 *  endpoint is never echoed: its query may hold a credential. */
export function endpointModeNotice(env = process.env) {
  if (!claudeEntryInUse(env)) return "";
  const asked = String(env.LOOM_MODE || "")
    .trim()
    .toLowerCase();
  if (!MODES.includes(asked)) return "";
  const mode = claudeEndpointOrNull(env)?.mode;
  if (!mode || asked === mode) return "";
  return (
    `Loom: LOOM_MODE=${asked} does not change this Claude Code install, whose MCP endpoint selects ${mode}; ` +
    "set the mode in server_url instead (`schema_profile=plugin&mode=memory` or `mode=code`, no mode for both)."
  );
}

/** The live or last saved Claude endpoint selects the mode, null for an
 *  invalid one. With nothing saved the hooks are hand-wired (the plugin's
 *  SessionStart always saves), and those, like Codex's, read LOOM_MODE. */
export function installMode(env = process.env, { tmp } = {}) {
  if (!claudeCodeHooks(env) || claudeEntryInUse(env)) return pluginMode(env);
  const saved = readJsonFile(installStatePath(tmp), {});
  if (saved.invalid) return null;
  return saved.mode || pluginMode(env);
}

/** The setting of the prompt's code pointers the last session's install
 *  had, `auto`, `on` or `off`; undefined when no session saved one. */
export function installPointers({ tmp } = {}) {
  const saved = readJsonFile(installStatePath(tmp), {}).pointers;
  return ["auto", "on", "off"].includes(saved) ? saved : undefined;
}

/** The saved `prompt_context` option, "" when no session saved one. The
 *  option alone: a session's LOOM_PROMPT_CONTEXT is that session's, and the
 *  status script's shell has its own. */
export function installContext({ tmp } = {}) {
  return String(readJsonFile(installStatePath(tmp), {}).context || "");
}

/** The saved `prompt_recall` option, "" when no session saved one. */
export function installRecall({ tmp } = {}) {
  return String(readJsonFile(installStatePath(tmp), {}).recall || "");
}

/** The saved `native_memory` option, "" when no session saved one. */
export function installNative({ tmp } = {}) {
  return String(readJsonFile(installStatePath(tmp), {}).native || "");
}

/** The saved `capture_review` option, "" when no session saved one. */
function installCaptureReview({ tmp } = {}) {
  return String(readJsonFile(installStatePath(tmp), {}).review || "");
}

/** The saved `local_first` option, "" when no session saved one. */
export function installLocalFirst({ tmp } = {}) {
  return String(readJsonFile(installStatePath(tmp), {}).localFirst || "");
}

/** The saved `pr_decisions` option, "" when no session saved one. */
export function installPrDecisions({ tmp } = {}) {
  return String(readJsonFile(installStatePath(tmp), {}).prDecisions || "");
}

/** Whether the coding plugins offer a PR's decisions block after `gh pr
 *  create` or `gh pr edit` on this install, and which switch says so:
 *  LOOM_PR_DECISIONS, then `pr_decisions` in ~/.loom/config.json, then the
 *  `pr_decisions` plugin option; on by default. A value that is no on or off
 *  word is left to the next. */
export function prDecisionsSetting(env = process.env, config = loomConfig()) {
  for (const [on, source] of [
    [envSwitch("LOOM_PR_DECISIONS", null, env), "LOOM_PR_DECISIONS"],
    [envSwitch("pr_decisions", null, config), "~/.loom/config.json"],
    [envSwitch("CLAUDE_PLUGIN_OPTION_PR_DECISIONS", null, env), "plugin option"],
  ]) {
    if (on !== null) return { on, source };
  }
  return { on: true, source: "default" };
}

/** The environment a script in the agent's shell reads capture review's
 *  switch from: the shell's, with the option the last session saved standing
 *  in for the one that reaches hooks alone. */
export function captureReviewEnv(env = process.env, { tmp } = {}) {
  return {
    ...env,
    CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW: env.CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW || installCaptureReview({ tmp }),
  };
}

/** Whether Claude Code ran the last SessionStart hook as its plugin's. */
export function ranAsPlugin({ tmp } = {}) {
  return readJsonFile(installStatePath(tmp), {}).plugin === true;
}

/** The saved install URL, "" when no session saved one. */
export function installServerUrl({ tmp } = {}) {
  const saved = readJsonFile(installStatePath(tmp), {});
  if (saved.invalid) throw new EndpointError();
  return String(saved.url || "");
}

/** The hooks' server (`resolveServerUrl`) as a script in the agent's shell
 *  knows it: the base of Claude Code's endpoint where its entry is in use,
 *  else the base the plugin's SessionStart saved, which stands in for the
 *  option that reaches hooks alone. With nothing saved the hooks are
 *  hand-wired or Codex's, and their server is `resolveServerUrl`'s. The
 *  repository lookup the hooks cached is the one this server answered. */
export function hooksServerUrl({ tmp } = {}) {
  if (claudeEntryInUse()) return claudeEndpoint().base;
  return installServerUrl({ tmp }) || resolveServerUrl();
}

/** For a command run from the agent's shell under Claude Code's plugin (a job
 *  replay, the status script): set LOOM_BASE_URL and LOOM_MODE to the base and mode
 *  the last SessionStart saved, so every lookup in this process, `resolveServerUrl`
 *  and `planeEnabled` included, reaches the hooks' server and runs their planes: a
 *  replay in a code-mode install captures no memory. A no-op where the entry is in
 *  use (the hooks' own copies) and with nothing saved (a hand-wired client); throws
 *  EndpointError for a saved invalid endpoint. */
export function useHooksServer({ tmp } = {}) {
  if (claudeEntryInUse() || !claudeCodeHooks()) return;
  const saved = installServerUrl({ tmp });
  if (!saved) return;
  useHooksBase(saved);
  process.env.LOOM_MODE = installMode(process.env, { tmp });
}

/** The server the status script checks under Claude Code: the one the MCP
 *  entry calls, with the saved install URL standing in for the option the
 *  agent's shell lacks. (Under Codex the script checks the hooks' server,
 *  `resolveServerUrl`, and decides that itself.) */
export function statusServerUrl({ tmp } = {}) {
  if (claudeEntryInUse()) return claudeEndpoint().base;
  return installServerUrl({ tmp }) || mcpServerUrl();
}

/** The token the hooks were given and the helper may not see: LOOM_API_KEY,
 *  else the install option, else `keyFileToken`. */
function givenToken(env, keyFileToken = "") {
  return String(env.LOOM_API_KEY || "").trim() || String(env.CLAUDE_PLUGIN_OPTION_TOKEN || "").trim() || keyFileToken;
}

/** What a run would do, without doing it: {write, url, reason}. `url` is
 *  the server the token is for, "" when nothing names one. `fileToken` is
 *  the content of the token file the helper reads. `envHidden`
 *  (`helperEnvHidden`): LOOM_API_KEY and `keyFileToken`, the content of the
 *  file LOOM_API_KEY_FILE names, are saved like the option; where the helper
 *  reads LOOM_API_KEY itself, it rules the option out. Writes nothing; under Claude
 *  Code's entry an invalid endpoint throws EndpointError. */
export function planMaterialize(env, { configExists, configToken, fileToken, keyFileToken = "", envHidden = false }) {
  if (!givenToken(env, keyFileToken)) return { write: false, reason: "no token to save" };
  if (!envHidden && String(env.LOOM_API_KEY || "").trim()) return { write: false, reason: "LOOM_API_KEY set" };
  if (String(configToken || "").trim()) return { write: false, reason: "config has a token" };
  if (String(fileToken || "").trim()) return { write: false, reason: "token file has a token" };
  const url = namedServerUrl(env);
  return { write: true, url, reason: configExists ? "config lacks a token" : "no config" };
}

/** A saved control-plane base safe to display, without a trailing slash, so
 *  the endpoint the notice suggests from it has no empty path segment; "" when
 *  invalid. */
export function savedServerLabel(value) {
  const saved = normalizeUrl(value);
  if (!saved || saved.includes("?") || saved.includes("#")) return "";
  try {
    parseEndpoint(`${saved}/mcp`);
    return saved;
  } catch {
    return "";
  }
}

/** The token in the token file at `path`; "" when it is missing or empty. */
function readTokenFile(path) {
  try {
    return readFileSync(path, "utf8").trim();
  } catch {
    return "";
  }
}

/** The token Claude Code's helper sends: the config's, else the one in
 *  ~/.loom/token (LOOM_API_KEY_FILE is kept from it too); "" with neither. */
export function helperToken(configToken, fileToken = readTokenFile(loomTokenPath({}))) {
  return String(configToken || "").trim() || fileToken;
}

/** The primer line when Claude Code's MCP header helper will not send the
 *  token the session was given. With that token in LOOM_API_KEY, or in the
 *  file LOOM_API_KEY_FILE names, and not saved (`plan.helperFinds`), the
 *  helper sends another saved token, no bearer for a saved one that is not
 *  printable ASCII, or none, and the fix is to save that token, once it is
 *  corrected when no header carries it (`plan.givenRefused`). Otherwise,
 *  when the config's token was saved for another server
 *  than the MCP entry calls, which refuses it: no notice when this hook has
 *  just written the config's token itself, when the config names no server,
 *  or when no header carries that token (`plan.configRefused`), which the
 *  helper sends to no server. That remedy depends on whether anything named
 *  the entry's server: when nothing did, the entry fell back to localhost and
 *  the fix is to name the config's server. Pure; never holds a token. */
export function installTokenNotice(plan, env = process.env) {
  if (plan.helperFinds) {
    const config = loomConfigPath(env);
    const name = String(env.LOOM_API_KEY || "").trim() ? "LOOM_API_KEY" : "LOOM_API_KEY_FILE";
    const found = {
      another: "send another token saved there",
      refused: "send no bearer: the token saved there is not printable ASCII",
      no: "find no token there",
    }[plan.helperFinds];
    const fix = plan.givenRefused ? `correct the ${name} token, then save it` : `save the ${name} token`;
    return redactSecrets(
      `Loom: the hooks use ${name}, which Claude Code does not pass to the loom MCP tools. The tools ` +
        `read ${config}, then ${loomTokenPath({})}, and ${found}. Tell the user once: ${fix} ` +
        `as \`token\` in ${config} and restart Claude Code.`,
    );
  }
  if (plan.write || !plan.configHasToken || plan.configRefused) return "";
  const saved = String(plan.configUrl || "").trim();
  const inUse = mcpServerUrl(env);
  if (!saved || sameServer(saved, inUse)) return "";
  const displaySaved = savedServerLabel(saved);
  if (!displaySaved) {
    return redactSecrets(
      `Loom: ${loomConfigPath(env)} holds a token saved for an invalid server URL. Correct its URL and token to match ${inUse}, then restart.`,
    );
  }
  const where = `Loom: ${loomConfigPath(env)} holds a token saved for ${displaySaved}, which the loom MCP tools send to `;
  if (!namedServerUrl(env)) {
    return redactSecrets(
      `${where}${inUse}, the MCP entry's default, since nothing names its server. Point the entry at ` +
        `${displaySaved}: install with --config "server_url=${displaySaved}/mcp?toolset=coding&schema_profile=plugin", or export LOOM_BASE_URL=${displaySaved}, and restart.`,
    );
  }
  return redactSecrets(
    `${where}${inUse}. If the loom tools fail to connect, put a ${inUse} token in that file and restart.`,
  );
}

/** Save the session's token for the helper when the plan says so. `envHidden`
 *  is `helperEnvHidden`'s answer: with it the token file is the one the
 *  helper reads, and the one LOOM_API_KEY_FILE names holds a token to save. */
export function applyPluginOptions(env = process.env, paths = {}, { envHidden = false } = {}) {
  const configPath = paths.configPath || loomConfigPath(env);
  const fileToken = readTokenFile(paths.tokenPath || loomTokenPath(envHidden ? {} : env));
  const keyFileToken = envHidden && env.LOOM_API_KEY_FILE ? readTokenFile(env.LOOM_API_KEY_FILE) : "";
  const configExists = existsSync(configPath);
  const existing = readConfigFile(configPath);
  const plan = planMaterialize(env, {
    configExists,
    configToken: existing.token,
    fileToken,
    keyFileToken,
    envHidden,
  });
  plan.configUrl = String(existing.url || "").trim();
  const configToken = String(existing.token || "").trim();
  plan.configHasToken = Boolean(configToken);
  // No header carries the config's token: the helper sends it to no server.
  plan.configRefused = Boolean(tokenRefusal(configToken, "config"));
  // For the notice, the token the helper is not given: LOOM_API_KEY, else the
  // named file's unless the option outranks it for the hooks. "another" token
  // is what the helper sends in its place, a "refused" one is saved there and
  // no header carries it, or "no" token. `givenRefused`: no header carries
  // the hooks' own token either, so the notice asks for a corrected one.
  const key = String(env.LOOM_API_KEY || "").trim();
  const option = String(env.CLAUDE_PLUGIN_OPTION_TOKEN || "").trim();
  const hidden = envHidden ? key || (option ? "" : keyFileToken) : "";
  const sends = helperToken(existing.token, fileToken);
  let finds = "";
  if (hidden && sends !== hidden) finds = !sends ? "no" : tokenRefusal(sends, "config") ? "refused" : "another";
  const told = { helperFinds: finds, givenRefused: Boolean(tokenRefusal(hidden, "env")) };
  if (!plan.write) return { ...plan, ...told };
  try {
    // The token goes in beside the server named for it, over a url another
    // install left: the notice and the status check read them as a pair. A
    // url the file already holds stays when nothing names a server.
    const patch = { token: givenToken(env, keyFileToken) };
    if (plan.url) patch.url = plan.url;
    writeConfigMerged(configPath, patch);
    return { ...plan, path: configPath };
  } catch (e) {
    return { write: false, reason: `write failed: ${e && e.code ? e.code : "error"}`, ...told };
  }
}
