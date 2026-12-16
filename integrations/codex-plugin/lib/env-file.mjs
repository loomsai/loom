// The file the client names for the session's shell (Claude Code's
// CLAUDE_ENV_FILE), whose text it runs before each shell command of the
// session. Claude Code names a file of the session's own, under its session
// id, so a `/clear` starts with a new one; a resume and a compaction name the
// session's file again, which may still hold the lines its earlier starts
// added. It imports only `fs`: the test limit hook, which runs before every
// pytest command, loads it through lib/test-report.mjs.

import fs from "node:fs";

/** Append `line` to the shell file `envFile` unless the file holds it already
 *  (the SessionStart hook also runs at a resume and after a compaction), on a
 *  line of its own: true when the file holds the line after. With `marker`,
 *  which ends every line that sets the same variable, the test is whether
 *  `line` is the last of those: the last one wins in the shell, so a value
 *  set again after another one is appended again. */
export function appendEnvLine(envFile, line, { marker = "" } = {}) {
  try {
    let held = "";
    try {
      held = fs.readFileSync(envFile, "utf8");
    } catch {
      /* the client has not created it: the line is its first */
    }
    const holds = marker ? held.split("\n").findLast((l) => l.endsWith(marker)) === line : held.includes(line);
    if (!holds) fs.appendFileSync(envFile, `${held && !held.endsWith("\n") ? "\n" : ""}${line}\n`);
    return true;
  } catch {
    return false;
  }
}
