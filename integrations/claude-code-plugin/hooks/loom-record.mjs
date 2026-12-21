#!/usr/bin/env node
// One process per event: the host starts this launcher, and it runs the
// event's scripts. A script that only sends data (a tool observation, the
// conversation, usage, the working-memory note, the run's open and close,
// the namespace audit, the session's hand-offs) prints nothing the host
// reads, so one process runs an event's recording scripts, and the host
// waits for it only before a compaction, whose primer reads what they write.
// The scripts whose answer the host does wait for (a prompt's two lookups, a
// bug report's test cost, command conventions and command cost lines, the
// context, the test line and a PR's decisions block offer after a tool call,
// the gates at Stop) run in the hook itself,
// side by side, and what they answer goes to the host as one answer: what has
// come when the wait for each is over, so one that is still running then has
// no answer and the others keep theirs. Of those it starts only the ones
// wired for the call's tool whose plane the install's mode runs, of a
// prompt's three scripts and the test gate at Stop only the ones the
// install's options turn on, and after a shell command the tests line only
// when the command may have written a file, the test report only when it
// starts a test runner or shows a pytest refusing the report's option, and the
// offer only when it ran `gh pr create` or `gh pr edit`: where none is, the
// hook loads no script.
//
//   node loom-record.mjs <Event> [client]
//       what the host runs, with the payload on stdin.
//       At a prompt, after a tool call, at Stop and at SessionEnd the payload
//       goes to a private job file, one detached copy of this script is
//       started on it, and the hook exits; at a prompt it first keeps the
//       run's begin for the copy to ask. The scripts the host waits for run
//       meanwhile, and the hook prints what they answered.
//       With no credential there is nothing to record, and nothing is
//       started; nor is a copy after a tool call the capture script records
//       nothing of (`recordsToolCall`, lib/after-tool.mjs).
//       Before a compaction the event's scripts run here and the hook exits
//       when they have returned: the compaction's primer reads the
//       working-memory note they write. So they do at SessionEnd where
//       LOOM_SESSION_END_WAIT is on, for a host that ends with the client.
//   node loom-record.mjs <Event> <client or -> <job file>
//       the detached copy, and the replay of a job file a dead copy left:
//       runs the event's recording scripts in this one process, each as if
//       the host had started it, then removes the job file.
//
// A prompt's `loom:` switch (lib/session-switches.mjs) is applied first. A
// prompt that is only a switch, whose `off-record` could be kept nowhere
// while the session reads on, or that starts with a verbatim save (`loom:
// save "<text>"`, even one too long to keep) is blocked with the person's
// answer; any other prompt with text after the switch runs on without the
// switch line, the answer as the systemMessage and the agent's line first in
// the context. A switch that sends something (`loom: save`, `loom: work`, and
// `loom: help` in a session bound to a workstream) runs its action
// (lib/switch-actions.mjs), alone on a blocked prompt and otherwise
// beside the scripts the host waits for, whose waits end inside the host's
// timeout for the hook. A prompt that reaches the model also carries what the
// session's earlier saves kept (lib/save-report.mjs), once each, and the
// brief of a workstream the session just continued, after the switch line,
// with the scripts' contexts cut to keep the whole within what the host shows.
// While the session is off the record, and at an `off-record` prompt that
// runs, the hook starts only the scripts the host waits for that send nothing
// (`local`), before a compaction none, and a copy only at a prompt and at the
// end, which runs OFF_RECORDERS: the run's mark.
//
// A hand-off outlives the hook and the host process: the job file is on disk
// before the hook returns, and the copy runs in its own session with no
// inherited stdio (lib/flush-job.mjs), so neither's exit ends it, and the
// host cannot cancel it: a client gives its SessionEnd hooks a second or two
// and ends the ones still running, which is less than one slow request. It
// does not outlive the machine: a host torn down at the client's exit (a
// container whose entrypoint is the client, a CI runner that kills what a
// job leaves behind) loses what a copy had not sent by then, so such a host
// sets LOOM_SESSION_END_WAIT: its SessionEnd hook then runs the event's
// scripts itself, inside the client's budget, and returns when they have:
// the run's close is answered by then, and session memory, the brief and the
// last turns are with the flushers those scripts start, which such a host
// can still end. A copy that cannot be started records nothing for that
// event, and one that dies leaves its job file to be replayed; no cursor has
// moved, so the next Stop sends the conversation turns again.
//
// Each script checks the install's mode and its own switch itself
// (`planeEnabled`, `promptPointersMode`, `promptRecallMode`, `promptContextOn`,
// `gateMode`); the launcher reads the planes and switches of the scripts the
// host waits for (WAITED) only to leave one unloaded. What the launcher does
// itself is the ledger's, keeping the run's begin and counting which store a
// tool call saved to, and memory's: reading the test report at SessionEnd for
// the cost of a run that outlived its command, and noting the runs of a shell
// command for the repository's command conventions and what a slow one took
// for its command cost.

