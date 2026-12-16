#!/usr/bin/env node
// loom-cline: Cline CLI hooks onto the Claude Code plugin's hook scripts.
//
//   node loom-cline.mjs <UserPromptSubmit|PreToolUse>   (Cline's payload on stdin)
//
// What each hook does, and why only PreToolUse's context reaches the model: README.md.
// The plugin's scripts run unchanged as child processes (client name `cline`). Every
// path exits 0 and prints `{"cancel": false, ...}`, but for a tool call Loom holds:
// `{"cancel": true, "errorMessage": ...}`.

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  envSwitch,
  gitToplevel,
  planeEnabled,
  promptRecallMode,
  readStdinJson,
  redactHead,
  resolveToken,
} from "../claude-code-plugin/lib/loom-client.mjs";
import { isLoomTool } from "../claude-code-plugin/lib/mentor-hint.mjs";
import { RECALLED_TAG } from "../claude-code-plugin/lib/prompt-recall.mjs";
import { resolveIndexedRepo } from "../claude-code-plugin/lib/repo-scope.mjs";
import { promptSwitchAnswer, runLedgerEnabled } from "../claude-code-plugin/lib/run-hook.mjs";
import { noRecallNow, offView } from "../claude-code-plugin/lib/session-switches.mjs";
import { readSessionState, writeSessionState } from "../claude-code-plugin/lib/tmp-state.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PLUGIN = path.join(HERE, "..", "claude-code-plugin");
const CLIENT = "cline";
// Cline's file-editing tools, folded onto the plugin's names.
const EDIT_TOOLS = { editor: "Edit", write_to_file: "Write", replace_in_file: "Edit", apply_patch: "apply_patch" };
// A read's file blocks are looked up for its first files only.
const MAX_READ_FILES = 3;
// One child's wall: the plugin's own request bound is 3-8 s.
const CHILD_MS = 10_000;
// No file lookup starts after the hook has run this long.
const FILES_MS = 15_000;
// The prompt the recall reads is cut here, as the plugin's recall cuts it.
const PROMPT_CHARS = 2000;
// A read's lookup goes through the plugin's pre-edit block (README), whose run part
// would record the file as one the task's run changes: off for a read.
const READ_ENV = Object.freeze({ LOOM_RUN_LEDGER: "off" });

/** Run one plugin hook script with `payload` on stdin and `env` over the adapter's
 *  environment; its stdout, "" on any failure. */
function runPluginHook(script, event, payload, env = {}) {
  return new Promise((resolve) => {
    let out = "";
    const child = spawn(process.execPath, [path.join(PLUGIN, "hooks", script), event, CLIENT], {
      stdio: ["pipe", "pipe", "ignore"],
      // No sign-up from a Cline task unless asked for: the plugin's first-session
      // notice speaks of Claude Code.
      env: { ...process.env, LOOM_AUTO_SIGNUP: envSwitch("LOOM_AUTO_SIGNUP", false) ? "on" : "off", ...env },
    });
    const timer = setTimeout(() => child.kill("SIGKILL"), CHILD_MS);
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (c) => {
      out += c;
    });
    child.on("error", () => resolve(""));
    child.on("close", (_code, signal) => {
      clearTimeout(timer);
      resolve(signal ? "" : out); // a child killed at its bound may have printed half
    });
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify(payload));
  });
}

/** The reason a plugin PreToolUse answer denies its call with; "" for none. */
export function denialOf(stdout) {
  try {
    const out = JSON.parse(String(stdout || ""))?.hookSpecificOutput;
    return out?.permissionDecision === "deny" ? String(out.permissionDecisionReason || "") : "";
  } catch {
    return "";
  }
}

/** The text a plugin hook gave the model: `hookSpecificOutput.additionalContext` of a
 *  JSON answer, else the plain text (the session primer prints text). */
export function contextOf(stdout) {
  const text = String(stdout || "").trim();
  if (!text) return "";
  if (text.startsWith("{")) {
    try {
      const obj = JSON.parse(text);
      return String(obj?.hookSpecificOutput?.additionalContext || "").trim();
    } catch {
      return "";
    }
  }
  return text;
}

/** The primer without its conversation-recording line (`recordingPrimerLine`): it speaks
 *  of the plugin's Stop hook, which Cline does not run. `renderPrimer` puts that line after
 *  the recalled data and before any attention section, so the last line of its shape after
 *  the recalled block's end goes, with the blank line before it; recalled text stays whole. */
export function withoutRecordingLine(text) {
  const lines = String(text || "")
    .trimEnd()
    .split("\n");
  for (let i = lines.length - 1; i >= 0 && !lines[i].startsWith(`</${RECALLED_TAG}`); i--) {
    if (lines[i].startsWith("# Loom: ") && lines[i].includes("loom_conversation_append")) {
      const from = i > 0 && lines[i - 1] === "" ? i - 1 : i;
      lines.splice(from, i - from + 1);
      break;
    }
  }
  return lines.join("\n").trim();
}

