// Copilot CLI's side of the code hook: its camelCase preToolUse payload
// (`sessionId`, `timestamp`, `cwd`, `toolName`, `toolArgs`) as the policy's
// call, and the verdict as the hook output Copilot reads. Copilot denies a
// call whose hook exits non-zero, so the entry exits 0 on every path.
//
// The payload names no call: the call's id is the 64-bit FNV-1a digest of the
// session, the time, the tool and its arguments, which may arrive as a JSON
// string. Copilot starts the hook before every `bash` call, and the entry
// ends one with nothing to judge before node:crypto loads
// (hooks/loom-code-shunt.mjs), so the digest is computed here without it.
// The argument names of `view`, `grep` and `rg` are not documented, so those
// calls are only observed (`enforce: false`); a `view` with no path and a
// `grep` or `rg` with no pattern are not judged, and a search with no path
// covers the tree. The payload's `cwd` is the session's directory, where a
// `bash` call with no `shellId` starts a new shell. One that names a
// `shellId` runs in that earlier shell, which a `cd` may have moved, so it is
// only observed.

import { ALLOW_BY_CLIENT } from "../allow-output.mjs";
import { answerToolOp, field, loomTool } from "./claude-code.mjs";

export const CLIENT = "copilot";
export const ALLOW_OUTPUT = ALLOW_BY_CLIENT[CLIENT];
// An event names a shell segment `Bash:<program>`, after Copilot's `bash` tool.
export const SHELL_PREFIX = "Bash";

// Its model sees a Loom op's MCP tool as the server lists it.
export const mcpTool = loomTool;

// Copilot documents no limit on what one call shows the model.
export const READ_CAPS = Object.freeze({});

// The `view_range` end that reads to the file's last line.
const TO_THE_END = -1;

/** The 64-bit FNV-1a digest of `text`'s UTF-8 bytes as 16 hex digits. The
 *  state is kept in two 32-bit halves: the prime is 2^40 + 0x1b3, so a step
 *  multiplies the state by 0x1b3 (the low half's product carrying into the
 *  high half) and adds the low half, shifted left 8, to the high half. */
function fnv1a64(text) {
  let hi = 0xcbf29ce4;
  let lo = 0x84222325;
  for (const byte of Buffer.from(text)) {
    lo = (lo ^ byte) >>> 0;
    const low = lo * 0x1b3; // under 2^41, so exact
    hi = (Math.imul(hi, 0x1b3) + Math.floor(low / 2 ** 32) + (lo << 8)) >>> 0;
    lo = low >>> 0;
  }
  return hi.toString(16).padStart(8, "0") + lo.toString(16).padStart(8, "0");
}

/** The session a preToolUse or sessionEnd payload names. */
export function sessionOf(payload) {
  return field(payload.sessionId);
}

/** The tool arguments as an object: a JSON string parsed, {} for anything else. */
function argsOf(payload) {
  let args = payload.toolArgs;
  if (typeof args === "string") {
    try {
      args = JSON.parse(args);
    } catch {
      return {};
    }
  }
  return args && typeof args === "object" && !Array.isArray(args) ? args : {};
}

/** A `view` call's lines as the policy's offset and limit: {} for the whole
 *  file (no range: absent, or null as a strict tool schema sends it), and null
 *  for a range it cannot read. `[a, b]` reads lines a to b, `[a, -1]` from a to
 *  the end. */
function viewSpan(range) {
  if (range == null) return {};
  const [a, b] = Array.isArray(range) && range.length === 2 ? range : [];
  if (!Number.isInteger(a) || a < 1 || !Number.isInteger(b)) return null;
  if (b === TO_THE_END) return { offset: a, limit: Number.MAX_SAFE_INTEGER };
  return b >= a ? { offset: a, limit: b - a + 1 } : null;
}

/** The policy's call for a `view`, a `grep` or `rg`, a `bash` command, or a
 *  call of a Loom tool a hook answer names (`tool_call`: Copilot's MCP calls
 *  carry no session); null for any other tool and for a call that lacks the
 *  field it is judged by. */
export function parse(payload) {
  const tool = field(payload.toolName);
  const session = sessionOf(payload);
  const id = JSON.stringify([session, payload.timestamp ?? null, tool, payload.toolArgs ?? null]);
  const call = {
    client: CLIENT,
    session_id: session,
    tool_use_id: fnv1a64(id),
    prompt_id: "",
    cwd: field(payload.cwd) || process.cwd(),
    tool,
    enforce: true,
  };
  const op = answerToolOp(tool);
  if (op) return { ...call, tool: loomTool(op), kind: "tool_call", tool_call: { op } };
  const args = argsOf(payload);
  if (tool === "view") {
    const file = field(args.path) || field(args.file_path);
    const span = viewSpan(args.view_range);
    return file && span ? { ...call, kind: "read", read: { path: file, ...span }, enforce: false } : null;
  }
  if (tool === "grep" || tool === "rg") {
    const pattern = field(args.pattern);
    if (!pattern) return null;
    const grep = {
      pattern,
      path: field(args.path),
      glob: field(args.glob),
      output_mode: field(args.output_mode),
      wants_lines: false,
    };
    return { ...call, kind: "grep", grep, enforce: false };
  }
  if (tool === "bash") {
    const command = field(args.command);
    if (!command) return null;
    return { ...call, kind: "shell", shell: { command, cwd: call.cwd }, enforce: args.shellId == null };
  }
  return null;
}

/** The hook output Copilot reads for a verdict: a deny with the refusal as the
 *  reason it shows the agent; anything else is allow. */
export function reply(verdict) {
  if (verdict.action !== "deny") return { stdout: ALLOW_OUTPUT, exitCode: 0 };
  return {
    stdout: JSON.stringify({ permissionDecision: "deny", permissionDecisionReason: verdict.text }),
    exitCode: 0,
  };
}
