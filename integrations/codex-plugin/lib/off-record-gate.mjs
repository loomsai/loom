// The send gate: while a hook's session is off the record, the one transport
// (`requestJson` in lib/loom-client.mjs) sends only the run ledger's mark,
// a run.begin with its goal and checkout withheld and a run.complete with no
// final response, both marked `metadata.off_record`, and the run's turn and
// wait (a run.progress that carries nothing else). Everything else answers as
// a request that never reached the server.
//
// `armSendGate` runs where a hook reads its payload and sets
// LOOM_GATE_OFF in the process's environment, which the detached copies and
// flushers a hook starts inherit. Imports only the other off-the-record
// modules: lib/loom-client.mjs imports this one.

import { offView } from "./session-switches.mjs";

export const OFF_GOAL = "(off the record)";

/** Gate this process's sends when `payload`'s session is off the record:
 *  a job the launcher stamped off, or the record (both read by `offView`). */
export function armSendGate(payload, env = process.env) {
  if (offView(payload, { env }).off) env.LOOM_GATE_OFF = "1";
  else delete env.LOOM_GATE_OFF;
}

/** The keys of a run.progress an off session sends: the run, its turn and its wait. */
export const OFF_PROGRESS_KEYS = new Set([
  "org",
  "namespace",
  "session_id",
  "run_id",
  "turn_open",
  "waiting",
  "signal_seq",
]);

/** Whether `op` with `body` is the ledger mark an off session may send. */
export function offAllows(op, body) {
  if (op === "run.progress") return Boolean(body) && Object.keys(body).every((k) => OFF_PROGRESS_KEYS.has(k));
  if (body?.metadata?.off_record !== true) return false;
  if (op === "run.begin")
    return (
      body.goal === OFF_GOAL &&
      body.user_request === "" &&
      body.presence !== "on" &&
      !body.branch &&
      !body.head_sha &&
      !body.base_commit
    );
  if (op === "run.complete")
    return (
      body.final_response === "" &&
      !["recalled_keys", "memories_used", "checks", "commits", "pr_number", "summary"].some((k) => k in body)
    );
  return false;
}

/** null when `url` may be sent; else the answer of a request that never left
 *  the machine (code OFF_RECORD). */
export function sendBlocked(url, body, { env = process.env } = {}) {
  if (env.LOOM_GATE_OFF !== "1") return null;
  const op = /\/v1\/([^/?#]+)(?:[?#]|$)/.exec(String(url))?.[1] ?? "";
  return op && offAllows(op, body) ? null : { status: 0, body: null, error: "off the record", code: "OFF_RECORD" };
}