import { recordsToolCall } from "../lib/after-tool.mjs";
import { spawnDetached } from "../lib/flush-job.mjs";
import {
  agentMode,
  envSwitch,
  gateHoldsStop,
  parsePayload,
  planeEnabled,
  printHookAnswer,
  promptContextOn,
  promptPointersMode,
  promptRecallMode,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHooksTogether,
} from "../lib/loom-client.mjs";
import { hookClient } from "../lib/hook-client.mjs";
import { readStdinText } from "../lib/hook-stdin.mjs";
import { hostText } from "../lib/host-text.mjs";
import { keepRunBegin, runLedgerEnabled, switchContext } from "../lib/run-hook.mjs";
import { prCallOf } from "../lib/run-code.mjs";
import { SIGNAL_EVENTS, claimSend, endRunState, noteSignal, progressDue, snapshotOf } from "../lib/run-progress.mjs";
import { withDueNotices } from "../lib/save-report.mjs";
import { actionFailedLine, applyPromptSwitch, noRecallNow, offView } from "../lib/session-switches.mjs";
import { commandText, readsOnly } from "../lib/shell-command.mjs";
import { useHooksServer } from "../lib/plugin-options.mjs";
import { startsRunner } from "../lib/test-gate.mjs";
import { countsRuns, endReport, reportPath, showsRefusal, testReportOn, visibleOutput } from "../lib/test-report.mjs";
import { readPrivateFile, removeFile } from "../lib/tmp-state.mjs";

/** How long a prompt's hook takes at most: 2 s under the 30 s Claude Code
 *  gives a UserPromptSubmit hook, which hooks.json does not raise; the host
 *  kills a hook past it with no answer. */
export const PROMPT_HOOK_ANSWER_MS = 28_000;

/** The scripts each event records with, in the order they start. At
 *  SessionEnd loom-run reads the recalled-key stash before
 *  loom-session-memory removes it, and loom-working-memory writes the note
 *  only of a session that ended inside a turn just then, which no Stop wrote.
 *  A permission prompt, a notification, an interrupt and a question asked in
 *  the session only report the run's wait or turn (loom-run). */
export const RECORDERS = {
  UserPromptSubmit: ["loom-run", "loom-namespace-health"],
  PreToolUse: ["loom-run"],
  PermissionRequest: ["loom-run"],
  Notification: ["loom-run"],
  Interrupt: ["loom-run"],
  PostToolUse: ["loom-capture"],
  PostToolUseFailure: ["loom-capture"],
  PreCompact: ["loom-capture", "loom-working-memory", "loom-session-memory", "loom-session-brief", "loom-file-context"],
  Stop: ["loom-capture", "loom-conversation", "loom-usage", "loom-working-memory", "loom-session-memory", "loom-run"],
  SessionEnd: [
    "loom-capture",
    "loom-conversation",
    "loom-run",
    "loom-working-memory",
    "loom-session-memory",
    "loom-session-brief",
  ],
};

/** What a session off the record still records: the run's mark at a prompt
 *  and at its end, and its turn and wait (lib/off-record-gate.mjs lets
 *  nothing else out): loom-capture reports after a tool call only the wait it
 *  clears or the turn it reopens. At the end capture and session memory send
 *  nothing and remove the session's local state, as they do for a session on
 *  the record. */
