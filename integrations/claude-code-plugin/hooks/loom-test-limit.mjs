#!/usr/bin/env node
// loom-test-limit: PreToolUse on a shell command that names pytest.
//
// A bug report's test cost line (lib/test-cost.mjs) says what a whole run of
// the repository's slow test file takes, and the shell call timeout such a
// run needs where that is more than the default. A session that starts the
// run with no timeout has it moved to the background when the default is
// reached, and then spends model requests waiting for it and reading its
// output. This hook gives that call the timeout the line named
// (`callLimit`): the command, and every other field of the call, is the
// agent's own, and a call that asks for as much, starts the run in the
// background or selects cases of the file is left as it is. The answer
// replaces the call's input and decides nothing about permission.
//
// It reads the row the session's prompt hook kept in the session's private
// state and sends nothing. The row is the memory plane's: a mode without
// that plane keeps none, and the hook does nothing there. Silence on every
// error.
//
//   LOOM_TEST_REPORT=off   disable (or the `test_report` install option)

import { planeEnabled, readStdinJson, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { callLimit } from "../lib/test-cost.mjs";
import { testReportOn } from "../lib/test-report.mjs";

const ENABLED = planeEnabled("memory") && testReportOn();

/** The hook's answer for `payload`, or null. */
function answer(payload) {
  const input = payload.tool_input;
  if (payload.tool_name !== "Bash" || !payload.session_id || typeof input?.command !== "string") return null;
  const timeout = callLimit(payload.session_id, input, payload.cwd || process.cwd());
  return timeout ? { hookSpecificOutput: { hookEventName: "PreToolUse", updatedInput: { ...input, timeout } } } : null;
}

async function main() {
  const found = ENABLED ? answer(await readStdinJson()) : null;
  scheduleExit(0);
  return found;
}

runHookMain(main);
