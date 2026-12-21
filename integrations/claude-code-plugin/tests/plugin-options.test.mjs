// The token the hooks are given (LOOM_API_KEY, the install option, the file
// LOOM_API_KEY_FILE names) is written once to ~/.loom/config.json for the
// header helper, which Claude Code gives none of them.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { resolveServerUrl, useHooksBase } from "../lib/loom-client.mjs";
import { INVISIBLE_RANGES } from "../lib/invisible-ranges.mjs";
import os from "node:os";
import path from "node:path";
import {
  applyPluginOptions,
  captureReviewEnv,
  helperEnvHidden,
  endpointModeNotice,
  useHooksServer,
  hooksServerUrl,
  installContext,
  installMode,
  installNative,
  installPointers,
  installRecall,
  installServerUrl,
  installTokenNotice,
  mcpServerUrl,
  planMaterialize,
  ranAsPlugin,
  sameServer,
  saveInstall,
  statusServerUrl,
} from "../lib/plugin-options.mjs";
import { assertMode } from "./host-env.mjs";

function tmp() {
  return fs.mkdtempSync(path.join(os.tmpdir(), "loom-opts-"));
}

test("helperEnvHidden: only where Claude Code ran the hook as its plugin's, and not for an agent", () => {
  assert.equal(helperEnvHidden({ CLAUDE_PLUGIN_ROOT: "/plugin" }), true);
  // a hand-wired client (hooks.generic.json) and Codex get no CLAUDE_PLUGIN_ROOT
  assert.equal(helperEnvHidden({}), false);
  assert.equal(helperEnvHidden({ LOOM_CLIENT: "claude-code" }), false);
  const agent = { LOOM_CLIENT_ID: "ci", LOOM_WORKLOAD_TOKEN: "proof" };
  assert.equal(helperEnvHidden({ CLAUDE_PLUGIN_ROOT: "/plugin", ...agent }), false);
  // the status script's shell lacks the variable: what the hook saved stands in
  assert.equal(helperEnvHidden({}, true), true);
  assert.equal(helperEnvHidden(agent, true), false);
});

