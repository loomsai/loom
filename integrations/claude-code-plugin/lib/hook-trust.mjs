// Whether Codex runs the plugin's hooks. Codex runs a plugin hook only once
// the person trusts it (`/hooks`), and a plugin update may need that again;
// an untrusted prompt hook means a `loom:` switch is never applied, and an
// untrusted tool hold lets the agent call Loom tools off the record. Each
// Codex hook touches one marker file per script and event
// (lib/durable-state.mjs, kind `hooks`), and the status check compares the
// markers of the scripts one event starts together: one that has not run
// since its neighbours did is not trusted. A script wired at two events has
// a marker for each, so a session that has not ended yet warns of nothing.
// The tool hold runs only before a Loom tool call, so a PostToolUse hook
// that sees one marks it, and the hold is compared with that mark. The
// start hook runs with a session's first prompt and writes the session's
// record, so a prompt hook that finds no record marks it, and the start hook
// is compared with that mark. Only the session's first such prompt marks: a
// session started before the hooks were trusted has no record until it
// resumes or compacts, and its later prompts say nothing of a start hook
// that has run since.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { durablePath, readDurable } from "./durable-state.mjs";
import { isLoomTool } from "./mentor-hint.mjs";
import { sessionStatePath, touchPrivateFile, writePrivateFile } from "./tmp-state.mjs";

const TOUCH_EVERY_MS = 10 * 60 * 1000;
const RECENT_MS = 7 * 24 * 3600 * 1000;
const SKEW_MS = 60 * 60 * 1000;
const CODEX_SCRIPT_RE = /hooks\/([\w-]+\.mjs)" (\w+) codex/;
// The marker of a Loom tool call that ran, kept as a script's at PostToolUse.
const LOOM_CALL = "loom-tool-call";
// The marker of a prompt whose session has no record, kept as a script's at UserPromptSubmit.
const NO_RECORD = "loom-session-unrecorded";

const markerPath = (script, event, env) => durablePath("hooks", `codex-${script}-${event}`, { env });

/** Mark that Codex ran `script` (a file name: loom-run.mjs) for `event`, at
 *  most once every ten minutes; nothing for another client. */
export function noteHookRan(script, event, client, { env = process.env, now = Date.now() } = {}) {
  if (client !== "codex" || !script || !event) return;
  const file = markerPath(script, event, env);
  try {
    if (now - fs.statSync(file).mtimeMs <= TOUCH_EVERY_MS) return;
    touchPrivateFile(file);
  } catch {
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
      writePrivateFile(file, "");
    } catch {
      /* no marker: the status check cannot tell, and says nothing wrong */
    }
  }
}

/** Under Codex, mark that a Loom tool ran: `event` is PostToolUse and
 *  `toolName` names a Loom tool. */
export function noteToolRan(event, toolName, client, opts) {
  if (event === "PostToolUse" && isLoomTool(toolName)) noteHookRan(LOOM_CALL, event, client, opts);
}

/** Under Codex, mark the first prompt of a session that has no record:
 *  `event` is UserPromptSubmit and the start hook did not run for
 *  `sessionId`. A flag in `tmp` keeps the session's later prompts from
 *  marking; each of them touches it, so the stale-state sweep leaves it. */
export function notePromptUnrecorded(
  event,
  sessionId,
  client,
  { env = process.env, now = Date.now(), tmp = os.tmpdir() } = {},
) {
  if (client !== "codex" || event !== "UserPromptSubmit" || !sessionId) return;
  if (readDurable(durablePath("sessions", sessionId, { env })).state !== "missing") return;
  const seen = sessionStatePath("unrecorded", sessionId, { ext: "", tmp });
  if (touchPrivateFile(seen)) return;
  noteHookRan(NO_RECORD, event, client, { env, now });
  try {
    writePrivateFile(seen, "");
  } catch {
    /* no flag: the next prompt marks again, as this one did */
  }
}

/** Whether a PreToolUse `matcher` (a regular expression, as Codex reads it)
 *  matches every Loom tool: tested on one no group names on its own. */
function everyLoomTool(matcher) {
  try {
    return Boolean(matcher) && new RegExp(`^(?:${matcher})$`).test("mcp__loom__loom_memory_get");
  } catch {
    return false;
  }
}

const ranAt = (script, event, env) => {
  try {
    return fs.statSync(markerPath(script, event, env)).mtimeMs;
  } catch {
    return null;
  }
};

const scriptsOf = (groups) =>
  groups
    .flatMap((g) => g.hooks || [])
    .map((h) => CODEX_SCRIPT_RE.exec(String(h.command || ""))?.[1])
    .filter(Boolean);

/**
 * The status check's `hooks` row under Codex, from its hooks.json (`wiring`):
 * WARN naming the scripts that have not run since the others of their event
 * did, the tool hold when a Loom tool ran since it last did, or the start
 * hook when a session's first prompt found no record since it last ran, or
 * that no Loom hook ran at all; PASS when every one has; null when the
 * markers are too old to tell or this is not Codex.
 */
export function untrustedHooks({
  client,
  wiring,
  env = process.env,
  now = Date.now(),
  codexRoot = fs.existsSync(fileURLToPath(new URL("../.codex-plugin/plugin.json", import.meta.url))),
} = {}) {
  if (client !== "codex" || !wiring?.hooks) return null;
  const late = new Set();
  let any = false;
  let recent = false;
  // `scripts` of `event` should have run by `since`, when that is known and recent.
  const check = (scripts, event, since) => {
    if (!Number.isFinite(since)) return;
    any = true;
    if (now - since > RECENT_MS) return;
    recent = true;
    for (const s of scripts) {
      const at = ranAt(s, event, env);
      if (at === null || at < since - SKEW_MS) late.add(s.replace(/\.mjs$/, ""));
    }
  };
  for (const [event, groups] of Object.entries(wiring.hooks)) {
    const scripts = scriptsOf(groups.filter((g) => !g.matcher || g.matcher === "*"));
    check(scripts, event, Math.max(...scripts.map((s) => ranAt(s, event, env) ?? -Infinity)));
  }
  // A group whose matcher names every Loom tool runs before each Loom tool
  // call; one that names some of them (the code hook's) is not checked.
  const holds = scriptsOf((wiring.hooks.PreToolUse || []).filter((g) => everyLoomTool(g.matcher)));
  check(holds, "PreToolUse", ranAt(LOOM_CALL, "PostToolUse", env));
  // The start hook's group names the start sources, so the loop above skips it.
  check(scriptsOf(wiring.hooks.SessionStart || []), "SessionStart", ranAt(NO_RECORD, "UserPromptSubmit", env));
  if (!any) {
    return codexRoot
      ? { grade: "WARN", detail: "no Loom hook has run under Codex on this machine; trust them in /hooks" }
      : null;
  }
  if (late.size) {
    const names = [...late].sort();
    return {
      grade: "WARN",
      detail: `Codex has not run ${names.length} Loom hook(s) here: ${names.join(", ")}. Trust them in /hooks; until then a loom: switch may not take effect.`,
    };
  }
  return recent ? { grade: "PASS", detail: "every wired Loom hook has run recently" } : null;
}
