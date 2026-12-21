// What a tool call leaves for hooks/loom-capture.mjs to record, read from the
// payload alone. The capture hook decides with these, and the launcher
// (hooks/loom-record.mjs) asks `recordsToolCall` before it hands a call to a
// detached process: a call that leaves nothing is handed to none. One
// existence check on disk and no request.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { planeEnabled } from "./loom-client.mjs";
import { commandText, normalizeToolName } from "./shell-command.mjs";
import { readPrivateFile, writeJsonFile } from "./tmp-state.mjs";

// A call to loom's own tools is not observed — its input IS a
// memory (observing loom_memory_set copies the value outside the key the
// user can delete), and the harness's meta tools say nothing about the task.
// The server applies the same rule, and this list is its default (setting
// observe_skip_tools): the tools of the server this plugin installs arrive as
// `mcp__plugin_clickhouse-loom_loom__*`, which `mcp__plugin_loom*` does not
// match; the server keeps that glob for older clients. Skipping here saves the request.
// LOOM_OBSERVE_SKIP_TOOLS overrides the list (comma-separated names; a
// trailing * matches a prefix).
const DEFAULT_SKIP_TOOLS =
  "mcp__loom__*,mcp__plugin_clickhouse-loom*,mcp__plugin_loom*,loom_memory_*,loom_knowledge_*,loom_search,loom_fetch,loom_observe*,loom_procedure_*," +
  "loom_context_*,loom_ask,ToolSearch,ListAgents,ListMcpResourcesTool,ReadMcpResourceTool," +
  "ReadMcpResourceDirTool,AskUserQuestion,TodoWrite,Skill,EnterPlanMode,ExitPlanMode," +
  "EnterWorktree,ExitWorktree";

export function shouldObserve(toolName, skipList = process.env.LOOM_OBSERVE_SKIP_TOOLS) {
  const name = String(toolName || "")
    .trim()
    .toLowerCase();
  if (!name) return true;
  const raw = typeof skipList === "string" && skipList.trim() !== "" ? skipList : DEFAULT_SKIP_TOOLS;
  for (const pat of raw
    .split(",")
    .map((t) => t.trim().toLowerCase())
    .filter(Boolean)) {
    if (pat.endsWith("*") ? name.startsWith(pat.slice(0, -1)) : name === pat) return false;
  }
  return true;
}

// A shell call running the plugin's listing script (bin/loom-runs.mjs) is not observed:
// its output is the person's runs and questions, and an observation would store it in
// the session's namespace. The rule names a command, so it holds whatever
// LOOM_OBSERVE_SKIP_TOOLS lists. Any command naming the file matches (a `cat` of it
// too): a missed observation loses nothing.
const PLUGIN_LISTING = /(?:^|[\s"'/\\])loom-runs\.mjs(?![\w.-])/;

/** Whether the tool input runs the plugin's listing script: a shell command as a string,
 *  or Codex's argv. */
export function runsPluginListing(toolInput) {
  return PLUGIN_LISTING.test(commandText(toolInput));
}

/** Whether the capture hook records an observation of the call in `payload`: a tool the
 *  skip list leaves, and no run of the listing script. */
export function observesCall(payload, skipList = process.env.LOOM_OBSERVE_SKIP_TOOLS) {
  return shouldObserve(payload.tool_name, skipList) && !runsPluginListing(payload.tool_input);
}

// The tools whose results serve memory keys.
export const MEMORY_SERVED_TOOL_RE = /loom_(search|memory_get|memory_search)\b/;

// Every code op whose response carries a trace_run_id (each server read
// handler writes a loom.code_search_trace row).
export const CODE_TRACED_TOOL_RE =
  /loom_code_(search|symbol|ask|trace|callers|callees|impact|verify|grep|edit_context|context_pack|examples|history|map)\b/;

/** Whether the call in `payload` failed: a PostToolUseFailure, or a
 *  PostToolUse whose result carries an error flag (Claude Code may report a
 *  failure that way). */
export function isErrorEvent(event, payload) {
  if (event === "PostToolUseFailure") return true;
  const r = payload.tool_response || {};
  return Boolean(r && typeof r === "object" && (r.is_error || r.isError || r.error));
}

/** The session's stash of code answers (trace id and returned paths), which
 *  the outcome of a later read or grep is reported against. */
export function codeStashPath(sessionId, tmp = os.tmpdir()) {
  const safe = String(sessionId || "nosession").replace(/[^\w-]/g, "_");
  return path.join(tmp, `loom-code-trace-${safe}.json`);
}

// A code answer older than this is no longer what a read or grep follows up.
export const CODE_STASH_TTL_MS = 10 * 60 * 1000;
const CODE_STASH_KEPT = 20;

/** The session's stashed code answers of the last CODE_STASH_TTL_MS, oldest
 *  first: {ts, traceId, paths, abstained, org, namespace}. [] when there is
 *  none, or the file is not this user's. */
export function readCodeStash(sessionId, tmp = os.tmpdir()) {
  try {
    const rows = JSON.parse(readPrivateFile(codeStashPath(sessionId, tmp)));
    const cutoff = Date.now() - CODE_STASH_TTL_MS;
    return Array.isArray(rows) ? rows.filter((r) => r && r.ts > cutoff) : [];
  } catch {
    return [];
  }
}

/** Keep the session's newest CODE_STASH_KEPT code answers, best effort. */
export function writeCodeStash(sessionId, rows, tmp = os.tmpdir()) {
  writeJsonFile(codeStashPath(sessionId, tmp), rows.slice(-CODE_STASH_KEPT));
}

/** What the call `tool` made says about a code answer before it: `read` for
 *  a Read of a file, `grep` for the Grep tool and for a shell command that
 *  runs `rg` or `grep`, "" for any other call. `tool` is the name as
 *  `normalizeToolName` gives it. */
export function followsCodeAnswer(tool, toolInput) {
  if (tool === "Read") return typeof toolInput?.file_path === "string" ? "read" : "";
  return tool === "Grep" || /(^|[\s|;])(rg|grep)\s/.test(commandText(toolInput)) ? "grep" : "";
}

/**
 * Whether the capture hook records anything of the tool call in `payload`
 * (PostToolUse or PostToolUseFailure). Memory: an observation of every call
 * `observesCall` takes, and the keys a Loom memory read served. Code: the
 * trace of a Loom code answer, and the outcome of a read or a grep while the
 * session holds such a trace. False where the mode runs neither plane's part:
 * a meta tool, and in code mode every call of a session that asked the index
 * nothing. A stash whose traces have all lapsed still reads as held, so the
 * answer errs towards recording. The stash is written by the detached copy of
 * the code answer's hook, after that hook has returned: a read or grep whose
 * hook starts before the file is there is not handed off, and its outcome is
 * not reported. A read or grep sent in one message with the session's first
 * code answer is such a call unless it ends well after the answer: no model
 * request separates the two. A call the model makes after it has read the
 * answer starts a request later, and once the file exists a later answer's
 * reads are all handed off.
 */
export function recordsToolCall(payload, env = process.env, tmp = os.tmpdir()) {
  const tool = normalizeToolName(payload.tool_name || "");
  if (planeEnabled("memory", env)) {
    if (observesCall(payload, env.LOOM_OBSERVE_SKIP_TOOLS) || MEMORY_SERVED_TOOL_RE.test(tool)) return true;
  }
  if (!planeEnabled("code", env)) return false;
  if (CODE_TRACED_TOOL_RE.test(tool)) return true;
  return (
    Boolean(followsCodeAnswer(tool, payload.tool_input)) && fs.existsSync(codeStashPath(payload.session_id || "-", tmp))
  );
}
