#!/usr/bin/env node
// loom-test-report: PostToolUse and PostToolUseFailure on a shell command that
// starts a test runner, or whose output shows a pytest refusing the option.
//
// A session that pipes pytest into `tail` sees the totals and not why a test
// failed, and runs the tests again to read it. The SessionStart hook has
// every pytest run of the session write a result file (lib/test-report.mjs);
// when the command just run wrote it, and its visible output names no
// failure's reason, this hook adds a digest of the file to the tool result as
// additionalContext: the totals, the failures grouped by reason, each
// group's first test and where it was raised. At most 700 characters, redacted
// before they are cut. Claude Code runs PostToolUseFailure after a command that
// exits non-zero: the report is read there too, so that it is never left for a
// later command.
//
// A pytest that refuses the option (one started with `-p no:junitxml`) is
// answered once: where the command names that option, whatever its output
// shows, and where the output of any shell command shows the refusal, since a
// wrapper can start that pytest. The hook removes the session's result file,
// which is what the option's line in the session's shell checks for, and
// notes the refusal, so no later command and no later start of the session
// gets the option.
//
// Where the memory plane runs and session memory is not switched off, the
// hook also notes what a pytest run of one test file cost, from the report's
// head, in the session's private state (lib/test-cost.mjs): the session's end
// hands the cost of a slow whole run to memory, and a later session's prompt
// carries it.
//
// No request, a bounded read of one private file, and silence on every
// error. It reads the session's own record of its test runs and sends
// nothing, so it runs in every mode.
//
//   LOOM_TEST_REPORT=off   disable (or the `test_report` install option)

import {
  envSwitch,
  gitToplevel,
  planeEnabled,
  readStdinJson,
  redactSecrets,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { commandText } from "../lib/shell-command.mjs";
import { noteCommand } from "../lib/test-cost.mjs";
import {
  digest,
  newReport,
  refuseReport,
  rejectsOption,
  reportContext,
  reportPath,
  seenReport,
  shownAlready,
  testReportOn,
  visibleOutput,
} from "../lib/test-report.mjs";

const ENABLED = planeEnabled("ledger") && testReportOn();
// What a run cost is memory's: noted only where the session's end may store it.
const COST = planeEnabled("memory") && envSwitch("LOOM_SESSION_MEMORY", true);
// True of a command the option did not reach too (one run in the sandbox).
const REFUSED =
  "Loom: this command's pytest does not accept the report option Loom added (`--junitxml`), and a run that got it ended with `unrecognized arguments`. The option is removed for the rest of this session: run the command again if it ended that way.";

/** The hook's answer for `payload`, or null. */
function answer(payload) {
  const sessionId = payload.session_id;
  const seen = sessionId ? seenReport(sessionId) : null;
  if (!seen) return null;
  const output = visibleOutput(payload);
  const command = commandText(payload.tool_input);
  if (rejectsOption(command, output, reportPath(sessionId))) {
    refuseReport(sessionId);
    return reportContext(payload, REFUSED);
  }
  // Read whatever the output shows: a report left unread would be the next command's.
  const report = newReport(sessionId, seen);
  const cwd = payload.cwd || process.cwd();
  if (COST) noteCommand(sessionId, { command, output, report, cwd });
  if (!report || shownAlready(output)) return null;
  return reportContext(payload, digest(report.xml, { root: gitToplevel(cwd) || cwd, cwd, redact: redactSecrets }));
}

async function main() {
  const found = ENABLED ? answer(await readStdinJson()) : null;
  scheduleExit(0);
  return found;
}

runHookMain(main);
