// OpenCode's side of the code hook. OpenCode runs the hook in its own process
// (opencode/plugin.mjs, a server plugin): its tool hook `execute.before` hands
// over each call as an event ({tool, sessionID, id, codemode, input}), and an
// error thrown there refuses the call, its message becoming the result the
// model reads. A subagent's calls come through the same hook under the child
// session's id. A call a Code Mode program makes is marked `codemode`; such a
// call of a read, a grep or a shell command would only be observed, since a
// refusal would reach the program, not the model. (Recorded with OpenCode
// 2.5.1: tests/fixtures/hook-payloads/opencode/.)

import path from "node:path";
import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { answerToolOp, field, loomTool, record } from "./claude-code.mjs";

export const CLIENT = "opencode";
export const ALLOW_OUTPUT = ALLOW_BY_CLIENT[CLIENT];
// An event names a shell segment `Shell:<program>`: OpenCode's shell tool is not Bash.
export const SHELL_PREFIX = "Shell";

/** What OpenCode shows of one call: a read returns at most 2,000 lines and
 *  50 KiB, 12,800 tokens at 4 bytes a token (lib/code-events.mjs
 *  estimateTokensRead), and so does a shell command, whose longer output
 *  OpenCode cuts to its first and last lines within those limits. */
const SHOWN = Object.freeze({ lines: 2000, tokens: 12_800 });
export const READ_CAPS = Object.freeze({ read: SHOWN, shell: SHOWN });

// The Loom MCP server's key under `loom install`'s default `--name loom`.
// OpenCode serves an MCP server's tools through Code Mode unless the server's
// entry sets `codemode: false`, which `loom install` does not: the model calls
// them in its `execute` tool as `tools.<server key>.<tool>`, and a call of one
// reaches `execute.before` as `<server key>_<tool>`. A server added under
// another key, or listed directly, is named wrongly in a refusal.
const MCP_SERVER = "loom";

/** How OpenCode's model calls a Loom op's MCP tool: `code.symbol` is
 *  `tools.loom.loom_code_symbol`. */
export function mcpTool(op) {
  return `tools.${MCP_SERVER}.${loomTool(op)}`;
}

/** The policy's call for an `execute.before` event of a read, a grep or a
 *  shell command, or of a call of a Loom tool a hook answer names
 *  (`tool_call`: the server learns no session of OpenCode's MCP calls), in the
 *  plugin's `directory`; null for any other tool. */
export function parse({ event, directory } = {}) {
  if (!event || typeof event !== "object") return null;
  const tool = field(event.tool);
  const input = record(event.input);
  const cwd = field(directory) || process.cwd();
  const call = {
    client: CLIENT,
    session_id: field(event.sessionID),
    tool_use_id: field(event.id),
    prompt_id: "",
    cwd,
    tool,
    enforce: event.codemode !== true,
  };
  const op = answerToolOp(tool);
  if (op) return { ...call, tool: loomTool(op), kind: "tool_call", tool_call: { op } };
  if (tool === "read") {
    return { ...call, kind: "read", read: { path: field(input.path), offset: input.offset, limit: input.limit } };
  }
  if (tool === "grep") {
    const grep = {
      pattern: field(input.pattern),
      path: field(input.path) || undefined,
      glob: field(input.include) || undefined,
      // OpenCode's grep returns the matching lines with their paths.
      output_mode: "content",
      wants_lines: false,
    };
    return { ...call, kind: "grep", grep };
  }
  if (tool === "shell") {
    const dir = field(input.workdir);
    const shellCwd = dir ? path.resolve(cwd, dir) : cwd;
    return { ...call, cwd: shellCwd, kind: "shell", shell: { command: field(input.command), cwd: shellCwd } };
  }
  return null;
}

/** What the plugin does with a verdict: `throw`, the refusal it throws for a
 *  deny; nothing for anything else, and the call runs. */
export function reply(verdict) {
  return verdict.action === "deny"
    ? { stdout: ALLOW_OUTPUT, exitCode: 0, throw: verdict.text }
    : { stdout: ALLOW_OUTPUT, exitCode: 0 };
}
