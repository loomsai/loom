#!/usr/bin/env node
// Conversation capture: the ONE path that records a session's turns.
//
// On Stop (and SessionEnd as a backstop) it reads the transcript from this
// session's byte cursor, turns user prompts and assistant text into
// conversation.append bodies (msg_id = the transcript uuid, so a resend is
// idempotent server-side) and hands them to the detached flusher, which
// moves the cursor once every turn landed. A client without a parseable
// transcript is served from the turn journal instead. The model never logs
// turns itself: the primer tells it not to.
//
// Every send keeps only what may leave (lib/session-switches.mjs `keptTurns`):
// no turn of an off-the-record span, no switch line; a session that is off
// sends nothing. The cursor moves over the turns it drops.
//
// Off-switch: LOOM_CAPTURE_CONVERSATIONS=false.

import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  contentText,
  envNumber,
  envSwitch,
  planeEnabled,
  postBounded,
  readStdinJson,
  redactHead,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
  toolImageTurn,
  truncate,
  userRowText,
} from "../lib/loom-client.mjs";
import { appendInOrder, dispatchFlush } from "../lib/flush-job.mjs";
import { readRecording } from "../lib/recording.mjs";
import {
  isSwitchRow,
  keptTurns,
  noteLineSpans,
  offView,
  parseSwitch,
  personRow,
  promptText,
} from "../lib/session-switches.mjs";
import { readCursor, writeCursor } from "../lib/tmp-state.mjs";
import { fileSize, readLinesFrom } from "../lib/transcript.mjs";
import { appendTurn, journalCursorPath, readJournal, readJournalCursor, rowsSince } from "../lib/turn-journal.mjs";

const MAX_CONTENT = 8000; // per-message cap — bounded payloads
const MAX_TURNS_PER_RUN = 50; // safety cap per Stop
const WINDOW_BYTES = 8 * 1024 * 1024; // transcript bytes read per Stop
// Stop fires the instant the agent finishes; the final assistant message can
// still be flushing to the transcript. A short settle lets it land so we
// capture the reply at its own Stop, not one event later. SessionEnd re-reads
// from the cursor as a backstop either way. Tunable / disable with 0.
const SETTLE_MS = envNumber("LOOM_CONV_SETTLE_MS", 350, { min: 0, max: 5000 });

// The cursor is a byte offset into the transcript: how far this session's
// turns have been confirmed by the server.
function cursorPath(sessionId) {
  const safe = sessionId.replace(/[^a-zA-Z0-9_-]/g, "_");
  return join(tmpdir(), `loom-conv-${safe}.offset`);
}

/** Extract a loggable {role, content} from one transcript entry, or null.
 *  Real user prompts have a STRING content, or an array when the user pasted
 *  an image beside the text (the image becomes a "[image: …]" placeholder).
 *  A prompt is read without the client blocks that open it, such as an IDE's
 *  open-file block (`userRowText`).
 *  tool_result user turns are skipped unless a tool returned an image, which
 *  leaves one `tool` placeholder turn. Assistant text is the joined `text`
 *  blocks (tool_use/thinking blocks are skipped — we log what was said, not
 *  the scaffolding). */
function turnFrom(obj) {
  const msg = obj && obj.message;
  if (!msg) return null;
  const at = { timestamp: obj.timestamp, compact: obj.isCompactSummary === true };
  if (obj.type === "user") {
    if (Array.isArray(msg.content) && msg.content.some((b) => b && b.type === "tool_result")) {
      const image = toolImageTurn(msg.content);
      return image && { ...image, ...at };
    }
    // A switch row keeps its text blocks without the client blocks that open
    // them (`promptText`), as `keptObjs` reads it: the text after the switch
    // stays as typed, so it matches the key the prompt hook stored.
    const typed = promptText(msg.content);
    if (parseSwitch(typed).kind) return { role: "user", content: typed, ...at };
    const content = userRowText(obj);
    // Skip empties and rows that still open with a tag: a command's echo, a
    // client row (<command…>, <local-command-caveat>).
    if (!content || content.startsWith("<")) return null;
    return { role: "user", content, ...at };
  }
  if (obj.type === "assistant" && Array.isArray(msg.content)) {
    const text = contentText(msg.content).trim();
    if (!text) return null; // tool-only assistant step → nothing said
    return { role: "assistant", content: text, ...at };
  }
  return null;
}

/** The fields every append of this session carries: its identity and, in a
 *  checkout with a remote, the repository it works in (`metadata.repo`, the id
 *  its `repo:<id>` tag carries), so a session search can keep one repository's
 *  turns. */
function sessionFields(scope, sessionId) {
  const fields = { org: scope.org, namespace: scope.namespace, agent: scope.agent, thread_id: sessionId };
  if (scope.repo?.id) fields.metadata = { repo: scope.repo.id };
  return fields;
}

/** A user row `turnFrom` skips that is the loom-switch skill's command echo:
 *  a turn `keptTurns` drops, which ends a closing row's search (lib/session-switches.mjs). */
function switchEcho(obj) {
  const content = obj?.type === "user" && obj.message ? contentText(obj.message.content).trim() : "";
  return content && isSwitchRow(content) ? { role: "user", content, timestamp: obj.timestamp, compact: false } : null;
}

/** Hand appends to the DETACHED flusher (see the transcript path below for
 *  why): it outlives this hook, sends the turns one at a time in transcript
 *  order, and advances the cursor only when all land. Falls back to sending
 *  them from this process, in the same order, without advancing the cursor:
 *  only what fits in this hook's exit grace is sent, and the next Stop
 *  re-sends the rest from the same cursor. */
