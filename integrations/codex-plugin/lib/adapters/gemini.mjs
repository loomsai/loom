// Gemini CLI's side of the code hook. Its BeforeTool hook starts the entry as
// `loom-code-shunt.mjs PreToolUse gemini` before a read_file, a grep_search
// (search_file_content is its older name), a run_shell_command, and a call of
// the Loom tool an answer named; its SessionEnd hook starts it as `SessionEnd
// gemini`, which posts the session's events. The payload names no call: the
// call's id is a digest of the session, the time, the tool and its input.
// Gemini reads stdout as JSON only, so an allow is `{}`, and a deny is
// `{"decision":"deny","reason":…}`, whose reason Gemini gives the model as the
// call's error.

import crypto from "node:crypto";
import path from "node:path";
import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { answerToolOp, field, loomTool, sessionOf, toolInput } from "./claude-code.mjs";

export const CLIENT = "gemini";
export const ALLOW_OUTPUT = ALLOW_BY_CLIENT[CLIENT];
// An event names a shell segment `Shell:<program>`: Gemini's shell tool is not Bash.
export const SHELL_PREFIX = "Shell";

/** What Gemini shows of one call: read_file returns at most 2,000 lines of a
 *  file (lib/code-events.mjs estimateTokensRead). */
export const READ_CAPS = Object.freeze({ read_file: Object.freeze({ lines: 2000 }) });

// The Loom MCP server's key under `loom install`'s default `--name loom`;
// Gemini names an MCP tool `mcp_<server key>_<tool>`. A server added under
// another key is named wrongly in a refusal.
const MCP_SERVER = "loom";

/** How Gemini's model sees a Loom op's MCP tool: `code.symbol` is
 *  `mcp_loom_loom_code_symbol`. */
export function mcpTool(op) {
  return `mcp_${MCP_SERVER}_${loomTool(op)}`;
}

const GREP_TOOLS = new Set(["grep_search", "search_file_content"]);

/** A line number: a whole number from 1, else undefined. */
function lineNumber(value) {
  const n = Number(value);
  return Number.isInteger(n) && n > 0 ? n : undefined;
}

// Its payload names the session as Claude Code's does.
export { sessionOf };

/** The policy's read for read_file, whose lines run from `start_line` to
 *  `end_line`, both counted from 1 and inclusive; null for a range Gemini
 *  refuses itself (a line that is not a whole number from 1, or a start past
 *  the end). */
function readOf(input) {
  const start = lineNumber(input.start_line);
  const end = lineNumber(input.end_line);
  if ((input.start_line != null && !start) || (input.end_line != null && !end) || start > end) return null;
  const offset = start ?? (end ? 1 : undefined);
  return { path: field(input.file_path), offset, limit: end ? end - offset + 1 : undefined };
}

/** The policy's call for a read, a grep or a shell command, or for a call of
 *  a Loom tool a hook answer names (`tool_call`: Gemini's MCP calls carry no
 *  session); null for any other tool. */
export function parse(payload) {
  const tool = field(payload.tool_name);
  const input = toolInput(payload);
  const sessionId = sessionOf(payload);
  const cwd = field(payload.cwd) || process.cwd();
  const call = {
    client: CLIENT,
    session_id: sessionId,
    tool_use_id: crypto
      .createHash("sha256")
      .update(JSON.stringify([sessionId, field(payload.timestamp), tool, input]))
      .digest("hex"),
    prompt_id: "",
    cwd,
    tool,
    enforce: true,
  };
  const op = answerToolOp(tool);
  if (op) return { ...call, tool: loomTool(op), kind: "tool_call", tool_call: { op } };
  if (tool === "read_file") {
    const read = readOf(input);
    return read && { ...call, kind: "read", read };
  }
  if (GREP_TOOLS.has(tool)) {
    const grep = {
      pattern: field(input.pattern),
      path: field(input.dir_path) || undefined,
      glob: field(input.include_pattern) || undefined,
      // Matching lines with their paths, or with names_only the paths alone.
      output_mode: input.names_only === true ? "files_with_matches" : "content",
      wants_lines: false,
    };
    return { ...call, kind: "grep", grep };
  }
  if (tool === "run_shell_command") {
    const dir = field(input.dir_path);
    const shellCwd = dir ? path.resolve(cwd, dir) : cwd;
    return { ...call, cwd: shellCwd, kind: "shell", shell: { command: field(input.command), cwd: shellCwd } };
  }
  return null;
}

/** The output Gemini reads for a verdict: a deny with the refusal as its
 *  reason; the allow output for anything else. */
export function reply(verdict) {
  const stdout = verdict.action === "deny" ? JSON.stringify({ decision: "deny", reason: verdict.text }) : ALLOW_OUTPUT;
  return { stdout, exitCode: 0 };
}
