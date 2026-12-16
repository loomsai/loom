#!/usr/bin/env node
// Loom session memory — hands the session's real turns to
// memory.set_from_messages(defer=true) in windows, each the turns after this
// session's cursor:
//
//   PreCompact  → the turns the compaction is about to fold away
//   Stop        → the turns since the last window, once there are enough of
//                 them or the last window is old enough (`stopHandsOff`)
//   SessionEnd  → the rest
//
// The server extracts the facts, writes the session summary, judges the
// outcome, distils reflections and keeps the turns as the facts' source
// evidence; the hook itself runs no model (see lib/session-memory.mjs). A
// session that is never ended, or whose host is killed, has had its turns
// extracted up to its last window.
//
// The hand-off itself is lib/session-handoff.mjs. The cursor moves before the
// post goes to the detached flusher. A hand-off holds the session's cursor
// lease (lib/cursor-lease.mjs) from before it reads the cursor until its
// flusher knows the post's outcome, so one window is in flight at a time: a
// Stop or compaction that fires meanwhile sends nothing, and its turns join
// the next window. The flusher puts the cursor back when the server refused
// the post or was never reached; a post with no answer in time may have been
// kept, so its window is not sent again. SessionEnd sends the rest without
// the lease.
//
// The hand-off at SessionEnd also says what the session changed in its
// checkout, which is not known before it ends, and carries what the session's
// test runs cost, whether or not its turns are sent: one memory.set of the
// repository's test cost row, where the session's runs of a test file say
// something the row its prompts read last does not, in that row's checkout
// (lib/test-cost.mjs; LOOM_TEST_REPORT=off stops it).
// The session's cost state is removed there, whatever is handed off. So it is
// with the repository's command conventions row: one memory.set of the counts
// of the flags the session added to commands it had already run
// (lib/command-flags.mjs), and with its command cost row: one memory.set of
// what the session's slow shell calls took (lib/command-cost.mjs), both
// under the same switches.
//
// A window keeps only what may leave (lib/session-switches.mjs): no turn of
// an off-the-record span and no switch line. A session that is off hands
// nothing off, and one that ever went off sends no repository rows and no
// change record, which read the whole session.
//
// Each window handed off before the session ends is recorded in the session's
// notices file (lib/save-report.mjs), which SessionEnd removes.
//
// With capture review on (lib/capture-review.mjs) a window carries `proposed`,
// so in a namespace that is the token's own its memories wait for the
// developer's OK, and `expire_offered_before` once some were offered to them.
// The switch and the cached ownership are read at each window, so turning
// review on, or a token that acts as the developer, holds the next window.
//
// Off-switch: LOOM_SESSION_MEMORY=off. LOOM_SESSION_MEMORY_EVERY_TURNS (40)
// and LOOM_SESSION_MEMORY_IDLE_MINUTES (30) set when a Stop hands off; 0 turns
// that rule off. Needs a writer token; fire-and-forget through the detached
// flusher so the agent never waits on the request.

import {
  envSwitch,
  planeEnabled,
  readStdinJson,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { commandsPost, endCommands } from "../lib/command-cost.mjs";
import { endFlags, flagsPost } from "../lib/command-flags.mjs";
import { recalledStashPath } from "../lib/run-hook.mjs";
import { noticesPath } from "../lib/save-report.mjs";
import { memoryCursorPath, memoryHandOff } from "../lib/session-handoff.mjs";
import { offView } from "../lib/session-switches.mjs";
import { costPost, endCost } from "../lib/test-cost.mjs";
import { testReportOn } from "../lib/test-report.mjs";
import { removeFile } from "../lib/tmp-state.mjs";

const EVENTS = ["PreCompact", "Stop", "SessionEnd"];

async function main() {
  const event = process.argv[2] || "";
  if (!EVENTS.includes(event)) return scheduleExit(0);
  const payload = await readStdinJson();
  const sid = payload.session_id || "";
  const ends = event === "SessionEnd";
  const view = offView(payload);
  const stores = !view.off && planeEnabled("memory") && envSwitch("LOOM_SESSION_MEMORY", true) && resolveToken();
  // Read for a session that stores, and removed for every session.
  const repoRows = ends && stores && testReportOn() && !view.everOff;
  const extraPosts = repoRows ? [costPost(sid, payload.cwd), flagsPost(sid), commandsPost(sid)].filter(Boolean) : [];
  if (ends) {
    endCost(sid);
    endFlags(sid);
    endCommands(sid);
  }
  if (stores) await memoryHandOff(event, payload, { view, extraPosts });
  else if (ends) removeFile(memoryCursorPath(sid));
  // The capture hook's recalled stash goes once the last window read the keys
  // the session was served, and the notices file with the session. The turn
  // journal stays: the other SessionEnd hooks run alongside this one and read
  // it too; SessionStart sweeps stale journals.
  if (ends) {
    removeFile(recalledStashPath(sid));
    removeFile(noticesPath(sid));
  }
  scheduleExit(0);
}

runHookMain(main);