function dispatch(appends, cursorFile, advanceTo) {
  // The owner switched recording off for this namespace (the
  // server said so on a recent append): nothing would be kept, so send
  // nothing and move the cursor past these turns. Re-asked after the cache's
  // TTL, so switching it back on is picked up.
  const first = appends[0] || {};
  if (readRecording(resolveServerUrl(), first.org, first.namespace) === false) {
    writeCursor(cursorFile, advanceTo);
    return;
  }
  if (!dispatchFlush({ appends, cursorPath: cursorFile, advanceTo })) {
    void appendInOrder(appends, postBounded);
  }
}

/** The event-fed path: a client that hands the hook no
 *  parseable transcript still says, on Stop, what the assistant just
 *  answered (`last_assistant_message`); the prompts were journaled by
 *  loom-run at UserPromptSubmit. Both are posted from the journal's cursor
 *  on, so a Stop carries the prompt(s) since the last Stop plus the reply.
 *  Returns true when it handled the event. */
function fromEvents(payload, sessionId, scope, view) {
  const reply = typeof payload.last_assistant_message === "string" ? payload.last_assistant_message.trim() : "";
  if (!reply) return false;
  appendTurn(sessionId, "assistant", reply);
  const rows = readJournal(sessionId);
  const cursorFile = journalCursorPath(sessionId);
  const window = rowsSince(rows, readJournalCursor(sessionId));
  if (!window.length) return true;
  const kept = keptTurns(window, view);
  noteLineSpans(sessionId, window, view);
  if (!kept.length) {
    writeCursor(cursorFile, window.at(-1).i + 1);
    return true;
  }
  const fresh = kept.slice(0, MAX_TURNS_PER_RUN);
  const advanceTo = kept.length > MAX_TURNS_PER_RUN ? kept[MAX_TURNS_PER_RUN].i : window.at(-1).i + 1;
  const token = resolveToken();
  const fields = sessionFields(scope, sessionId);
  const appends = fresh.map((r) => ({
    ...fields,
    msg_id: `${sessionId}-j${r.i}`,
    role: r.role,
    // Redact before the cut, so a clipped secret cannot slip past its pattern.
    content: truncate(redactHead(r.content, MAX_CONTENT, token), MAX_CONTENT),
  }));
  dispatch(appends, cursorFile, advanceTo);
  return true;
}

async function main() {
  if (!planeEnabled("memory") || !envSwitch("LOOM_CAPTURE_CONVERSATIONS", true)) {
    return scheduleExit(0);
  }
  const payload = await readStdinJson();
  const sessionId = String(payload.session_id || "");
  const transcript = String(payload.transcript_path || "");
  if (!sessionId) return scheduleExit(0);
  const view = offView(payload);
  if (view.off) return scheduleExit(0);
  const scope = resolveScope(payload.cwd);
  if (!transcript) {
    fromEvents(payload, sessionId, scope, view);
    return scheduleExit(0);
  }

  // Let a just-finished assistant message flush before we read (see SETTLE_MS).
  if (SETTLE_MS > 0) await new Promise((r) => setTimeout(r, SETTLE_MS));

  if (!fileSize(transcript)) {
    fromEvents(payload, sessionId, scope, view); // transcript named but unreadable
    return scheduleExit(0);
  }

  const cp = cursorPath(sessionId);
  const { lines, next } = readLinesFrom(transcript, readCursor(cp), WINDOW_BYTES);

  // Every turn of the window, its line's start kept: the cursor moves past
  // the last line this Stop consumed, and a window with more kept turns than
  // MAX_TURNS_PER_RUN leaves the rest for the next Stop.
  const turns = [];
  for (const line of lines) {
    let obj;
    try {
      obj = JSON.parse(line.text);
    } catch {
      continue;
    }
    const turn = turnFrom(obj) || switchEcho(obj);
    if (!turn) continue;
    // A row the person did not type (a subagent's prompt, text the client
    // injected) never sets a switch: one that reads as a switch is dropped.
    if (!personRow(obj) && turn.role === "user" && isSwitchRow(turn.content)) continue;
    turns.push({ ...turn, msg_id: obj.uuid || `${sessionId}-o${line.start}`, start: line.start });
  }

  if (turns.length === 0) {
    // Nothing new — advance past scanned lines and exit. A transcript in a
    // shape this script does not parse yields nothing every time; the
    // event-fed path then carries the turns (a Claude Code payload has no
    // last_assistant_message, so it is a no-op there).
    writeCursor(cp, next);
    fromEvents(payload, sessionId, scope, view);
    return scheduleExit(0);
  }
  const kept = keptTurns(turns, view);
  noteLineSpans(sessionId, turns, view);
  if (kept.length === 0) {
    writeCursor(cp, next);
    return scheduleExit(0);
  }
  const advanceTo = kept.length > MAX_TURNS_PER_RUN ? kept[MAX_TURNS_PER_RUN].start : next;
  const token = resolveToken();
  const fields = sessionFields(scope, sessionId);
  const appends = kept.slice(0, MAX_TURNS_PER_RUN).map((turn) => ({
    ...fields,
    msg_id: turn.msg_id,
    role: turn.role,
    content: truncate(redactHead(turn.content, MAX_CONTENT, token), MAX_CONTENT),
  }));

  // A conversation.append embeds server-side and can take seconds, so the
  // detached flusher awaits the appends and owns the cursor: it advances only
  // when every turn landed, and the next Stop retries otherwise.
  dispatch(appends, cp, advanceTo);
  scheduleExit(0);
}

runHookMain(main);