export const OFF_RECORDERS = {
  UserPromptSubmit: ["loom-run"],
  PreToolUse: ["loom-run"],
  PermissionRequest: ["loom-run"],
  Notification: ["loom-run"],
  Interrupt: ["loom-run"],
  PostToolUse: ["loom-capture"],
  PostToolUseFailure: ["loom-capture"],
  Stop: ["loom-run"],
  SessionEnd: ["loom-capture", "loom-run", "loom-session-memory"],
};
// The events recorded only for the run's turn and wait (loom-run); off the
// record a Stop is one too.
const SIGNAL_ONLY = new Set(["PreToolUse", "PermissionRequest", "Notification", "Interrupt"]);
const signalOnly = (event, off) => SIGNAL_ONLY.has(event) || (off && event === "Stop");
const recordersFor = (event, off) => (off ? (OFF_RECORDERS[event] ?? []) : RECORDERS[event]);

/** Whether `event`'s recording scripts run in the hook, which exits when they
 *  have returned: before a compaction, and at SessionEnd where
 *  LOOM_SESSION_END_WAIT is on, for a host that is torn down when the client
 *  exits and would end a detached copy before it had sent anything. */
function recordedInHook(event, env = process.env) {
  return event === "PreCompact" || (event === "SessionEnd" && envSwitch("LOOM_SESSION_END_WAIT", false, env));
}

// Why a test failed rides the test command whose output was cut. It reads the
// session's own report and sends nothing, so it runs in every mode. A pytest
// that refuses the report's option may be one a wrapper started (`just test`,
// a script), which reads as no test runner: its refusal is read from the
// output of any shell command.
const TEST_REPORT = {
  script: "loom-test-report",
  tools: "Bash",
  planes: ["ledger"],
  local: true,
  on: testReportOn,
  when: (payload) =>
    startsRunner(commandText(payload.tool_input)) ||
    showsRefusal(visibleOutput(payload), reportPath(payload.session_id)),
};

/** The scripts whose answer the host waits for, in the order their answers
 *  are joined: they run in the hook. `tools` is the matcher a script has as a
 *  hook of its own, read as Claude Code reads one (names take the whole tool
 *  name, an expression any part of it); `planes` are the planes the script
 *  needs, every one of them; `on` is the switch a script returns at once
 *  without, read as the script reads it; `when` reads the payload for a call
 *  the script has nothing to say about; `waitMs` is how long its answer is
 *  waited for where that is less than the launcher's own wait
 *  (`runHooksTogether`). `recall` marks a lookup a `loom: no-recall` skips,
 *  and `local` a script that sends nothing, the only kind that runs while
 *  the session is off the record. */
export const WAITED = {
  UserPromptSubmit: [
    { script: "loom-prompt-pack", planes: ["code"], recall: true, on: (env) => promptPointersMode(env) !== "off" },
    // A bug report's test cost, command conventions and command cost lines
    // need neither the code plane nor the pointers: they come after the
    // pointer block, or alone where there is none.
    {
      script: "loom-prompt-rows",
      planes: ["memory"],
      recall: true,
      on: (env) => promptContextOn(env) && testReportOn(env),
    },
    { script: "loom-prompt-recall", planes: ["memory"], recall: true, on: (env) => promptRecallMode(env) !== "off" },
  ],
  PostToolUse: [
    // A read's result is held no longer than the script holds it as a hook of
    // its own (its READ_EXIT_MS).
    { script: "loom-file-context", tools: "Read|Grep|Bash", planes: ["memory"], recall: true, waitMs: 2000 },
    // The directory validator allows a plugin server's tools
    // (mcp__plugin_<plugin>_<server>__) and warns on mcp__loom__, a user-scope server.
    {
      script: "loom-mentor-hint",
      tools: "mcp__plugin_clickhouse-loom_loom__.*",
      planes: ["memory", "code"],
      local: true,
    },
    { script: "loom-blast-radius", tools: "Edit|Write|MultiEdit", planes: ["code"] },
    // The test line rides a command that may have written a file. One that only
    // reads wrote none: a file changed out of the hooks' sight waits for the next
    // command that names it and may have written.
    {
      script: "loom-test-gate",
      tools: "Bash|PowerShell",
      planes: ["code"],
      when: (payload) => !readsOnly(commandText(payload.tool_input)),
    },
    TEST_REPORT,
    // The offer of a PR's decisions block, after a `gh pr create` or `gh pr edit` that
    // ran: waited for a second past its own budget (OFFER_BUDGET_MS, lib/pr-offer.mjs),
    // which this launcher does not load for every event.
    {
      script: "loom-pr-offer",
      tools: "Bash|PowerShell",
      planes: ["ledger"],
      when: (payload) => prCallOf("PostToolUse", payload) !== null,
      waitMs: 6000,
    },
  ],
  // A test command that exits non-zero is a failed call: its report is read here,
  // so that no later command's result carries its digest.
  PostToolUseFailure: [TEST_REPORT],
  Stop: [
    // A held stop is one more model request: only where the install asks for it.
    { script: "loom-test-gate", planes: ["code"], on: gateHoldsStop },
    { script: "loom-validate-gate", planes: ["memory"] },
    { script: "loom-namespace-health", planes: ["memory"] },
  ],
};

