// Codex's side of the code hook. Codex has no Read or Grep tool: it reads and
// searches through its shell tool, whose input may be an argv array and may
// name the directory the command runs in (`workdir`). Its payload fields and
// its hook output are Claude Code's.

import path from "node:path";
import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { promptIdOf } from "../prompt-context.mjs";
import { commandText, normalizeToolName } from "../shell-command.mjs";
import { answerToolOp, field, hookOutput, isRenamePlan, loomTool, sessionOf, toolInput } from "./claude-code.mjs";

export const CLIENT = "codex";
export const ALLOW_OUTPUT = ALLOW_BY_CLIENT[CLIENT];
// An event names a shell segment `Bash:<program>`, whatever Codex calls its shell tool.
export const SHELL_PREFIX = "Bash";

// Its model sees a Loom op's MCP tool as the server lists it, whatever
// CLAUDE_PLUGIN_ROOT says.
export const mcpTool = loomTool;

// Codex documents no limit on what one call shows the model.
export const READ_CAPS = Object.freeze({});

// Its payload names the session as Claude Code's does.
export { sessionOf };

/** The policy's call for a shell command, for a call of a Loom tool a hook
 *  answer names (`tool_call`: Codex's MCP calls carry no session) or for a
 *  rename plan; null for any other tool. */
export function parse(payload) {
  const tool = field(payload.tool_name);
  const call = {
    client: CLIENT,
    session_id: sessionOf(payload),
    tool_use_id: field(payload.tool_use_id),
    prompt_id: field(promptIdOf(payload)),
    enforce: true,
  };
  if (isRenamePlan(tool)) {
    const input = toolInput(payload);
    return { ...call, cwd: field(payload.cwd) || process.cwd(), tool, kind: "rename_plan", rename_plan: { input } };
  }
  const op = answerToolOp(tool);
  if (op) {
    return {
      ...call,
      cwd: field(payload.cwd) || process.cwd(),
      tool: loomTool(op),
      kind: "tool_call",
      tool_call: { op },
    };
  }
  if (normalizeToolName(tool) !== "Bash") return null;
  const input = toolInput(payload);
  const base = field(payload.cwd) || process.cwd();
  const cwd = field(input.workdir) ? path.resolve(base, field(input.workdir)) : base;
  return { ...call, cwd, tool, kind: "shell", shell: { command: commandText(input), cwd } };
}

export function reply(verdict) {
  return hookOutput(verdict, ALLOW_OUTPUT);
}
