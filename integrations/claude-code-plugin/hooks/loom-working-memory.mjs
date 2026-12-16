#!/usr/bin/env node
// Loom working-memory hook — the session's "where was I" note.
//
//   Stop        → write the note after each assistant turn (deduped)
//   PreCompact  → write it right before the context window is dropped
//   SessionEnd  → write it when the session ended inside a turn just now (a
//                 turn limit, a signal, a failed request), which had no
//                 Stop; nothing otherwise
//
// One `working_memory.set` per project (block `session:<project>`, agent
// scope): the goal (first prompt), the working tree (`git status --short
// --branch`), the files edited this session (from the transcript), the last
// check the session ran with its result, and the last assistant text.
// `context.pack` loads working memory FIRST in the
// SessionStart primer, and Claude Code fires SessionStart again after a
// compaction (`source: "compact"`) and on resume, so the note the hook wrote
// a moment before the drop is the first thing the agent reads after it.
//
// Fire-and-forget with the plugin's hard bounds (postFireAndForget +
// scheduleExit): a hung server costs nothing; a missing token does nothing.
// LOOM_WORKING_MEMORY=off disables. Zero LLM tokens on this path.

import crypto from "node:crypto";

import {
  envSwitch,
  git,
  planeEnabled,
  postFireAndForget,
  readStdinJson,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
} from "../lib/loom-client.mjs";
import { lastAssistantText, sessionRunId } from "../lib/run-hook.mjs";
import { lastCheck } from "../lib/session-brief.mjs";
import { noteLineSpans, offView, personTurns, unrecordedLines } from "../lib/session-switches.mjs";
import { readJsonFile, sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { TAIL_BYTES, fileSize, parseLines, readAllLines, readHeadTail, readTail } from "../lib/transcript.mjs";
import { firstUser, lastAssistant, readJournal } from "../lib/turn-journal.mjs";
import {
  buildSessionState,
  editedFiles,
  endedInsideTurn,
  firstUserPrompt,
  parseGitStatus,
  scratchpadAppendBody,
  setBody,
  stateFingerprint,
  turnConclusion,
} from "../lib/working-memory.mjs";

const ENABLED = planeEnabled("memory") && envSwitch("LOOM_WORKING_MEMORY", true);
// Run scratchpad: one working_memory.append per turn with
// the turn's conclusion, at run scope. Off by default — a write per turn.
const SCRATCHPAD = envSwitch("LOOM_PLUGIN_SCRATCHPAD", false);
// The first prompt lives at the top of the transcript, the edits and the last
// turn at the bottom; the middle of a long session is not needed for the note.
const HEAD_BYTES = 256 * 1024;

function gitStatus(cwd) {
  return parseGitStatus(git(["--no-optional-locks", "status", "--short", "--branch"], cwd, { raw: true }));
}

async function main() {
  const event = (process.argv[2] || "").trim() || "Stop";
  if (!ENABLED) {
    scheduleExit(0);
    return;
  }
  const token = resolveToken();
  if (!token) {
    scheduleExit(0);
    return;
  }
  const payload = await readStdinJson();
  const sessionId = String(payload.session_id || "");
  const transcript = String(payload.transcript_path || "");
  const view = offView(payload);
  // The note sums up the session from its first prompt, so one that ever went off the record writes none.
  if (!sessionId || view.everOff) {
    scheduleExit(0);
    return;
  }
  // The transcript's last MiB: it reaches the session's end unbroken.
  const tail = transcript ? parseLines(readTail(transcript)) : [];
  // Asked before the scope and git: a session that did not end inside a turn
  // just now costs that read and nothing else.
  if (event === "SessionEnd" && !endedInsideTurn(tail)) {
    scheduleExit(0);
    return;
  }

  const cwd = String(payload.cwd || process.cwd());
  const scope = resolveScope(cwd);
  // The transcript when the client names one this script can read; the
  // hook payload and the turn journal otherwise.
  const objs = transcript ? parseLines(readHeadTail(transcript, HEAD_BYTES, TAIL_BYTES)) : [];
  const journal = readJournal(sessionId);
  // An `off-record` line no prompt hook recorded becomes a span of the record
  // here too: this hook reads only the transcript's ends and the journal's
  // last rows, so once later turns push the line out of them, only the span
  // still says the session went off. One that cannot be kept writes no note.
  let prompts = personTurns(objs);
  // The ends leave out a long transcript's middle, where an `on-record` may
  // end such a line: its span is read from the whole transcript, up to
  // MAX_WHOLE_BYTES, and stays open past that.
  if (unrecordedLines(prompts, view).length && fileSize(transcript) > HEAD_BYTES + TAIL_BYTES) {
    const whole = readAllLines(transcript);
    if (whole.length) prompts = personTurns(whole);
  }
  let noted = noteLineSpans(sessionId, prompts, view);
  noted = noteLineSpans(sessionId, journal, noted);
  if (noted.everOff || [prompts, journal].some((turns) => unrecordedLines(turns, noted).length)) {
    scheduleExit(0);
    return;
  }
  const lastText =
    lastAssistantText(objs) || String(payload.last_assistant_message || "").trim() || lastAssistant(journal);
  const content = buildSessionState({
    goal: firstUserPrompt(objs) || firstUser(journal),
    files: editedFiles(objs),
    git: gitStatus(cwd),
    // From the tail alone: a run in the head of a long transcript has the
    // unread middle after it.
    check: lastCheck(tail),
    lastText,
    cwd,
    reason: event,
  });

  // Stop fires after every turn; only write when the note changed.
  const fp = crypto.createHash("sha1").update(stateFingerprint(content)).digest("hex");
  const sp = sessionStatePath("wm", sessionId);
  const state = readJsonFile(sp);
  const prev = state.fp || "";
  const post = { token, serverUrl: resolveServerUrl(), timeoutMs: 1500 };

  // Run scratchpad: the turn's conclusion, once per distinct last text.
  let lastFp = state.lastFp || "";
  if (SCRATCHPAD && event === "Stop") {
    const line = turnConclusion(lastText);
    const lfp = line ? crypto.createHash("sha1").update(line).digest("hex") : "";
    if (line && lfp !== lastFp) {
      postFireAndForget("working_memory.append", scratchpadAppendBody(scope, sessionRunId(sessionId), line), post);
      lastFp = lfp;
    }
  }

  if (prev === fp && event !== "PreCompact") {
    if (lastFp !== (state.lastFp || "")) writeJsonFile(sp, { ...state, lastFp });
    scheduleExit(0);
    return;
  }

  postFireAndForget("working_memory.set", setBody(scope, scope.project, content), post);
  writeJsonFile(sp, { fp, lastFp, at: Date.now() });
  scheduleExit(0);
}

if (process.env.LOOM_HOOK_NO_MAIN !== "1") runHookMain(main);
