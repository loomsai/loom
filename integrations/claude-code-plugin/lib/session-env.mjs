// The session's run id in its shell: LOOM_RUN_ID, which the
// `prepare-commit-msg` block that `loom git-hook install` adds writes into a
// commit message as a `Loom-Run:` trailer, so a merged pull request names the
// run that made it. The line goes to the file the client names for the
// session's shell (lib/env-file.mjs). Nothing here sends a request.

import { appendEnvLine } from "./env-file.mjs";
import { hookClient } from "./hook-client.mjs";
import { planeEnabled } from "./loom-client.mjs";
import { RUN_ID_RE, runLedgerEnabled, sessionRunId } from "./run-hook.mjs";

// Ends every line this module writes: the last one is the id the shell holds.
const RUN_ID_MARKER = "# loom: session run id";

/** The line that sets the session's run id in its shell. The caller checks
 *  the id against RUN_ID_RE, which allows no quote, space or newline, so the
 *  shell that reads the file runs nothing of it. */
export const runIdEnvLine = (runId) => `export LOOM_RUN_ID='${runId}'  ${RUN_ID_MARKER}`;

/** Set LOOM_RUN_ID in the shell of the session of `payload`. The id is the
 *  one Claude Code started with, when that is a run id: a script that begins
 *  a run and starts the agent exports it, and the session's commits then
 *  name that run. A hook's environment holds none of the file's lines, so
 *  that id is never one this module wrote. Else it is the session's run id:
 *  the one run.begin answered, or `cc-<session id>`, which the first start
 *  exports before any begin. A start (a resume, a compaction) whose id is not
 *  the file's last run id line appends it, and the last line wins in the
 *  shell. Only under Claude Code, which names the file, with the run ledger
 *  on; not on Windows, where the shell tool may not read a POSIX shell's
 *  file, and not for a session that starts off the record. True when the
 *  file's last run id line sets the id. */
export function exportRunId(
  payload,
  { env = process.env, platform = process.platform, client = hookClient(process.argv, env), view = null } = {},
) {
  if (!env.CLAUDE_ENV_FILE || platform === "win32" || client !== "claude-code" || view?.off) return false;
  if (!planeEnabled("ledger", env) || !runLedgerEnabled(env)) return false;
  const inherited = env.LOOM_RUN_ID || "";
  const runId = RUN_ID_RE.test(inherited) ? inherited : sessionRunId(payload?.session_id, { client });
  return RUN_ID_RE.test(runId) && appendEnvLine(env.CLAUDE_ENV_FILE, runIdEnvLine(runId), { marker: RUN_ID_MARKER });
}