/** Whether the matcher `tools` takes `toolName`, as Claude Code decides it. */
export function matchesTool(tools, toolName) {
  if (/^[\w|]+$/.test(tools)) return tools.split("|").includes(toolName);
  return new RegExp(tools).test(toolName);
}

/** The rows of `event` the host waits for on `payload`, in this mode and
 *  with these switches. A payload that names no tool starts no script wired
 *  for one. With the session's `view`, an off session starts only the local
 *  rows and a no-recall prompt (`noRecallNow`, which reads the raw payload's
 *  switch) no lookup. */
function waitedRows(event, payload, env = process.env, view = null) {
  return (WAITED[event] || [])
    .filter((row) => row.planes.every((plane) => planeEnabled(plane, env)))
    .filter((row) => !row.on || row.on(env))
    .filter((row) => !row.tools || matchesTool(row.tools, payload.tool_name || ""))
    .filter((row) => !row.when || row.when(payload))
    .filter((row) => !view?.off || row.local)
    .filter((row) => !row.recall || !view || !noRecallNow(payload, view, event));
}

/** The scripts of those rows. */
export function waitedScripts(event, payload, env = process.env) {
  return waitedRows(event, payload, env).map((row) => row.script);
}

function run(raw, names, payload, waits, opts) {
  return runHooksTogether(
    raw,
    names.map((name) => new URL(`./${name}.mjs`, import.meta.url).href),
    payload,
    waits,
    opts,
  );
}

/** A switch's action (applyPromptSwitch's `action`), its library loaded for it
 *  alone: its answer, or actionFailedLine's where the library does not load.
 *  Never rejects. */
function act(switched, payload) {
  const scopeOf = () => resolveScope(payload.cwd || process.cwd());
  return import("../lib/switch-actions.mjs").then(
    ({ runSwitchAction }) => runSwitchAction(switched, payload),
    () => ({ person: actionFailedLine(switched.action, { view: switched.view, scopeOf }), agent: "" }),
  );
}

/** Whether the scripts `names` record anything of `payload` at `event`. After
 *  a tool call loom-capture records an observation (`recordsToolCall`, never
 *  off the record) or a run report (`due`, the hook's one progressDue answer);
 *  every other recorder always records (the ledger runs in every mode). */
function records(event, payload, names, off, due) {
  const afterTool = event === "PostToolUse" || event === "PostToolUseFailure";
  return names.some((name) => name !== "loom-capture" || !afterTool || due || (!off && recordsToolCall(payload)));
}

/** One answer for the host from what each script answered, in their order,
 *  each on a line of its own: the reasons of the gates that hold a stop as one
 *  block, else the context the scripts add as one context; null when none
 *  answered. A switch's lines (`switched`, from applyPromptSwitch) lead: the
 *  person's as the systemMessage, which the model never sees, so the agent's
 *  line, or the person's where the switch has none, opens the context, and
 *  the workstream briefs due (`switched.briefs`) follow it. Past `maxBytes`
 *  of UTF-8 the scripts' contexts go whole, from the last, so a brief reaches
 *  the agent inline and a recalled-data block keeps its close tag; the context is
 *  counted as the host gets it, what is not drawn written as its escape
 *  (lib/host-text.mjs). The host shows one systemMessage: the switch's, else
 *  the first script's (the file context's documents-off notice). */
