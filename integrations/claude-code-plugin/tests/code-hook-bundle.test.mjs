// The code hook on its own (integrations/code-hook, which
// scripts/codegen/agent_plugin_sync.py writes): a copy of the bundle, away
// from any plugin, loads every module, judges a Codex shell read and a Cursor
// Shell read in an indexed checkout, keeps each event with the bundle's own
// version, and its flusher posts the session's events to the server the hook
// resolved.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { hostEnv } from "./host-env.mjs";
import { indexedSession, outlineAt, payload, posted, stub } from "./code-hook-entry.mjs";
import { CURSOR_ALLOW } from "../lib/allow-output.mjs";

const BUNDLE = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "code-hook");

/** A copy of the bundle in a fresh directory; `cleanup` removes it. */
function bundleCopy() {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-hook-bundle-")));
  fs.cpSync(BUNDLE, root, { recursive: true });
  return { root, cleanup: () => fs.rmSync(root, { recursive: true, force: true }) };
}

/** An indexed checkout whose calls run the entry of a copy of the bundle;
 *  `version` is the copy's, `close` removes both. */
async function bundleSession(answers) {
  const { root, cleanup } = bundleCopy();
  const session = await indexedSession(answers, { entry: path.join(root, "hooks", "loom-code-shunt.mjs") });
  const { version } = JSON.parse(fs.readFileSync(path.join(root, "code-hook.json"), "utf8"));
  return {
    ...session,
    root,
    version,
    close: () => {
      session.close();
      cleanup();
    },
  };
}

test("every library module and the OpenCode module of a copy of the bundle load, and its version is the plugin's", () => {
  const { root, cleanup } = bundleCopy();
  try {
    const libs = [];
    const walk = (dir) => {
      for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
        const p = path.join(dir, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name.endsWith(".mjs")) libs.push(p);
      }
    };
    walk(path.join(root, "lib"));
    assert.ok(libs.length > 10, "the bundle holds the hook's library");
    for (const client of ["claude-code", "codex", "cursor", "copilot", "gemini", "opencode"]) {
      assert.ok(libs.includes(path.join(root, "lib", "adapters", `${client}.mjs`)), client);
    }
    libs.push(path.join(root, "opencode", "plugin.mjs"));
    const script = `for (const f of ${JSON.stringify(libs.map((f) => pathToFileURL(f).href))}) await import(f);`;
    const r = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      encoding: "utf8",
      env: hostEnv({ PATH: process.env.PATH, HOME: root, TMPDIR: root }),
    });
    assert.deepEqual([r.status, r.stderr], [0, ""]);
    const manifest = JSON.parse(fs.readFileSync(path.join(root, "code-hook.json"), "utf8"));
    const plugin = JSON.parse(
      fs.readFileSync(path.join(BUNDLE, "..", "claude-code-plugin", ".claude-plugin", "plugin.json"), "utf8"),
    );
    assert.deepEqual(manifest, { name: "loom-code-hook", version: plugin.version });
  } finally {
    cleanup();
  }
});

test("a copy of the bundle judges a Codex shell read, keeps its event and posts it", async () => {
  const session = await bundleSession({
    "/v1/code.outline": outlineAt,
    "/v1/code.hook_events": () => ({ accepted: 1 }),
  });
  try {
    const shell = (command) => ({
      tool_name: "shell",
      tool_input: { command: ["bash", "-lc", command] },
      cwd: session.dir,
      session_id: "cx",
      turn_id: "turn-1",
    });
    // The server takes no events yet: the spool keeps them.
    const r = await session.run(["PreToolUse", "codex"], shell("cat src/a.cpp"));
    assert.equal(r.status, 0);
    assert.match(
      JSON.parse(r.stdout).hookSpecificOutput.permissionDecisionReason,
      /^Answered from the Loom code index at /,
    );
    assert.deepEqual(
      session.spooled().map((l) => [l.client, l.session_id, l.hook_version, l.ev.decision, l.ev.tool]),
      [["codex", "cx", session.version, "answered", "Bash:cat"]],
    );
    // Once it does, the bundle's own flusher posts the session's events.
    session.takeEvents();
    await session.run(["PreToolUse", "codex"], shell("sed -n '1,20p' src/a.cpp"));
    const sent = await posted(session, "/v1/code.hook_events");
    assert.equal(sent.length, 1);
    assert.deepEqual(
      sent[0].body.events.map((e) => [e.decision, e.reason, e.tool]),
      [
        ["answered", "", "Bash:cat"],
        ["ran_locally", "targeted_span", "Bash:sed"],
      ],
    );
    assert.equal(sent[0].body.client, "codex");
  } finally {
    session.close();
  }
});

test("the bundle's flusher posts to the hook's server, whatever install a Claude Code session saved", async () => {
  const session = await bundleSession({
    "/v1/code.outline": outlineAt,
    "/v1/code.hook_events": () => ({ accepted: 1 }),
  });
  const other = await stub({ "/v1/code.hook_events": { accepted: 1 } });
  try {
    session.takeEvents();
    // What a Claude Code session start saves for the agent's shell, keyed by the scripts' root.
    writeJsonFile(tmpStatePath("install", `${session.root}${path.sep}`, { tmp: session.tmp }), {
      url: other.url,
      mode: "memory",
      plugin: true,
    });
    const read = {
      hook_event_name: "PreToolUse",
      tool_name: "Read",
      tool_input: { file_path: path.join(session.dir, "src", "a.cpp") },
      cwd: session.dir,
      session_id: "cc",
      tool_use_id: "toolu_1",
    };
    const r = await session.run(["PreToolUse", "claude-code"], read);
    assert.equal(JSON.parse(r.stdout).hookSpecificOutput.permissionDecision, "deny");
    assert.deepEqual(
      (await posted(session, "/v1/code.hook_events")).map((p) => [
        p.body.client,
        p.body.session_id,
        p.body.events.map((e) => e.decision),
      ]),
      [["claude-code", "cc", ["answered"]]],
    );
    assert.deepEqual(other.seen, []);
  } finally {
    other.close();
    session.close();
  }
});

test("a copy of the bundle judges Cursor's calls as Cursor starts it", async () => {
  const session = await bundleSession({ "/v1/code.outline": outlineAt });
  try {
    // A Read is only observed; the same file read through Shell is refused with its declarations.
    const read = await session.run(["PreToolUse", "cursor"], payload("cursor", "read", session.dir));
    assert.deepEqual([read.status, read.stdout, read.stderr], [0, `${CURSOR_ALLOW}\n`, ""]);
    const shell = await session.run(["PreToolUse", "cursor"], payload("cursor", "shell", session.dir));
    assert.equal(shell.status, 0);
    const out = JSON.parse(shell.stdout);
    assert.equal(out.permission, "deny");
    assert.match(
      out.user_message,
      /^Answered from the Loom code index at [0-9a-f]{7} instead of running cat on src\/a\.cpp;/,
    );
    assert.deepEqual(
      session.spooled().map((l) => [l.client, l.hook_version, l.ev.tool, l.ev.decision, l.ev.reason]),
      [
        ["cursor", session.version, "Read", "observed", "refusal_unverified"],
        ["cursor", session.version, "Shell:cat", "answered", ""],
      ],
    );
  } finally {
    session.close();
  }
});