/** The plugin's payload fields from Cline's. */
export function basePayload(cline) {
  const root = cline?.workspaceInfo?.rootPath || (cline?.workspaceRoots || [])[0] || process.cwd();
  return { session_id: String(cline?.taskId || ""), cwd: String(root) };
}

/** A prompt the person wrote, not one of Cline's own continuation prompts. */
export function personPrompt(cline) {
  const p = String(cline?.userPromptSubmit?.prompt || "").trim();
  return p && !p.startsWith("[SYSTEM]") ? p : "";
}

function toolName(cline) {
  return String(cline?.preToolUse?.toolName || cline?.tool_call?.name || "");
}

function toolInput(cline) {
  return cline?.tool_call?.input || cline?.preToolUse?.parameters || {};
}

/** The plugin's name for an MCP tool call, `mcp__<server>__<tool>` as Claude Code names
 *  it: Cline's SDK names the call `<server>__<tool>`, and a payload that names it
 *  `use_mcp_tool` gives the server and tool in its parameters. "" for Cline's own tools. */
export function mcpToolName(cline) {
  const name = toolName(cline);
  if (name === "use_mcp_tool") {
    const { server_name: server, tool_name: tool } = toolInput(cline);
    return server && tool ? `mcp__${server}__${tool}` : "";
  }
  return name.includes("__") ? `mcp__${name}` : "";
}

/** The run ledger's on switch, as loom-run and the plugin's pre-edit hook read it. */
function runLedgerOn() {
  return planeEnabled("ledger") && runLedgerEnabled();
}

/** Whether the plugin's recall answers this prompt as the switch left the task: not one
 *  off the record, under a no-recall or only a switch (loom-prompt-recall's own test). */
function recallsFor(payload) {
  const view = offView(payload);
  return !view.off && !noRecallNow(payload, view, "UserPromptSubmit");
}

/** The plugin's (tool name, tool input) for a Cline file edit; null for any other tool. */
export function editCall(cline) {
  const mapped = EDIT_TOOLS[toolName(cline)];
  return mapped ? { tool_name: mapped, tool_input: toolInput(cline) } : null;
}

/** The files a `read_files` call reads, at most MAX_READ_FILES of them. Cline may send the
 *  list as JSON text. */
export function readPaths(cline) {
  if (toolName(cline) !== "read_files") return [];
  let files = toolInput(cline).files;
  if (typeof files === "string") {
    try {
      files = JSON.parse(files);
    } catch {
      return [];
    }
  }
  if (!Array.isArray(files)) return [];
  const paths = files
    .map((f) => String((typeof f === "string" ? f : f?.path) || ""))
    .filter(Boolean)
    .map((p) => path.posix.normalize(p));
  return [...new Set(paths)].slice(0, MAX_READ_FILES);
}

/** Fill the checkout's repository cache when it is stale: the file lookups read the team's
 *  file rules from it, and in Claude Code other hooks keep it fresh. Cache-or-lookup,
 *  bounded by the plugin's own lookup bound; a lookup that does not answer leaves an
 *  unresolved entry, retried after its short TTL. */
async function refreshRepoCache(cwd) {
  if (!resolveToken()) return; // no lookup to make, and no "not indexed" entry to leave
  const root = gitToplevel(cwd);
  if (root) await resolveIndexedRepo(root, { consumer: "cline-file-context" });
}

/** What a hook answers with nothing to add, cancel or mark. */
const NOTHING = Object.freeze({ context: "", cancel: "", done: null });
/** The task state's switch answer (UserPromptSubmit) with nothing pending. */
const NO_ANSWER = Object.freeze({ note: "", person: "", hold: false });

/** What main does once it has written an answer that delivered `delivered`'s switch
 *  answer, and the primer when `primed`: marks the task primed, and drops the answer
 *  unless a prompt has replaced it since. */
function settle(sessionId, tmp, delivered, primed) {
  return () => {
    const state = readSessionState("cline", sessionId, { tmp });
    const next = { ...state, ...(primed && { primed: true }) };
    if (Object.keys(NO_ANSWER).every((key) => state[key] === delivered[key])) Object.assign(next, NO_ANSWER);
    writeSessionState("cline", sessionId, next, { tmp });
  };
}

/** The context for the model (`context`), or the error message of a call Cline is to
 *  cancel (`cancel`), and `done`, for main to call once the answer is written. */
