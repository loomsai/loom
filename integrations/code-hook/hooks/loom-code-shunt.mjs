#!/usr/bin/env node
// loom-code-shunt — PreToolUse: the code hook's entry. Inside a loom-indexed
// repository it refuses a whole-file read of a file over LOOM_SHUNT_MAX_LINES
// with the file's declarations, a one-file grep for a symbol with its
// definition and, with LOOM_SHUNT_READ_CAP set, a ranged read longer than the
// cap with the declarations in its span; under Claude Code and Codex it
// answers a GitHub issue search from the tracker record.
//
// One policy for every client (lib/code-policy.mjs, whose rules are
// lib/code-shunt.mjs, and lib/tracker-shunt.mjs for the issue search), and one
// thin adapter per client (lib/adapters/<client>.mjs) that turns the client's
// payload into a call and the verdict into the client's output. The client is
// the one hookClient() (lib/hook-client.mjs) names: the script's second
// argument, after the event (`PreToolUse codex`), else LOOM_CLIENT. With none
// named, or one with no adapter, it is Claude Code.
//
// Claude Code starts it before a Read or a Grep, and before a shell command
// one of whose subcommands runs a program hooks.json lists, one handler per
// program: `cat`, `bat`, `less`, `more`, `nl`, `tac`, `head`, `tail`, `sed`,
// `grep`, `rg` and `gh`. Any other shell command starts no process. Codex
// reads files through its shell and starts it before every shell command.
// Cursor (Grok Build) and Copilot CLI start it as `PreToolUse cursor` /
// `PreToolUse copilot` before the tools their hook config matches, and Gemini
// CLI as `PreToolUse gemini` before a read_file, a grep_search, a
// run_shell_command and a call of the Loom tool an answer named. The three
// start it as `SessionEnd <client>` when a session ends, which posts the
// session's events now rather than at the next idle sweep, unless the session
// is off the record. OpenCode runs the policy in its own process
// (opencode/plugin.mjs), not through this entry. A shell command with no read
// or search in it, and under Claude Code and Codex no issue search, is not
// judged: under every client but Codex it ends here, before the policy loads.
//
// One call may start several processes: a command that runs two listed
// programs, or one Claude Code cannot split into subcommands, starts each
// handler. The first to claim the call (claimCall) judges it; the others
// print the allow output, so the call is judged and recorded once.
//
// The code rules run while planeEnabled("code") and LOOM_CODE_SHUNT are on;
// the issue search asks the tracker, which also needs planeEnabled("memory")
// (lib/tracker-shunt.mjs). Neither runs off the record or for a tool call of
// a `loom: no-recall` prompt (lib/session-switches.mjs): the native tool runs.
//
// Every read or search it judges in an indexed repository is recorded in the
// session's event spool (lib/code-events.mjs), which a detached flusher posts
// to code.hook_events; LOOM_SHUNT_REPORT=off records nothing. Under a client
// whose MCP calls carry no session (Codex, Cursor, Copilot CLI, Gemini CLI) it
// also sees a call of a Loom tool an answer named, which it records and never
// refuses. Under Claude Code and Codex it sees a call of the Loom rename-plan
// tool, which runs allowed with the checkout's changed files added to its
// input, files the plan never edits (lib/code-policy.mjs fillRenamePlan).
//
// Output: the client's allow output (nothing for Claude Code and Codex, `{}`
// for Cursor, Copilot CLI and Gemini CLI), one `deny` whose reason carries the
// index's answer, or the tool input replaced. The reason is written with what
// is not drawn as its escape (lib/host-text.mjs); a replaced input is written
// as given.
// Whatever fails or hangs (the adapter's import, the payload, the policy), the
// hook prints the allow output and exits 0 by HOOK_DEADLINE_MS. This file and
// the modules it imports statically import nothing that could fail or hang.
import fs from "node:fs";
import { ALLOW_BY_CLIENT } from "../lib/allow-output.mjs";
import { HOOK_DEADLINE_MS } from "../lib/code-contract.mjs";
import { hookClient } from "../lib/hook-client.mjs";
import { readStdinObject } from "../lib/hook-stdin.mjs";
import { ghIssueSearchInCommand, parseBashBulkSegments } from "../lib/shell-command.mjs";

const ADAPTERS = Object.freeze({
  "claude-code": "../lib/adapters/claude-code.mjs",
  codex: "../lib/adapters/codex.mjs",
  cursor: "../lib/adapters/cursor.mjs",
  copilot: "../lib/adapters/copilot.mjs",
  gemini: "../lib/adapters/gemini.mjs",
});
// The clients whose Loom plugin answers a GitHub issue search from the tracker
// (lib/tracker-shunt.mjs); in another client the command is judged as any other.
const TRACKER_CLIENTS = new Set(["claude-code", "codex"]);
const START = Date.now();
const named = hookClient();
const client = Object.hasOwn(ADAPTERS, named) ? named : "claude-code";
const allow = ALLOW_BY_CLIENT[client] ?? "";