export function mergedAnswer(event, answers, switched = {}, { maxBytes = Infinity } = {}) {
  const all = (answers || []).filter(Boolean);
  const reasons = all.filter((a) => a.decision === "block" && a.reason).map((a) => a.reason);
  if (reasons.length) return { decision: "block", reason: reasons.join("\n") };
  const { person, agent, briefs = [] } = switched;
  const lead = [person && (agent || person), ...briefs].filter(Boolean).map(hostText);
  const scripts = all
    .map((a) => a.hookSpecificOutput?.additionalContext)
    .filter(Boolean)
    .map(hostText);
  while (scripts.length && Buffer.byteLength([...lead, ...scripts].join("\n")) > maxBytes) scripts.pop();
  const context = [...lead, ...scripts].join("\n");
  const answer = context ? { hookSpecificOutput: { hookEventName: event, additionalContext: context } } : null;
  const systemMessage = person || all.find((a) => a.systemMessage)?.systemMessage;
  return systemMessage ? { systemMessage, ...answer } : answer;
}

/** The run's begin goes to the session's run state before the copy that asks
 *  it is started (loom-run has the rules): a SessionEnd that comes before
 *  that copy has run finds the begin, asks it and closes the run, and the
 *  copy then asks nothing. */
function keepBegin(payload, view) {
  try {
    if (!planeEnabled("ledger") || !runLedgerEnabled() || !resolveToken()) return;
    if (payload.session_id) keepRunBegin(payload, () => resolveScope(payload.cwd || process.cwd()), { view });
  } catch {
    /* nothing kept: the copy asks no begin, and the hook still hands off and looks up */
  }
}

