#!/usr/bin/env node
// Loom session brief hook — the session's resumable state.
//
//   PreCompact  → save the window the compaction is about to drop
//   SessionEnd  → save whatever the session did since the last save
//
// Reads the transcript from this session's cursor on, turns it into typed
// events (lib/session-brief.mjs — zero model tokens), and posts them to
// `session.brief_save`, which revises the brief server-side and adds what the
// save added to it (done items, dead ends) to the change summary of the
// session's run (`run_id`). The brief is LOOM_SESSION_BRIEF_KEY's, else the
// session's workstream `work/<name>`, else `auto/<project>/<branch>`
// (`resolveBriefKey`). The next session on the branch sees a one-line pointer
// in its SessionStart primer and loads the brief on request (the loom-session
// skill).
//
// The hand-off itself is lib/session-handoff.mjs. The post goes through the
// detached flusher: a revision is one model call per window (seconds), longer
// than any hook may block. The cursor moves before the post, under the
// session's brief cursor lease (lib/cursor-lease.mjs), held until the flusher
// knows the outcome: a PreCompact that fires while an earlier save is in
// flight sends nothing, and a SessionEnd sends only the newer events. The
// flusher puts the cursor back when the server refused the save or was never
// reached, so the next save retries them; a save with no answer in time may
// have been kept, so its window is not sent again.
//
// A window that reaches into an off-the-record span is passed over, and no
// switch line is sent (lib/session-switches.mjs); a session that is off saves
// nothing.
//
// LOOM_SESSION_BRIEF=off disables.

import { planeEnabled, readStdinJson, resolveToken, runHookMain, scheduleExit } from "../lib/loom-client.mjs";
import { briefEnabled } from "../lib/session-brief.mjs";
import { briefHandOff } from "../lib/session-handoff.mjs";
import { offView } from "../lib/session-switches.mjs";

async function main() {
  const event = (process.argv[2] || "").trim() || "SessionEnd";
  if (!planeEnabled("memory") || !briefEnabled()) return scheduleExit(0);
  if (!resolveToken()) return scheduleExit(0);
  const payload = await readStdinJson();
  await briefHandOff(event, payload, { view: offView(payload) });
  scheduleExit(0);
}

runHookMain(main);