test("planMaterialize: only when no token is saved, and LOOM_API_KEY only where the helper lacks it", () => {
  assert.equal(planMaterialize({}, { configExists: false, fileToken: "" }).write, false);
  assert.equal(
    planMaterialize({ CLAUDE_PLUGIN_OPTION_TOKEN: "t", LOOM_API_KEY: "e" }, { configExists: false, fileToken: "" })
      .reason,
    "LOOM_API_KEY set",
  );
  assert.equal(
    planMaterialize({ LOOM_API_KEY: "e" }, { configExists: false, fileToken: "" }).reason,
    "LOOM_API_KEY set",
  );
  const hidden = { configExists: false, fileToken: "", envHidden: true };
  assert.deepEqual(planMaterialize({ LOOM_API_KEY: "e", LOOM_BASE_URL: "https://h/" }, hidden), {
    write: true,
    url: "https://h/",
    reason: "no config",
  });
  assert.equal(planMaterialize({ LOOM_API_KEY: "  " }, hidden).reason, "no token to save");
  assert.equal(planMaterialize({ LOOM_API_KEY: "e" }, { ...hidden, configToken: "c" }).reason, "config has a token");
  assert.equal(planMaterialize({ LOOM_API_KEY: "e" }, { ...hidden, fileToken: "f" }).reason, "token file has a token");
  // the file LOOM_API_KEY_FILE names is a token to save, after the variable and the option
  assert.equal(planMaterialize({}, { ...hidden, keyFileToken: "k" }).write, true);
  assert.equal(planMaterialize({}, { ...hidden, keyFileToken: "k", fileToken: "f" }).reason, "token file has a token");
  assert.equal(
    planMaterialize({ CLAUDE_PLUGIN_OPTION_TOKEN: "t" }, { configExists: true, configToken: "c", fileToken: "" })
      .reason,
    "config has a token",
  );
  assert.equal(
    planMaterialize({ CLAUDE_PLUGIN_OPTION_TOKEN: "t" }, { configExists: false, fileToken: "f" }).reason,
    "token file has a token",
  );
  const p = planMaterialize(
    { CLAUDE_PLUGIN_OPTION_TOKEN: "t", CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://h/mcp?toolset=coding" },
    { configExists: false, fileToken: "" },
  );
  assert.deepEqual(p, { write: true, url: "https://h", reason: "no config" });
  // the url saved beside the token is the MCP entry's: the option outranks LOOM_BASE_URL
  assert.equal(
    planMaterialize(
      {
        CLAUDE_PLUGIN_OPTION_TOKEN: "t",
        LOOM_BASE_URL: "https://env",
        CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://opt/mcp?toolset=coding",
      },
      { configExists: false, fileToken: "" },
    ).url,
    "https://opt",
  );
});

test("applyPluginOptions writes token + url once, 0600, merging other keys", () => {
  const dir = tmp();
  const configPath = path.join(dir, ".loom", "config.json");
  const tokenPath = path.join(dir, ".loom", "token");
  const env = {
    CLAUDE_PLUGIN_OPTION_TOKEN: "opt.tok",
    CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://loom.test/mcp?toolset=coding",
  };
  const r1 = applyPluginOptions(env, { configPath, tokenPath });
  assert.equal(r1.write, true);
  const written = JSON.parse(fs.readFileSync(configPath, "utf8"));
  assert.deepEqual(written, { token: "opt.tok", url: "https://loom.test" });
  assertMode(configPath, 0o600);
  // second run: the config now has a token → nothing written; the saved url rides along
  const r2 = applyPluginOptions(env, { configPath, tokenPath });
  assert.equal(r2.reason, "config has a token");
  assert.equal(r2.configUrl, "https://loom.test");
  assert.equal(r2.configHasToken, true);
  // a config with other keys but no token is merged; the url follows the token it is for
  fs.writeFileSync(configPath, JSON.stringify({ namespace: "keep", url: "https://mine" }));
  const r3 = applyPluginOptions(env, { configPath, tokenPath });
  assert.equal(r3.write, true);
  assert.deepEqual(JSON.parse(fs.readFileSync(configPath, "utf8")), {
    namespace: "keep",
    url: "https://loom.test",
    token: "opt.tok",
  });
  // nothing names a server: the token goes in and the url the file holds stays
  fs.writeFileSync(configPath, JSON.stringify({ url: "https://mine" }));
  const r4 = applyPluginOptions({ CLAUDE_PLUGIN_OPTION_TOKEN: "opt.tok" }, { configPath, tokenPath });
  assert.equal(r4.write, true);
  assert.equal(r4.url, "");
  assert.deepEqual(JSON.parse(fs.readFileSync(configPath, "utf8")), { url: "https://mine", token: "opt.tok" });
  // a token file present → not written
  fs.unlinkSync(configPath);
  fs.writeFileSync(tokenPath, "file.tok\n");
  assert.equal(applyPluginOptions(env, { configPath, tokenPath }).reason, "token file has a token");
  assert.equal(fs.existsSync(configPath), false);
});

test("applyPluginOptions saves LOOM_API_KEY where the helper lacks it, and never over a saved token", () => {
  const dir = tmp();
  const configPath = path.join(dir, ".loom", "config.json");
  const tokenPath = path.join(dir, ".loom", "token");
  const paths = { configPath, tokenPath };
  const env = { LOOM_API_KEY: "env.tok", CLAUDE_PLUGIN_OPTION_TOKEN: "opt.tok", LOOM_BASE_URL: "https://loom.test" };
  // the helper reads the variable itself (Codex, an agent): nothing is written or said
  const seen = applyPluginOptions(env, paths);
  assert.equal(seen.reason, "LOOM_API_KEY set");
  assert.equal(seen.helperFinds, "");
  assert.equal(fs.existsSync(configPath), false);
  // Claude Code's helper lacks it: the hooks' token (the variable outranks the option) is saved
  const saved = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(saved.write, true);
  assert.equal(JSON.stringify(saved).includes("env.tok"), false, "the plan holds no token");
  assert.deepEqual(JSON.parse(fs.readFileSync(configPath, "utf8")), { token: "env.tok", url: "https://loom.test" });
  assertMode(configPath, 0o600);
  assertMode(path.dirname(configPath), 0o700);
  // the next session finds that token saved: nothing to write or say
  const again = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(again.reason, "config has a token");
  assert.equal(again.helperFinds, "");
  // a rotated variable never replaces the saved token: the helper sends another one
  const rotated = applyPluginOptions({ ...env, LOOM_API_KEY: "new.tok" }, paths, { envHidden: true });
  assert.equal(rotated.helperFinds, "another");
  assert.equal(JSON.parse(fs.readFileSync(configPath, "utf8")).token, "env.tok");
  // a token file stands: the same token there is what the helper sends, another one is named
  fs.unlinkSync(configPath);
  fs.writeFileSync(tokenPath, "env.tok\n");
  assert.equal(applyPluginOptions(env, paths, { envHidden: true }).helperFinds, "");
  fs.writeFileSync(tokenPath, "file.tok\n");
  const beside = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(beside.reason, "token file has a token");
  assert.equal(beside.helperFinds, "another");
  assert.equal(fs.existsSync(configPath), false);
  // an empty token file holds nothing for the helper: the token is saved
  fs.writeFileSync(tokenPath, "\n");
  assert.equal(applyPluginOptions(env, paths, { envHidden: true }).write, true);
  assert.equal(JSON.parse(fs.readFileSync(configPath, "utf8")).token, "env.tok");
  fs.unlinkSync(configPath);
  // a write that fails leaves the helper without a token, and says so
  fs.unlinkSync(tokenPath);
  fs.mkdirSync(configPath);
  const failed = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(failed.write, false);
  assert.match(failed.reason, /^write failed/);
  assert.equal(failed.helperFinds, "no");
});

test("applyPluginOptions reads the token file the helper reads, not the one LOOM_API_KEY_FILE names", () => {
  const dir = tmp();
  const configPath = path.join(dir, ".loom", "config.json");
  const named = path.join(dir, "secret");
  fs.writeFileSync(named, "env.tok\n");
  const env = { LOOM_API_KEY: "env.tok", LOOM_API_KEY_FILE: named, LOOM_CONFIG_FILE: configPath };
  // Claude Code keeps LOOM_API_KEY_FILE from the helper too: that file saves the helper nothing
  const saved = applyPluginOptions(env, {}, { envHidden: true });
  assert.equal(saved.write, true);
  assert.equal(JSON.parse(fs.readFileSync(configPath, "utf8")).token, "env.tok");
  // where the helper is given the variables, the named file is a saved token
  fs.unlinkSync(configPath);
  const option = { CLAUDE_PLUGIN_OPTION_TOKEN: "opt.tok", LOOM_API_KEY_FILE: named, LOOM_CONFIG_FILE: configPath };
  assert.equal(applyPluginOptions(option).reason, "token file has a token");
  assert.equal(fs.existsSync(configPath), false);
});

test("applyPluginOptions saves the token of the file LOOM_API_KEY_FILE names where the helper lacks it", () => {
  const dir = tmp();
  const configPath = path.join(dir, ".loom", "config.json");
  const tokenPath = path.join(dir, ".loom", "token");
  const paths = { configPath, tokenPath };
  const named = path.join(dir, "secret");
  fs.writeFileSync(named, "key.tok\n");
  const env = { LOOM_API_KEY_FILE: named, LOOM_BASE_URL: "https://loom.test" };
  // the helper reads the named file itself: nothing to save
  assert.equal(applyPluginOptions(env, paths).reason, "no token to save");
  assert.equal(fs.existsSync(configPath), false);
  // a token file the helper reads stands, and the primer names the other token it sends
  fs.mkdirSync(path.dirname(tokenPath));
  fs.writeFileSync(tokenPath, "file.tok\n");
  const beside = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(beside.reason, "token file has a token");
  assert.equal(beside.helperFinds, "another");
  assert.ok(installTokenNotice(beside, env).includes("the hooks use LOOM_API_KEY_FILE, which Claude Code"));
  assert.ok(installTokenNotice(beside, env).includes("save the LOOM_API_KEY_FILE token as `token` in"));
  // the option outranks the named file in the hooks' lookup: the file's token is not theirs
  const option = applyPluginOptions({ ...env, CLAUDE_PLUGIN_OPTION_TOKEN: "opt.tok" }, paths, { envHidden: true });
  assert.equal(option.helperFinds, "");
  fs.unlinkSync(tokenPath);
  // nothing saved: the named file's token goes where the helper reads
  const saved = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(saved.write, true);
  assert.equal(JSON.stringify(saved).includes("key.tok"), false, "the plan holds no token");
  assert.deepEqual(JSON.parse(fs.readFileSync(configPath, "utf8")), { token: "key.tok", url: "https://loom.test" });
  assertMode(configPath, 0o600);
  // the saved copy is never replaced: once the file changes, the primer says the helper sends another token
  fs.writeFileSync(named, "new.tok\n");
  const rotated = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(rotated.reason, "config has a token");
  assert.equal(rotated.helperFinds, "another");
  assert.equal(JSON.parse(fs.readFileSync(configPath, "utf8")).token, "key.tok");
  const stale = installTokenNotice(rotated, { ...env, LOOM_CONFIG_FILE: configPath });
  assert.ok(stale.includes("the hooks use LOOM_API_KEY_FILE, which Claude Code"), stale);
  assert.ok(stale.includes(`save the LOOM_API_KEY_FILE token as \`token\` in ${configPath}`), stale);
  assert.equal(/key\.tok|new\.tok/.test(stale), false);
  // the option outranks both for the hooks: the named file is not compared
  const optioned = { ...env, CLAUDE_PLUGIN_OPTION_TOKEN: "opt.tok" };
  assert.equal(applyPluginOptions(optioned, paths, { envHidden: true }).helperFinds, "");
  // the same token in both: nothing to say
  fs.writeFileSync(named, "key.tok\n");
  assert.equal(applyPluginOptions(env, paths, { envHidden: true }).helperFinds, "");
  // an unreadable or empty named file holds no token
  assert.equal(
    applyPluginOptions({ LOOM_API_KEY_FILE: path.join(dir, "absent") }, {}, { envHidden: true }).reason,
    "no token to save",
  );
});

test("installTokenNotice: LOOM_API_KEY the helper will not send", () => {
  const env = { LOOM_API_KEY: "env.tok", LOOM_CONFIG_FILE: "/h/.loom/config.json" };
  const other = installTokenNotice({ write: false, reason: "config has a token", helperFinds: "another" }, env);
  assert.ok(other.includes("which Claude Code does not pass to the loom MCP tools"), other);
  assert.ok(other.includes("read /h/.loom/config.json, then "), other);
  assert.ok(other.includes("and send another token saved there."), other);
  assert.ok(other.includes("save the LOOM_API_KEY token as `token` in /h/.loom/config.json and restart"), other);
  const none = installTokenNotice({ write: false, reason: "write failed: EACCES", helperFinds: "no" }, env);
  assert.ok(none.includes("and find no token there."), none);
  assert.equal((other + none).includes("env.tok"), false);
});

test("installTokenNotice: when the helper will send a config token saved for another server", () => {
  const stale = { write: false, reason: "no option", configUrl: "https://old", configHasToken: true };
  const named = { CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://new/mcp?toolset=coding" };
  const line = installTokenNotice(stale, named);
  assert.ok(line.includes("saved for https://old, which the loom MCP tools send to https://new."), line);
  assert.ok(line.includes("put a https://new token in that file"), line);
  // LOOM_BASE_URL names the entry's server too
  assert.ok(installTokenNotice(stale, { LOOM_BASE_URL: "https://new" }).includes("send to https://new."));
  // with a token option the skip reason differs; the same config still misleads the helper
  assert.ok(installTokenNotice({ ...stale, reason: "config has a token" }, named).includes("https://old"));
  // nothing names the entry's server: it fell back to localhost, and the fix is to name the config's server
  const fallback = installTokenNotice(stale, {});
  assert.ok(fallback.includes("send to http://localhost:7777, the MCP entry's default"), fallback);
  assert.ok(
    fallback.includes(
      '--config "server_url=https://old/mcp?toolset=coding&schema_profile=plugin", or export LOOM_BASE_URL=https://old',
    ),
    fallback,
  );
  assert.equal(fallback.includes("localhost:7777 token"), false);
  assert.equal(installTokenNotice({ ...stale, configUrl: "https://new" }, named), "");
  assert.equal(installTokenNotice({ ...stale, configUrl: "" }, named), "");
  assert.equal(installTokenNotice({ ...stale, configHasToken: false }, named), "");
  // a config token no header carries is sent to no server
  assert.equal(installTokenNotice({ ...stale, configRefused: true }, named), "");
  assert.equal(line.includes("LOOM_API_KEY"), false, "the helper is not given the variable");
  // the helper sends the config's token whatever LOOM_API_KEY holds
  assert.ok(installTokenNotice(stale, { ...named, LOOM_API_KEY: "e" }).includes("send to https://new."));
  // the hook has just written the install token into the config: that token is the right one
  assert.equal(installTokenNotice({ ...stale, write: true, reason: "config lacks a token" }, named), "");
});

test("mcpServerUrl follows the MCP entry: the option, then LOOM_BASE_URL, then localhost", () => {
  assert.equal(
    mcpServerUrl({ CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://opt/mcp?toolset=coding", LOOM_BASE_URL: "https://env" }),
    "https://opt",
  );
  assert.equal(mcpServerUrl({ LOOM_BASE_URL: "https://env/" }), "https://env/");
  assert.equal(mcpServerUrl({}), "http://localhost:7777");
});

test("sameServer compares proxy paths and folds the loopback spellings and trailing slashes", () => {
  assert.equal(sameServer("http://127.0.0.1:7777/proxy/", "http://localhost:7777/proxy/"), true);
  assert.equal(sameServer("https://a.example/", "https://A.example/"), true);
  assert.equal(sameServer("https://a.example", "https://a.example/"), true);
  assert.equal(sameServer("https://a.example/proxy", "https://a.example/proxy/"), true);
  assert.equal(sameServer("https://a.example/proxy", "https://a.example/other"), false);
  assert.equal(sameServer("https://a.example", "https://a.example:8443"), false);
  assert.equal(sameServer("https://a.example", "http://a.example"), false);
  assert.equal(sameServer("not a url", "not a url/"), true); // unparsable: string compare
  assert.equal(sameServer("", "http://localhost:7777"), false);
});

const ENDPOINT_ENV = {
  CLAUDE_PLUGIN_ROOT: "/plugin",
  CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://loom.test/mcp?toolset=coding",
};

test("the hook saves the setting of the prompt's code pointers, for the setup script", () => {
  const state = { tmp: tmp() };
  try {
    assert.equal(installPointers(state), undefined, "no session saved an install");
    saveInstall(ENDPOINT_ENV, state);
    assert.equal(installPointers(state), "auto", "auto by default");
    saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "auto" }, state);
    assert.equal(installPointers(state), "auto");
    // `true` and `false` read as `on` and `off`.
    saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "false" }, state);
    assert.equal(installPointers(state), "off");
    saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "true" }, state);
    assert.equal(installPointers(state), "on");
    // Turning off everything a prompt gets, by the option or for one session, is not a
    // change of the pointers setting: the answer the committed block follows stays.
    for (const silenced of [{ CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" }, { LOOM_PROMPT_CONTEXT: "off" }]) {
      saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "true", ...silenced }, state);
      assert.equal(installPointers(state), "on");
    }
    // the environment outranks the option, as for the hooks
    saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "true", LOOM_PROMPT_PACK: "off" }, state);
    assert.equal(installPointers(state), "off");
    // a hand-wired hook saves nothing: the setup script reads the environment itself
    saveInstall({ LOOM_PROMPT_PACK: "on" }, state);
    assert.equal(installPointers(state), undefined);
  } finally {
    fs.rmSync(state.tmp, { recursive: true, force: true });
  }
});