let printed = false;
/** Print the reply at most once, then exit 0 once stdout has drained. */
function finish(text) {
  if (printed) return;
  printed = true;
  try {
    process.stdout.write(text ? `${text}\n` : "", () => process.exit(0));
  } catch {
    process.exit(0);
  }
}
// A closed stdout must not turn into a crash: every client reads exit 0 as allow.
process.stdout.on("error", () => process.exit(0));
// Held, not unref'd: a module that stalls with nothing pending still ends in
// the allow output rather than an exit with none.
setTimeout(() => finish(allow), HOOK_DEADLINE_MS);

/** Whether this process judges the call: the first of the processes started
 *  for it creates its claim file, keyed by session and tool call, and the
 *  others find it there. A call with no id, or a claim file that cannot be
 *  created for any other reason, is judged: judging twice is safe. tmp-state
 *  loads node:crypto, so it is imported only for a call there is to judge. */
async function claimCall(call) {
  if (!call.tool_use_id) return true;
  try {
    const { tmpStatePath } = await import("../lib/tmp-state.mjs");
    const file = tmpStatePath("code-call", `${call.session_id}|${call.tool_use_id}`, { ext: ".claim" });
    fs.closeSync(fs.openSync(file, "wx", 0o600));
    return true;
  } catch (e) {
    return e?.code !== "EEXIST";
  }
}

/** What `adapter` prints for `verdict`. A refusal's text is written as a hook
 *  hands text to its host, by a module loaded here: the entry's static imports
 *  stay the ones that cannot fail or hang. A replaced tool input is data the
 *  tool reads, and is written as given. */
async function replyTo(adapter, verdict) {
  if (verdict.action !== "deny") return adapter.reply(verdict).stdout;
  const { hostText } = await import("../lib/host-text.mjs");
  return adapter.reply({ ...verdict, text: hostText(verdict.text) }).stdout;
}

async function main() {
  const payload = await readStdinObject();
  if (process.argv[2] === "SessionEnd") return finish(await endSession(payload));
  const adapter = await import(ADAPTERS[client]);
  const call = adapter.parse(payload);
  if (!call) return finish(adapter.ALLOW_OUTPUT);
  const ctx = {
    deadline: START + HOOK_DEADLINE_MS,
    segments: [],
    mcpTool: adapter.mcpTool,
    readCaps: adapter.READ_CAPS,
    shellPrefix: adapter.SHELL_PREFIX,
  };
  const search = call.kind === "shell" && TRACKER_CLIENTS.has(client) && ghIssueSearchInCommand(call.shell.command);
  if (call.kind === "shell") ctx.segments = parseBashBulkSegments(call.shell.command);
  const judged = call.kind !== "shell" || Boolean(search) || ctx.segments.length > 0;
  // Nothing to judge. Codex goes on while the checkout's repository entry has
  // lapsed: it starts this before every shell command, and the judge renews
  // the entry. While the entry is fresh, the policy is not loaded.
  if (!judged && (client !== "codex" || !(await import("../lib/repo-due.mjs")).lookupDue(call.cwd)))
    return finish(adapter.ALLOW_OUTPUT);
  const { noRecallNow, offView } = await import("../lib/session-switches.mjs");
  // The session is the adapter's: Cursor names it conversation_id, Copilot CLI sessionId.
  const view = offView({ ...payload, session_id: call.session_id });
  if (view.off || noRecallNow(payload, view, "PreToolUse")) return finish(adapter.ALLOW_OUTPUT);
  if (judged && !(await claimCall(call))) return finish(adapter.ALLOW_OUTPUT);
  if (search) {
    const { judgeTracker } = await import("../lib/tracker-shunt.mjs");
    const verdict = await judgeTracker(call, search, ctx);
    if (verdict) return finish(await replyTo(adapter, verdict));
  }
  const { judge } = await import("../lib/code-policy.mjs");
  return finish(await replyTo(adapter, await judge(call, ctx)));
}

/** The end of a session: flush its event spools while the code plane runs
 *  (the flusher posts only then), and give the client's allow output. Off the
 *  record the spools wait for the idle sweep, as the capture hook leaves them. */
async function endSession(payload) {
  const adapter = await import(ADAPTERS[client]);
  const { planeEnabled } = await import("../lib/loom-client.mjs");
  if (!planeEnabled("code")) return adapter.ALLOW_OUTPUT;
  const session = adapter.sessionOf(payload);
  const { offView } = await import("../lib/session-switches.mjs");
  if (!offView({ ...payload, session_id: session }).off) (await import("../lib/code-events.mjs")).flushSession(session);
  return adapter.ALLOW_OUTPUT;
}

main().catch(() => finish(allow));