async function hook(script, event, client) {
  // An invalid endpoint throws here, before a job file is written or a copy started.
  resolveServerUrl();
  const raw = await readStdinText();
  // Parsed once: the hook reads the switch, the tool's name and the run's begin
  // from it, and the scripts it runs read it too.
  const payload = parsePayload(raw);
  // A prompt's `loom:` switch is applied before anything else reads the
  // session; the scripts get the prompt without it, and the job of an off
  // session says so (`loom_off_record`). Under Claude Code the argv names no
  // client, so the switch's words are hookClient()'s. The view is read toward
  // off: an `off-record` prompt is off whatever could be written.
  const switched =
    event === "UserPromptSubmit"
      ? applyPromptSwitch(payload, { client: hookClient(), context: () => switchContext(payload) })
      : { view: offView(payload) };
  const { off } = switched.view;
  const base = switched.stripped ?? payload;
  const sent = off ? { ...base, loom_off_record: true } : base;
  let job = sent === payload ? raw : JSON.stringify(sent);
  if (switched.block) {
    // A prompt that is only a switch, one whose `off-record` could be kept
    // nowhere while the session reads on, or one that starts with a verbatim
    // save, even one too long to keep: the person reads the answer, and nothing
    // else runs but the switch's action, which answers it.
    process.stdin.destroy();
    const { person } = switched.action ? await act(switched, payload) : switched;
    return printHookAnswer({ decision: "block", reason: person }, () => process.exit(0));
  }
  // Not awaited here: the action runs beside the scripts the host waits for.
  const acted = switched.action ? act(switched, payload) : null;
  // The session's test report goes with the session, whatever else is recorded. A
  // run that had not ended when its command returned wrote the report since: what
  // it cost is read first, for the session's hand-off to memory. The library
  // that reads it is loaded for this event only.
  if (event === "SessionEnd") {
    if (planeEnabled("memory") && testReportOn()) (await import("../lib/test-cost.mjs")).settleRun(payload.session_id);
    endReport(payload.session_id);
    endRunState(payload.session_id);
  }
  if (recordedInHook(event)) {
    // Left open, a stdin its host never closes would hold this process
    // through the exit grace after the records are sent.
    process.stdin.destroy();
    return run(job, recordersFor(event, off));
  }
  // Started first: they share what the hook looks up about the checkout below.
  // The raw payload: a no-recall prompt is told by its switch line.
  const rows = waitedRows(event, payload, process.env, switched.view);
  const names = rows.map((row) => row.script);
  const waits = rows.map((row) => row.waitMs);
  const prompt = event === "UserPromptSubmit";
  const waited = names.length
    ? run(job, names, sent, waits, {
        alongside: acted,
        waitCapMs: prompt ? PROMPT_HOOK_ANSWER_MS - process.uptime() * 1000 : Infinity,
      })
    : null;
  // The runs of a shell command, failed or not, where the session's commands
  // are counted for the command conventions (`countsRuns`), asked here to
  // leave the library unloaded where they are not. The plane it asks for is
  // named here too, as each script names the planes of what it does. An off
  // session's commands are not noted.
  if (
    !off &&
    event.startsWith("PostToolUse") &&
    payload.tool_name === "Bash" &&
    planeEnabled("memory") &&
    countsRuns()
  ) {
    const { noteRuns } = await import("../lib/command-flags.mjs");
    noteRuns(payload.session_id, commandText(payload.tool_input), payload.cwd);
    // And what the call cost, for the repository's command cost row.
    const { noteCall } = await import("../lib/command-cost.mjs");
    noteCall(payload.session_id, payload);
  }
  // Which store a call saved to, for the run's close (lib/store-writes.mjs); an
  // off session's calls are not counted.
  if (event === "PostToolUse" && !off && planeEnabled("ledger") && runLedgerEnabled()) {
    (await import("../lib/store-writes.mjs")).noteStoreWrite(payload);
  }
  // An agent's token is left to the copy, or at a prompt to what the hook runs
  // anyway: renewing one is a request. An off session's copy runs only for the
  // run's mark and its turn and wait (OFF_RECORDERS). Whether a tool call is
  // due a run report is asked once: it decides both the copy and the stamp.
  const copies = !off || Object.hasOwn(OFF_RECORDERS, event);
  const ledger = planeEnabled("ledger") && runLedgerEnabled() && Boolean(payload.session_id);
  const afterTool = event === "PostToolUse" || event === "PostToolUseFailure";
  const due = ledger && afterTool && progressDue(event, sent, { off, turns: true, statusByEvent: true });
  const copied = copies && records(event, sent, recordersFor(event, off), off, due) && (agentMode() || resolveToken());
  // The session's turn and wait are written here, in the process the host
  // started, never in the copy: a copy that ran late would undo a newer
  // event. The copy sends the stamped snapshot its job carries.
  const signal =
    copied && ledger
      ? SIGNAL_EVENTS.has(event)
        ? noteSignal(event, payload, { turns: true })
        : due && claimSend(payload.session_id, { turns: true })
      : null;
  if (signal) job = JSON.stringify({ ...sent, loom_run_signal: snapshotOf(signal) });
  // An event recorded only for the run's turn and wait that changed neither
  // (a permission notification after the PermissionRequest that noted it), or
  // with the run ledger off, leaves its one recorder nothing to send.
  if (copied && (signal || !signalOnly(event, off))) {
    if (event === "UserPromptSubmit") keepBegin(sent, switched.view);
    spawnDetached([script, event, client || "-"], job, { kind: `record-${event}` });
  }
  if (event === "SessionEnd" && !copied) {
    // loom-session-memory removes the session's command conventions and
    // command cost state at its end; it runs in no copy with no credential.
    (await import("../lib/command-flags.mjs")).endFlags(payload.session_id);
    (await import("../lib/command-cost.mjs")).endCommands(payload.session_id);
  }
  // The prompt reaches the model: what earlier saves kept is due after its
  // own lines. The systemMessage is the person's alone, so the agent reads the
  // person's line where a part has no line of its own.
  const lines = prompt
    ? withDueNotices(payload.session_id, acted ? await acted : switched, { agentKeys: !off, personToAgent: true })
    : switched;
  // A workstream brief must reach the agent inline: the context stays within
  // what the host shows whole.
  const maxBytes = lines.briefs?.length ? (await import("../lib/session-start.mjs")).PRIMER_TEXT_MAX : Infinity;
  const answer = mergedAnswer(event, waited ? await waited : [], lines, { maxBytes });
  // Exits itself: a host that never closes stdin would hold the process open.
  if (answer) printHookAnswer(answer, () => process.exit(0));
  else process.exit(0);
}

async function replay(event, jobPath) {
  // A replay from the agent's shell goes to the hooks' server.
  useHooksServer();
  let raw = null;
  try {
    raw = readPrivateFile(jobPath);
  } catch {
    /* missing, or not a file of ours: nothing to record */
  }
  if (raw !== null) {
    const payload = parsePayload(raw);
    await run(raw, recordersFor(event, offView(payload).off));
  }
  removeFile(jobPath);
}

const [, script, event, client, jobPath] = process.argv;
// Every path ends quietly: a hook never fails the host session.
if (Object.hasOwn(RECORDERS, event)) {
  if (jobPath) replay(event, jobPath).catch(() => {});
  else hook(script, event, client).catch(() => process.exit(0));
}