test("the token mismatch notice names the saved base without its trailing slash, and a trailing slash is no other server", () => {
  const dir = tmp();
  const configPath = path.join(dir, "config.json");
  try {
    for (const [saved, configured, warns] of [
      ["https://loom.test/proxy/", "https://loom.test/proxy", false],
      ["https://loom.test/proxy", "https://loom.test/proxy/", false],
      ["https://loom.test/", "https://loom.test", false],
      ["https://loom.test/proxy/", "https://loom.test/other", true],
    ]) {
      fs.writeFileSync(configPath, JSON.stringify({ url: saved, token: "cfg.tok" }));
      const env = { LOOM_CLIENT: "claude-code", CLAUDE_PLUGIN_OPTION_SERVER_URL: `${configured}/mcp` };
      const plan = applyPluginOptions(env, { configPath, tokenPath: path.join(dir, "absent-token") });
      assert.equal(plan.configUrl, saved);
      const notice = installTokenNotice(plan, env);
      if (!warns) {
        assert.equal(notice, "", `${saved} ${configured}`);
        continue;
      }
      assert.ok(notice.includes(`saved for ${saved.replace(/\/+$/, "")},`), notice);
      assert.ok(notice.includes(`send to ${configured}.`), notice);
      assert.ok(!notice.includes("//mcp"), notice);
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("the hook saves the prompt_context option as written, for the status script's pointers check", () => {
  const state = { tmp: tmp() };
  try {
    assert.equal(installContext(state), "", "no session saved an install");
    saveInstall(ENDPOINT_ENV, state);
    assert.equal(installContext(state), "");
    saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" }, state);
    assert.equal(installContext(state), "false");
    // The option, not the variable: one session's LOOM_PROMPT_CONTEXT is not another's,
    // and the status script's shell has its own.
    saveInstall({ ...ENDPOINT_ENV, LOOM_PROMPT_CONTEXT: "off" }, state);
    assert.equal(installContext(state), "");
    // a hand-wired hook saves nothing: the script reads the environment itself
    saveInstall({ LOOM_PROMPT_CONTEXT: "off" }, state);
    assert.equal(installContext(state), "");
  } finally {
    fs.rmSync(state.tmp, { recursive: true, force: true });
  }
});

test("a script in the agent's shell names the hooks' server: the saved endpoint, else theirs", () => {
  const state = { tmp: tmp() };
  const saved = {
    base: process.env.LOOM_BASE_URL,
    option: process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL,
    config: process.env.LOOM_CONFIG_FILE,
  };
  try {
    delete process.env.LOOM_BASE_URL;
    delete process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL;
    // Nothing saved or set: the hooks' own default.
    assert.equal(hooksServerUrl(state), "http://localhost:7777");
    // LOOM_BASE_URL is the hooks' server where no endpoint was saved.
    process.env.LOOM_BASE_URL = "https://env.example/";
    assert.equal(hooksServerUrl(state), "https://env.example");
    // The option reaches hooks alone; the endpoint the SessionStart hook saved stands in
    // for it and outranks LOOM_BASE_URL, as the endpoint does for the hooks.
    saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://install.example/mcp" }, state);
    assert.equal(hooksServerUrl(state), "https://install.example");
    // Without the option the hooks use the default endpoint, never config.json's url,
    // and so does the shell.
    delete process.env.LOOM_BASE_URL;
    const config = path.join(state.tmp, "config.json");
    fs.writeFileSync(config, JSON.stringify({ url: "https://team.example", token: "cfg.tok" }));
    process.env.LOOM_CONFIG_FILE = config;
    saveInstall({ CLAUDE_PLUGIN_ROOT: "/plugin" }, state);
    assert.equal(hooksServerUrl(state), "http://localhost:7777");
  } finally {
    for (const [name, value] of [
      ["LOOM_BASE_URL", saved.base],
      ["CLAUDE_PLUGIN_OPTION_SERVER_URL", saved.option],
      ["LOOM_CONFIG_FILE", saved.config],
    ]) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
    fs.rmSync(state.tmp, { recursive: true, force: true });
  }
});

test("saved install options keep the endpoint mode and prompt pointers independent", () => {
  const state = { tmp: tmp() };
  const env = {
    CLAUDE_PLUGIN_ROOT: "/plugin",
    CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://loom.test/proxy/mcp?toolset=coding&schema_profile=plugin&mode=code",
  };
  try {
    assert.equal(installPointers(state), undefined);
    assert.equal(installRecall(state), "", "no session saved an install");
    assert.equal(installNative(state), "");
    saveInstall(env, state);
    assert.equal(installPointers(state), "auto");
    assert.equal(installMode({}, state), "code");
    assert.equal(installServerUrl(state), "https://loom.test/proxy");

    const enabled = { ...env, CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "on" };
    saveInstall(enabled, state);
    assert.equal(installPointers(state), "on");
    assert.equal(installMode({}, state), "code");
    // The option, not the variable: the status script's shell has the variable itself.
    saveInstall(
      {
        ...enabled,
        LOOM_PROMPT_PACK: "off",
        CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "always",
        CLAUDE_PLUGIN_OPTION_NATIVE_MEMORY: "both",
      },
      state,
    );
    assert.equal(installPointers(state), "off");
    assert.equal(installRecall(state), "always");
    assert.equal(installNative(state), "both");
    assert.equal(installMode({}, state), "code");

    saveInstall({ ...enabled, LOOM_PROMPT_RECALL: "on", LOOM_NATIVE_MEMORY: "both" }, state);
    assert.equal(installRecall(state), "");
    assert.equal(installNative(state), "", "the option, not the variable");
    assert.throws(() => saveInstall({ ...enabled, CLAUDE_PLUGIN_OPTION_SERVER_URL: "not an endpoint" }, state), {
      name: "EndpointError",
    });
    assert.equal(installMode({}, state), null);
    assert.equal(installPointers(state), undefined);
    saveInstall({ LOOM_PROMPT_PACK: "on" }, state);
    assert.equal(installPointers(state), undefined);
  } finally {
    fs.rmSync(state.tmp, { recursive: true, force: true });
  }
});

test("the hook saves the install URL and whether it ran as the plugin's for the status script", () => {
  const state = { tmp: tmp() };
  const baseUrl = process.env.LOOM_BASE_URL;
  try {
    assert.equal(installServerUrl(state), "");
    assert.equal(ranAsPlugin(state), false);
    saveInstall({ CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://b/mcp?toolset=coding" }, state);
    assert.equal(installServerUrl(state), "https://b");
    assert.equal(ranAsPlugin(state), false);
    // the MCP entry's order: the saved option first, then LOOM_BASE_URL
    process.env.LOOM_BASE_URL = "https://env/";
    assert.equal(statusServerUrl(state), "https://b");
    // the plugin's hook without the option: the default endpoint's base, and the record that it ran
    saveInstall({ CLAUDE_PLUGIN_ROOT: "/plugin" }, state);
    assert.equal(installServerUrl(state), "http://localhost:7777");
    assert.equal(ranAsPlugin(state), true);
    // a hand-wired hook with neither removes the file
    saveInstall({}, state);
    assert.deepEqual(fs.readdirSync(state.tmp), []);
    assert.equal(ranAsPlugin(state), false);
    assert.equal(installServerUrl(state), "");
    assert.equal(statusServerUrl(state), "https://env/");
    delete process.env.LOOM_BASE_URL;
    // nothing saved or set: the MCP entry's default, never the config's url
    assert.equal(statusServerUrl(state), mcpServerUrl(process.env));
    assert.equal(statusServerUrl(state), "http://localhost:7777");
  } finally {
    if (baseUrl === undefined) delete process.env.LOOM_BASE_URL;
    else process.env.LOOM_BASE_URL = baseUrl;
    fs.rmSync(state.tmp, { recursive: true, force: true });
  }
});

test("the installed endpoint wins for the server while credentials follow token precedence", async () => {
  const dir = tmp();
  fs.mkdirSync(path.join(dir, ".loom"));
  fs.writeFileSync(path.join(dir, ".loom", "config.json"), JSON.stringify({ token: "cfg.tok", url: "https://cfg" }));
  fs.writeFileSync(path.join(dir, "secret"), "key.tok\n");
  const saved = { ...process.env };
  try {
    process.env.LOOM_CONFIG_FILE = path.join(dir, ".loom", "config.json");
    delete process.env.LOOM_API_KEY;
    delete process.env.LOOM_BASE_URL;
    process.env.CLAUDE_PLUGIN_OPTION_TOKEN = "opt.tok";
    process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL = "https://opt/mcp?toolset=coding";
    const m = await import(`../lib/loom-client.mjs?t=${Date.now()}`);
    assert.equal(m.resolveToken(), "opt.tok");
    assert.equal(m.tokenLookup().kind, "option");
    assert.equal(m.resolveServerUrl(), "https://opt");
    process.env.LOOM_API_KEY_FILE = path.join(dir, "secret");
    assert.equal(m.resolveToken(), "opt.tok");
    delete process.env.CLAUDE_PLUGIN_OPTION_TOKEN;
    assert.deepEqual(m.tokenLookup(), { token: "key.tok", kind: "file" });
    // a named file that holds no token leaves the config's
    process.env.LOOM_API_KEY_FILE = path.join(dir, "absent");
    assert.equal(m.resolveToken(), "cfg.tok");
    assert.equal(m.tokenLookup().kind, "config");
    process.env.LOOM_API_KEY = "env.tok";
    process.env.LOOM_BASE_URL = "https://env";
    assert.equal(m.resolveToken(), "env.tok");
    assert.equal(m.tokenLookup().kind, "env");
    assert.equal(m.resolveServerUrl(), "https://opt");
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

// The table that holds the `loom` commands' rule and the Python SDK's
// (tests/unit/test_plugin_agrees_with_server.py reads the same file).
const TOKEN_ROWS = JSON.parse(
  fs.readFileSync(new URL("../../../tests/fixtures/header_token_rows.json", import.meta.url), "utf8"),
).rows;
const refusalLine = (source) =>
  `Loom: the token from ${source} must be printable ASCII: it holds a line break or another character outside printable ASCII`;

/** `fn(m, written)` with a module instance of its own (its lookup has read no
 *  config and written no line), an empty home under `dir`, the variables
 *  `vars`, and `written` holding what the lookup writes to standard error. */
async function withLookup(dir, vars, fn) {
  const saved = { ...process.env };
  const write = process.stderr.write;
  const written = [];
  try {
    for (const k of Object.keys(process.env)) if (/^(LOOM_|CLAUDE_PLUGIN_)/.test(k)) delete process.env[k];
    Object.assign(process.env, { HOME: dir, USERPROFILE: dir, ...vars });
    process.stderr.write = (text) => written.push(String(text)) > 0;
    const m = await import(`../lib/loom-client.mjs?lookup=${Date.now()}-${Math.random()}`);
    return await fn(m, written);
  } finally {
    process.stderr.write = write;
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
}

test("a token is carried only when every character is printable ASCII, for every row of the shared table", async () => {
  const { tokenRefusal } = await import("../lib/loom-client.mjs");
  assert.ok(TOKEN_ROWS.length > 15);
  for (const { token, carried } of TOKEN_ROWS) {
    const line = tokenRefusal(token, "env");
    assert.equal(line, carried ? "" : refusalLine("LOOM_API_KEY"), JSON.stringify(token));
  }
  // No token is refused nothing.
  assert.equal(tokenRefusal("", ""), "");
  // An agent's exchanged token is named by its exchange.
  assert.equal(tokenRefusal("sk-made\tup-key", "agent"), refusalLine("the workload-token exchange"));
});

test("the first source that holds a token decides: one with a tab inside is refused by its source, and no later one stands in", async () => {
  const odd = "sk-made\tup-key";
  const dir = tmp();
  const config = path.join(dir, ".loom", "config.json");
  const named = path.join(dir, "named");
  const home = path.join(dir, ".loom", "token");
  fs.mkdirSync(path.join(dir, ".loom"));
  const put = (file, text) => fs.writeFileSync(file, text);
  const sources = [
    ["env", "LOOM_API_KEY", { LOOM_API_KEY: odd }, () => put(config, JSON.stringify({ token: "cfg.tok" }))],
    ["option", "the plugin's install option", { CLAUDE_PLUGIN_OPTION_TOKEN: odd }, () => put(home, "file.tok\n")],
    // A named file's refused token is not replaced by the config's.
    [
      "file",
      named,
      { LOOM_API_KEY_FILE: named },
      () => (put(named, `${odd}\n`), put(config, JSON.stringify({ token: "cfg.tok" }))),
    ],
    ["config", config, {}, () => (put(config, JSON.stringify({ token: odd })), put(home, "file.tok\n"))],
    ["file", home, {}, () => put(home, `${odd}\n`)],
  ];
  for (const [kind, source, vars, write] of sources) {
    for (const file of [config, named, home]) fs.rmSync(file, { force: true });
    write();
    await withLookup(dir, vars, (m, written) => {
      const refusal = refusalLine(source);
      assert.deepEqual(m.tokenLookup(), { token: "", kind, refusal }, source);
      assert.equal(m.resolveToken(), "", source);
      assert.deepEqual(written, [`${refusal}\n`], source);
      assert.equal(written.join("").includes("sk-made"), false);
      assert.equal(written.join("").includes("up-key"), false);
    });
  }
});

test("a token with a line feed at its end or a space inside is found as given, without its ends", async () => {
  const dir = tmp();
  await withLookup(dir, { LOOM_API_KEY: "sk-made up-key\n" }, (m, written) => {
    assert.deepEqual(m.tokenLookup(), { token: "sk-made up-key", kind: "env" });
    assert.equal(m.resolveToken(), "sk-made up-key");
    assert.deepEqual(written, []);
  });
  fs.mkdirSync(path.join(dir, ".loom"));
  fs.writeFileSync(path.join(dir, ".loom", "token"), "sk-made-up-key\r\n");
  await withLookup(dir, {}, (m, written) => {
    assert.deepEqual(m.tokenLookup(), { token: "sk-made-up-key", kind: "file" });
    assert.deepEqual(written, []);
  });
});

test("the refusal line is written to standard error once a process, and never in a host's process", async () => {
  const vars = { LOOM_API_KEY: "sk-made\u0001up-key" };
  await withLookup(tmp(), vars, (m, written) => {
    for (let i = 0; i < 3; i++) assert.equal(m.resolveToken(), "");
    assert.deepEqual(written, [`${refusalLine("LOOM_API_KEY")}\n`]);
  });
  await withLookup(tmp(), vars, (m, written) => {
    m.markHostProcess();
    for (let i = 0; i < 3; i++) assert.equal(m.tokenLookup().refusal, refusalLine("LOOM_API_KEY"));
    assert.deepEqual(written, []);
  });
});

test("beside a saved token that is not printable ASCII the notice says the Loom tools send no bearer", () => {
  const dir = tmp();
  const paths = { configPath: path.join(dir, "config.json"), tokenPath: path.join(dir, "token") };
  const saved = JSON.stringify({ token: "sk-made\tup-key" });
  fs.writeFileSync(paths.configPath, saved);
  const env = { LOOM_API_KEY: "env.tok", LOOM_CONFIG_FILE: paths.configPath };
  const plan = applyPluginOptions(env, paths, { envHidden: true });
  assert.equal(plan.reason, "config has a token");
  assert.equal(plan.helperFinds, "refused");
  const notice = installTokenNotice(plan, env);
  assert.ok(notice.includes("and send no bearer: the token saved there is not printable ASCII."), notice);
  assert.ok(notice.includes(`save the LOOM_API_KEY token as \`token\` in ${paths.configPath} and restart`), notice);
  assert.doesNotMatch(notice, /sk-made|up-key|env\.tok/);
  // A saved token is never replaced.
  assert.equal(fs.readFileSync(paths.configPath, "utf8"), saved);
  // The same in the token file, which the helper reads after the config.
  fs.rmSync(paths.configPath);
  fs.writeFileSync(paths.tokenPath, "sk-made\u00e9up-key\n");
  assert.equal(applyPluginOptions(env, paths, { envHidden: true }).helperFinds, "refused");
});

test("for a hooks' token that is not printable ASCII the notice says to correct it before saving it", () => {
  const dir = tmp();
  const paths = { configPath: path.join(dir, "config.json"), tokenPath: path.join(dir, "token") };
  const saved = JSON.stringify({ token: "cfg.tok" });
  fs.writeFileSync(paths.configPath, saved);
  const named = path.join(dir, "secret");
  fs.writeFileSync(named, "sk-made\u00e9up-key\n");
  const rows = [
    [{ LOOM_API_KEY: "sk-made\tup-key" }, "LOOM_API_KEY"],
    [{ LOOM_API_KEY_FILE: named }, "LOOM_API_KEY_FILE"],
  ];
  for (const [given, name] of rows) {
    const env = { ...given, LOOM_CONFIG_FILE: paths.configPath };
    const plan = applyPluginOptions(env, paths, { envHidden: true });
    assert.equal(plan.helperFinds, "another", name);
    const notice = installTokenNotice(plan, env);
    const fix = `correct the ${name} token, then save it as \`token\` in ${paths.configPath} and restart Claude Code.`;
    assert.ok(notice.endsWith(`and send another token saved there. Tell the user once: ${fix}`), notice);
    assert.doesNotMatch(notice, /save the LOOM_API_KEY|sk-made|up-key|cfg\.tok/);
  }
  // A token a header can carry is saved as it is.
  const env = { LOOM_API_KEY: "env.tok", LOOM_CONFIG_FILE: paths.configPath };
  const carried = installTokenNotice(applyPluginOptions(env, paths, { envHidden: true }), env);
  assert.ok(
    carried.endsWith(`save the LOOM_API_KEY token as \`token\` in ${paths.configPath} and restart Claude Code.`),
    carried,
  );
  // A saved token is never replaced.
  assert.equal(fs.readFileSync(paths.configPath, "utf8"), saved);
});

test("a token that is not printable ASCII is still replaced in what a hook keeps or sends", async () => {
  const odd = "sk-made\tup-key-0001";
  const said = `the key ${odd} was read`;
  await withLookup(tmp(), { LOOM_API_KEY: odd }, (m, written) => {
    // No argument names the token: each redactor finds the one the sources hold.
    assert.equal(m.redactSecrets(said), "the key [redacted] was read");
    assert.equal(m.redactHead(said, 200), "the key [redacted] was read");
    assert.equal(m.redactTail(said, 200), "the key [redacted] was read");
    // The redactors judge nothing, so they write no line.
    assert.deepEqual(written, []);
    assert.equal(m.resolveToken(), "");
  });
});

// A Windows file name holds no control character, so no token file has such a path there.
test("a character in the path of a refused token's file that is not printable is written escaped", {
  skip: process.platform === "win32",
}, async () => {
  // Every character the line escapes: the controls, the two line separators
  // and the characters that render as nothing (the generated ranges).
  const escaped = new RegExp(
    `[\\x00-\\x09\\x0b-\\x1f\\x7f-\\x9f\\u2028\\u2029${INVISIBLE_RANGES.map(
      ([first, last]) => `\\u{${first.toString(16)}}-\\u{${last.toString(16)}}`,
    ).join("")}]`,
    "u",
  );
  const dir = tmp();
  for (const [character, shown] of [
    ["\u001b", "\\u001b"],
    ["\u009b", "\\u009b"],
    ["\u2028", "\\u2028"],
    ["\u200b", "\\u200b"],
    ["\u202e", "\\u202e"],
    ["\u{e0001}", "\\udb40\\udc01"],
  ]) {
    const named = path.join(dir, `to${character}ken`);
    fs.writeFileSync(named, "sk-madeéup-key\n");
    await withLookup(dir, { LOOM_API_KEY_FILE: named }, (m, written) => {
      const { refusal } = m.tokenLookup();
      assert.equal(refusal, refusalLine(path.join(dir, `to${shown}ken`)), shown);
      assert.doesNotMatch(refusal + written.join(""), escaped, shown);
    });
  }
});

test("the integration page's option table names every declared option and no other", () => {
  const m = JSON.parse(fs.readFileSync(new URL("../.claude-plugin/plugin.json", import.meta.url), "utf8"));
  // A Windows clone can hold the page with CRLF line ends.
  const page = fs
    .readFileSync(new URL("../../../docs/features/integrations/claude-code.md", import.meta.url), "utf8")
    .replaceAll("\r\n", "\n");
  const table = page.split("\n| Option ")[1].split("\n\n")[0];
  const named = [...table.matchAll(/^\| `(\w+)`/gm)].map((x) => x[1]);
  assert.deepEqual(named.sort(), Object.keys(m.userConfig).sort());
});

test("the manifest declares one complete endpoint for roster and mode", () => {
  const m = JSON.parse(fs.readFileSync(new URL("../.claude-plugin/plugin.json", import.meta.url), "utf8"));
  assert.equal(
    m.userConfig.server_url.default,
    "${LOOM_BASE_URL:-http://localhost:7777}/mcp?toolset=coding&schema_profile=plugin",
  );
  assert.equal(m.userConfig.token.sensitive, true);
  assert.equal(m.userConfig.token.required, undefined);
  assert.equal(m.userConfig.toolset, undefined);
  assert.equal(m.userConfig.mode, undefined);
  for (const mode of ["memory", "code"]) assert.ok(m.userConfig.server_url.description.includes(`mode=${mode}`));
  const mcp = JSON.parse(fs.readFileSync(new URL("../.mcp.json", import.meta.url), "utf8"));
  assert.equal(mcp.mcpServers.loom.url, "${user_config.server_url}");
  assert.match(mcp.mcpServers.loom.headersHelper, /loom-mcp-headers\.mjs/);
});

test("the manifest declares capture review's option, off, with the switches that override it", () => {
  const m = JSON.parse(fs.readFileSync(new URL("../.claude-plugin/plugin.json", import.meta.url), "utf8"));
  const option = m.userConfig.capture_review;
  assert.deepEqual([option.type, option.title, option.default], ["boolean", "Hold session memories for review", false]);
  assert.equal(
    option.description,
    "Off by default. On: in a namespace that is yours alone (with a token that acts as you), memories Loom learns " +
      "from your sessions are not used until you keep them (what your agent saves on purpose is not held); ones " +
      'offered to you and left for 14 days are dropped. Saying "hold Loom memories" or "stop holding Loom memories" ' +
      "in a session overrides this, and LOOM_CAPTURE_REVIEW overrides both.",
  );
});

test("captureReviewEnv: the shell's option, else the one the last session saved", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-review-env-"));
  try {
    const env = { CLAUDE_PLUGIN_ROOT: "/plugin", LOOM_BASE_URL: "http://127.0.0.1:9" };
    assert.equal(captureReviewEnv({}, { tmp }).CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW, "");
    saveInstall({ ...env, CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW: "true" }, { tmp });
    assert.equal(captureReviewEnv({}, { tmp }).CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW, "true");
    assert.equal(
      captureReviewEnv({ CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW: "false" }, { tmp }).CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW,
      "false",
    );
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("the primer says when LOOM_MODE does not change a Claude Code install's planes", () => {
  const at = (query, mode) =>
    endpointModeNotice({
      CLAUDE_PLUGIN_ROOT: "/plugin",
      CLAUDE_PLUGIN_OPTION_SERVER_URL: `https://loom.test/mcp?toolset=coding&schema_profile=plugin${query}`,
      LOOM_MODE: mode,
    });
  assert.match(
    at("", "code"),
    /^Loom: LOOM_MODE=code does not change this Claude Code install, whose MCP endpoint selects both;/,
  );
  assert.match(at("&mode=memory", "Both"), /LOOM_MODE=both .* selects memory;/);
  for (const [query, mode] of [
    ["&mode=code", "code"],
    ["", "both"],
    ["", ""],
    ["", "typo"],
  ]) {
    assert.equal(at(query, mode), "", `${query} ${mode}`);
  }
  // Not the plugin's entry (a hand-wired client), or an invalid endpoint: nothing.
  assert.equal(endpointModeNotice({ LOOM_MODE: "code" }), "");
  assert.equal(
    endpointModeNotice({
      CLAUDE_PLUGIN_ROOT: "/plugin",
      CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://loom.test",
      LOOM_MODE: "code",
    }),
    "",
  );
});

test("a command in the agent's shell takes the hooks' saved server and mode", () => {
  const state = { tmp: tmp() };
  const names = ["LOOM_BASE_URL", "CLAUDE_PLUGIN_OPTION_SERVER_URL", "LOOM_MODE"];
  const saved = Object.fromEntries(names.map((name) => [name, process.env[name]]));
  try {
    delete process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL;
    process.env.LOOM_BASE_URL = "https://env.example";
    process.env.LOOM_MODE = "both";
    // Nothing saved (a hand-wired client): the variables stay.
    useHooksServer(state);
    assert.deepEqual([process.env.LOOM_BASE_URL, process.env.LOOM_MODE], ["https://env.example", "both"]);
    const endpoint = "https://h.example/proxy/mcp?toolset=coding&schema_profile=plugin&mode=code";
    saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_SERVER_URL: endpoint }, state);
    useHooksServer(state);
    // The saved mode too: a replay in a code-mode install captures no memory.
    assert.deepEqual([process.env.LOOM_BASE_URL, process.env.LOOM_MODE], ["https://h.example/proxy", "code"]);
    assert.equal(resolveServerUrl(), "https://h.example/proxy");
    // A base with a trailing slash stays exact, as the hooks use it.
    saveInstall(
      { ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://h.example/proxy//mcp?toolset=coding" },
      state,
    );
    useHooksServer(state);
    assert.equal(resolveServerUrl(), "https://h.example/proxy/");
    // A saved invalid endpoint refuses.
    assert.throws(() => saveInstall({ ...ENDPOINT_ENV, CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://h.example" }, state));
    assert.throws(() => useHooksServer(state), { name: "EndpointError" });
  } finally {
    useHooksBase("");
    for (const name of names) {
      if (saved[name] === undefined) delete process.env[name];
      else process.env[name] = saved[name];
    }
    fs.rmSync(state.tmp, { recursive: true, force: true });
  }
});