export async function handle(
  event,
  cline,
  { tmp = os.tmpdir(), run = runPluginHook, repo = refreshRepoCache, filesMs = FILES_MS, now = Date.now } = {},
) {
  const base = basePayload(cline);
  if (!base.session_id) return NOTHING;
  if (event === "UserPromptSubmit") {
    const prompt = personPrompt(cline);
    if (!prompt) return NOTHING;
    const payload = { ...base, prompt, hook_event_name: event };
    // A `loom:` switch first, as Claude Code's loom-record applies it, so loom-run reads
    // the session as the switch left it. Cline shows the model nothing this hook answers:
    // the switch's answer waits for the next tool call (`note`, and the person's line in
    // it, `person`), and a prompt that must not run stops there (`hold`).
    const sw = planeEnabled("ledger") ? promptSwitchAnswer(payload, CLIENT) : null;
    const state = readSessionState("cline", base.session_id, { tmp });
    const next = { ...state, note: sw?.context ?? "", person: sw?.person ?? "", hold: Boolean(sw?.block) };
    // Kept only where the recall reads it, and only a prompt it would recall for, so a
    // prompt that is only a switch leaves the next one to be the task's. Asked here, of
    // the whole prompt: the kept text is redacted and cut, so the recall's own test would
    // miss a no-recall bound to the prompt.
    if (promptRecallMode() !== "off" && !state.prompt && recallsFor(payload)) {
      // redacted before the cut, so a secret across it is still matched whole
      next.prompt = redactHead(prompt, PROMPT_CHARS).slice(0, PROMPT_CHARS);
    }
    writeSessionState("cline", base.session_id, next, { tmp });
    // begins the task's run at its first prompt and reports each prompt
    if (runLedgerOn()) await run("loom-run.mjs", event, payload);
    return NOTHING;
  }
  if (event !== "PreToolUse") return NOTHING;
  const state = readSessionState("cline", base.session_id, { tmp });
  // A prompt that must not run stops at its first tool call, where Claude Code blocks it.
  if (state.hold) return { ...NOTHING, cancel: state.person, done: settle(base.session_id, tmp, state, false) };
  // While the task is off the record the plugin's tool hold denies the agent's own Loom
  // tool call, which would carry the task's text to Loom; Cline can only cancel it. On
  // the record no hold is started: it would answer nothing.
  const mcp = mcpToolName(cline);
  if (isLoomTool(mcp) && planeEnabled("ledger") && offView(base).off) {
    const call = { ...base, tool_name: mcp, tool_input: toolInput(cline), hook_event_name: "PreToolUse" };
    const held = denialOf(await run("loom-tool-hold.mjs", "PreToolUse", call));
    // Cline ends the turn here and shows the line to the person alone, never to the
    // model: the switch's answer goes in front of it, and the agent is told the task is
    // off by the next prompt's note.
    if (held) {
      const done = state.note ? settle(base.session_id, tmp, state, false) : null;
      return { ...NOTHING, cancel: [state.person, held].filter(Boolean).join("\n"), done };
    }
  }
  const parts = [state.note];
  const started = now();
  if (!state.primed) {
    // The primer fills the checkout's repository cache the file lookups read for the
    // team's file rules, so they wait for it; the recall runs beside it.
    const [primer, recall] = await Promise.all([
      run("loom-session-start.mjs", "SessionStart", { ...base, source: "startup", hook_event_name: "SessionStart" }),
      state.prompt
        ? run("loom-prompt-recall.mjs", "UserPromptSubmit", {
            ...base,
            prompt: state.prompt,
            hook_event_name: "UserPromptSubmit",
          })
        : Promise.resolve(""),
    ]);
    parts.push(withoutRecordingLine(contextOf(primer)), contextOf(recall));
  }
  // With the file block's own switch off: no lookup and no cache refresh, but an edit
  // still goes to the plugin's pre-edit hook while it records the files the task's run
  // changes (run.intent before a file's first edit, which waits at most 800 ms).
  const lookups = envSwitch("LOOM_FILE_CONTEXT", true);
  const edit = editCall(cline);
  let files = [];
  if (edit && (lookups || runLedgerOn())) files = [{ call: edit }];
  else if (!edit && lookups) {
    files = readPaths(cline).map((p) => ({ call: { tool_name: "Edit", tool_input: { file_path: p } }, env: READ_ENV }));
  }
  if (lookups && files.length) await repo(base.cwd);
  // one at a time: the plugin's script keeps one shown-file state per task
  for (const { call, env } of files) {
    if (now() - started >= filesMs) break;
    const payload = { ...base, ...call, hook_event_name: "PreToolUse" };
    parts.push(contextOf(await run("loom-file-context.mjs", "PreToolUse", payload, env)));
  }
  // Main marks the task primed and drops the switch's note once it has written the
  // answer: if Cline cuts the hook short, the next tool call tries both again. The
  // recall and file blocks are not tried again: their scripts mark themselves done
  // before they print.
  const done = state.primed && !state.note ? null : settle(base.session_id, tmp, state, !state.primed);
  return { context: parts.filter(Boolean).join("\n\n"), cancel: "", done };
}

async function main() {
  const event = String(process.argv[2] || "");
  let found;
  try {
    found = await handle(event, await readStdinJson());
  } catch {
    found = NOTHING;
  }
  const { context, cancel, done } = found;
  const answer = cancel
    ? { cancel: true, errorMessage: cancel }
    : context
      ? { cancel: false, contextModification: context }
      : { cancel: false };
  // once the answer is written (a pipe's write can be asynchronous), mark the task and exit
  process.stdout.write(`${JSON.stringify(answer)}\n`, (err) => {
    if (!err && done) done(); // a failed write did not reach Cline
    process.exit(0);
  });
}

// Node runs the main module from its real path: compare real paths, so a LOOM_CLINE_DIR
// through a symlink still runs.
if (process.argv[1] && fs.realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main();
}
