// Builds the memory.set_from_messages body of each fixture session with the Claude Code
// plugin's own functions, so the capture-precision bench (bench/capture_precision.py)
// posts what the plugin's SessionEnd hook would post.
//
// stdin:  {"captures": [{"scope": {...}, "session_id": "...", "client": "claude-code" | "codex",
//                        "turns": [{"role", "content", "timestamp"?}], "before": [...], "ended_at"?,
//                        "line"?: {"repo": "repo:<10 hex>", "branch": "..."}}]}
// stdout: {"bodies": [...]}, one per capture in order; null for a capture the plugin skips.
//
// One Node process builds every body of a run.

import { readFileSync } from "node:fs";

import { sessionMemoryBody, transcriptTurns } from "../integrations/claude-code-plugin/lib/session-memory.mjs";

/** A fixture turn as the Claude Code transcript row `transcriptTurns` reads, under `uuid`. */
function transcriptRow(turn, uuid) {
  const timestamp = turn.timestamp || "";
  if (turn.role === "user") {
    return { type: "user", uuid, message: { role: "user", content: turn.content }, timestamp };
  }
  return {
    type: "assistant",
    uuid,
    message: { role: "assistant", content: [{ type: "text", text: turn.content }] },
    timestamp,
  };
}

/** The turns of a fixture list, each row's uuid `<prefix><index>`: a window turn and a
 *  context turn never share one. */
function turnsOf(fixtureTurns, prefix) {
  return transcriptTurns((fixtureTurns || []).map((t, i) => transcriptRow(t, `${prefix}${i}`)));
}

// The windows built so far per session id: the windows of one session never share a turn uuid.
const windows = new Map();

function bodyFor(capture) {
  // The plugin names its client from LOOM_CLIENT (`hookClient`): the `source:` tag and
  // the run id's prefix.
  process.env.LOOM_CLIENT = capture.client || "claude-code";
  const payload = { session_id: capture.session_id, ended_at: capture.ended_at };
  const sid = capture.session_id;
  const n = windows.get(sid) ?? 0;
  windows.set(sid, n + 1);
  const prefix = n ? `${sid}-w${n}` : sid;
  return sessionMemoryBody(capture.scope, payload, turnsOf(capture.turns, `${prefix}-t`), {
    before: turnsOf(capture.before, `${prefix}-b`),
    // A case without a line names none: the bench's own checkout is not the session's.
    line: capture.line || {},
  });
}

const input = JSON.parse(readFileSync(0, "utf8"));
const bodies = (input.captures || []).map(bodyFor);
process.stdout.write(JSON.stringify({ bodies }));
