// Claude Code's side of the code hook: its PreToolUse payload as the policy's
// call, and the policy's verdict as the hook output Claude Code reads. The
// rules live in lib/code-policy.mjs. Beside Claude Code's shapes, this file
// holds the helpers the other adapters import: `field`, `record`,
// `toolInput`, `sessionOf`, `loomTool`, `hookOutput` (the output Codex also
// reads), `answerToolOp` and `isRenamePlan`.

import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { promptIdOf } from "../prompt-context.mjs";
import { commandText, normalizeToolName } from "../shell-command.mjs";

export const CLIENT = "claude-code";
export const ALLOW_OUTPUT = ALLOW_BY_CLIENT[CLIENT];
// An event names a shell segment `Bash:<program>`, after Claude Code's shell tool.
export const SHELL_PREFIX = "Bash";

/** What Claude Code shows the model of one call, per tool: a Read returns at
 *  most 25,000 tokens and refuses a whole file over 256 KB with a short
 *  error; a Bash result over 30,000 characters is replaced by a file path and
 *  a preview. A refused read replaced only that much
 *  (lib/code-events.mjs estimateTokensRead). */
export const READ_CAPS = Object.freeze({
  Read: Object.freeze({ tokens: 25_000, refuseBytes: 256 * 1024, refusedTokens: 100 }),
  Bash: Object.freeze({ inlineChars: 30_000 }),
});

// Fields Claude Code's hook payload never carries: Cursor's agent CLI runs a
// Claude Code plugin's hooks with `cursor_version`, `conversation_id` and
// `workspace_roots`, Copilot CLI with `toolName` and `toolArgs`.
const FOREIGN_FIELDS = ["cursor_version", "conversation_id", "workspace_roots", "toolName", "toolArgs"];

/** Whether `payload` comes from another host running this plugin's hooks:
 *  its calls are not Claude Code's, and their events would name the wrong
 *  client. */
export function foreignHost(payload) {
  return FOREIGN_FIELDS.some((k) => Object.hasOwn(payload, k)) || payload.tool_name === "Shell";
}

/** A string field as text: a string as is, a finite number written out, else "". */
export function field(value) {
  if (typeof value === "string") return value;
  return typeof value === "number" && Number.isFinite(value) ? String(value) : "";
}

/** `value` when it is an object that is not an array, else {}. */
export function record(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

/** The tool input object, {} when the payload carries none. */
export function toolInput(payload) {
  return record(payload.tool_input);
}

/** The session a payload names. */
export function sessionOf(payload) {
  return field(payload.session_id);
}

/** A Loom op's MCP tool as the server lists it: `code.symbol` is `loom_code_symbol`. */
export function loomTool(op) {
  return `loom_${op.replaceAll(".", "_")}`;
}

// The Loom tools a hook answer names, under any client's MCP prefix
// (`mcp__loom__`, `MCP:`) or none.
const ANSWER_TOOL_RE = /(?:^|[^A-Za-z0-9])loom_code_(symbol|callers)$/;

/** The op of a call of a Loom tool a hook answer names (`code.symbol`,
 *  `code.callers`), "" for any other tool. A client whose MCP calls carry no
 *  session parses it as a `tool_call`: the server cannot tell that the agent
 *  called the tool after the answer, so the hook records it
 *  (lib/code-policy.mjs). Claude Code's calls carry the session. */
export function answerToolOp(tool) {
  const named = ANSWER_TOOL_RE.exec(tool);
  return named ? `code.${named[1]}` : "";
}

// The Loom rename-plan tool, under any client's MCP prefix or none.
const RENAME_PLAN_RE = /(?:^|[^A-Za-z0-9])loom_code_rename_plan$/;

/** Whether `tool` is the Loom rename-plan tool: its call runs with the
 *  checkout's changed files in its input (`rename_plan`, lib/code-policy.mjs
 *  fillRenamePlan). Claude Code's and Codex's adapters parse it. */
export function isRenamePlan(tool) {
  return RENAME_PLAN_RE.test(tool);
}

/** How Claude Code's model sees a Loom op's MCP tool, so a deferred tool can
 *  be loaded by name: under this plugin (CLAUDE_PLUGIN_ROOT) the tools of its
 *  `.mcp.json` server `loom` are `mcp__plugin_clickhouse-loom_loom__<tool>`;
 *  elsewhere the tool as the server lists it. */
export function mcpTool(op) {
  return process.env.CLAUDE_PLUGIN_ROOT ? `mcp__plugin_clickhouse-loom_loom__${loomTool(op)}` : loomTool(op);
}

/** A Grep call with no output_mode that passes a line-only flag (`-n`, `-A`,
 *  `-B`, `-C`, `context`): the caller wants matching lines. */
function wantsLines(input) {
  if (input.output_mode) return false;
  return ["-n", "-A", "-B", "-C", "context"].some((k) => input[k] !== undefined && input[k] !== false);
}

/** The policy's call for a Read, a Grep, a Bash command or a rename plan;
 *  null for any other tool, and for a payload another host sent (foreignHost). */
export function parse(payload) {
  if (foreignHost(payload)) return null;
  const tool = field(payload.tool_name);
  const input = toolInput(payload);
  const cwd = field(payload.cwd) || process.cwd();
  const call = {
    client: CLIENT,
    session_id: sessionOf(payload),
    tool_use_id: field(payload.tool_use_id),
    prompt_id: field(promptIdOf(payload)),
    cwd,
    tool,
    enforce: true,
  };
  if (tool === "Read") {
    return { ...call, kind: "read", read: { path: field(input.file_path), offset: input.offset, limit: input.limit } };
  }
  if (tool === "Grep") {
    return {
      ...call,
      kind: "grep",
      grep: {
        pattern: input.pattern,
        path: input.path,
        glob: input.glob,
        output_mode: input.output_mode,
        input,
        wants_lines: wantsLines(input),
      },
    };
  }
  if (normalizeToolName(tool) === "Bash")
    return { ...call, kind: "shell", shell: { command: commandText(input), cwd } };
  if (isRenamePlan(tool)) return { ...call, kind: "rename_plan", rename_plan: { input } };
  return null;
}

/** The hook output Claude Code and Codex read for a verdict: `allow` for a
 *  call that runs, a permission decision for deny, the replaced tool input
 *  for rewrite, with the rewrite's permission decision when it has one. */
export function hookOutput(verdict, allow) {
  const hookSpecificOutput = { hookEventName: "PreToolUse" };
  if (verdict.action === "deny") {
    Object.assign(hookSpecificOutput, { permissionDecision: "deny", permissionDecisionReason: verdict.text });
  } else if (verdict.action === "rewrite") {
    if (verdict.decision) hookSpecificOutput.permissionDecision = verdict.decision;
    hookSpecificOutput.updatedInput = verdict.input;
  } else {
    return { stdout: allow, exitCode: 0 };
  }
  return { stdout: JSON.stringify({ hookSpecificOutput }), exitCode: 0 };
}

export function reply(verdict) {
  return hookOutput(verdict, ALLOW_OUTPUT);
}
