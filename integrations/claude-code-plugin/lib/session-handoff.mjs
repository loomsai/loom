// The session hand-off: the one path that hands a session's turns to
// memory.set_from_messages (`memoryHandOff`) and its typed events to
// session.brief_save (`briefHandOff`), for Stop, PreCompact and SessionEnd.
// Each reads the window after this session's cursor (a byte offset into the
// transcript, or a row of the turn journal), moves the cursor past it and
// hands the post to the detached flusher (lib/flush-job.mjs). A session bound
// to a workstream tags its memory windows `work:<name>` and saves its brief
// to `work/<name>`, unless LOOM_SESSION_BRIEF_KEY names another
// (`resolveBriefKey`).
//
// One window per cursor is in flight at a time: a hand-off takes the cursor's
// lease (lib/cursor-lease.mjs) before it reads the cursor, and its flusher
// releases it once the post's outcome is known. A hand-off that finds the
// lease held answers `busy` and sends nothing; its turns stay after the cursor
// for the next one. SessionEnd sends the rest without it. From the take to the
// spawn or the release a hand-off yields to no timer or I/O (memoryBody awaits
// git only for SessionEnd, which takes no lease), so a caller that stops
// waiting for it (a save at its deadline) never leaves the lease held.
//
// The flusher puts the cursor back when the server refused the post or was
// never reached, so those turns join the next window, except for a work
// switch leaving its brief (`briefHandOff`'s `rollback`). A post whose outcome is
// unknown (a timeout, a reset, a 5xx that may have kept it) keeps the moved
// cursor and is not resent: resending could extract the window twice.
//
// Every memory window dispatched before the session ends is recorded in the
// session's notices file (lib/save-report.mjs), where its flusher adds the
// queue id of a deferred reply and, for a save, what the save kept.

import crypto from "node:crypto";
import fs from "node:fs";

import { envNumber, git, planeEnabled, resolveScope, resolveServerUrl, resolveToken, tokenId } from "./loom-client.mjs";
import { captureFields, entryKey, readEntry } from "./capture-review.mjs";
import { LEASE_SLACK_MS, releaseLease, waitLease } from "./cursor-lease.mjs";
import { dispatchFlush, reportFor } from "./flush-job.mjs";
import { readRecording } from "./recording.mjs";
import { readRecalledStash, runLedgerEnabled, sessionRunId } from "./run-hook.mjs";
import { REPORT_REQUEST_MS, appendNotice, noticesPath, reportExitMs } from "./save-report.mjs";
import {
  briefBody,
  briefBranch,
  briefCheckout,
  journalEvents,
  resolveBriefKey,
  transcriptEvents,
  worthSaving,
} from "./session-brief.mjs";
import { boundWorkName } from "./session-lineage.mjs";
import {
  changeCommit,
  changedFiles,
  readsAsTranscript,
  sessionMemoryBody,
  sessionToolEchoes,
  stopHandsOff,
  transcriptTurns,
} from "./session-memory.mjs";
import {
  isSwitchRow,
  keptObjs,
  keptTurns,
  noteLineSpans,
  offAt,
  personTurns,
  turnMs,
  unrecordedLines,
} from "./session-switches.mjs";
import { sessionStart } from "./test-gate.mjs";
import { completeLines, fileSize, parseLines, readLinesFrom, readRange, readTail } from "./transcript.mjs";
import { readCursor, readJsonFile, removeFile, sessionStatePath, writeCursor } from "./tmp-state.mjs";
import { journalTurns, readJournal, rowsSince } from "./turn-journal.mjs";
import { captureDeclaration } from "./user-corrections.mjs";
import { editedFiles } from "./working-memory.mjs";

const MAX_TRANSCRIPT_BYTES = 8 * 1024 * 1024; // a memory window reads the tail of a huge transcript only
const EVERY_TURNS = envNumber("LOOM_SESSION_MEMORY_EVERY_TURNS", 40, { min: 0 });
const IDLE_MINUTES = envNumber("LOOM_SESSION_MEMORY_IDLE_MINUTES", 30, { min: 0 });
// Transcript bytes one brief save reads at most: the start of its window and the end.
const WINDOW_HEAD = 2 * 1024 * 1024;
const WINDOW_TAIL = 6 * 1024 * 1024;
const MEMORY_TIMEOUT_MS = 15_000;
// A revision is up to four model calls server-side; the flusher waits for it.
const BRIEF_TIMEOUT_MS = envNumber("LOOM_SESSION_BRIEF_TIMEOUT_MS", 90000, { min: 1000 });
// A save asked for now revises the brief as a Stop does.
const BRIEF_TRIGGERS = { PreCompact: "precompact", SessionEnd: "session_end", Stop: "stop", save: "stop" };

/** @typedef {"Stop"|"PreCompact"|"SessionEnd"|"save"} HandOffTrigger
 *  @typedef {{status: "sent"|"nothing"|"busy"|"failed", turns: number, offLeftOut: boolean,
 *             lastAt: number|null, busySince: number|null, id: string}} HandOffResult
 *  `turns` counts the memory window's messages and `id` names the memory window sent (a
 *  brief hand-off answers 0 and ""); `lastAt` is the cursor's last write before this
 *  hand-off; `busySince` the holding hand-off's start. */

/** This session's memory cursor file. */
export function memoryCursorPath(sid, { tmp } = {}) {
  return sessionStatePath("memory", sid, { ext: ".offset", tmp });
}

/** This session's brief cursor file. */
export function briefCursorPath(sid, { tmp } = {}) {
  return sessionStatePath("brief", sid, { ext: ".offset", tmp });
}

/** When `file` was last written (epoch ms); null when there is none. */
function writtenAt(file) {
  try {
    return fs.statSync(file).mtimeMs;
  } catch {
    return null;
  }
}

/** When this session's memory cursor was last written (epoch ms), or null:
 *  the session's last hand-off. */
export function handedOffAt(sid, { tmp } = {}) {
  return writtenAt(memoryCursorPath(sid, { tmp }));
}

/** Whether a person or assistant turn of `turns` falls in an off span of
 *  `view`; a switch row does not count. Only a span counts: a turn with no
 *  time is left out because its time is unknown, and one copied from the
 *  session this one forked from because that session holds it. */
function anyOff(turns, view) {
  return turns.some((t) => {
    const ms = turnMs(t);
    return (
      Number.isFinite(ms) &&
      ms >= view.inheritedBeforeMs &&
      offAt(view, ms) &&
      !(t.role === "user" && isSwitchRow(t.content))
    );
  });
}

/** The session after the cursor `from`: `turns`, the real turns that follow
 *  it; `next`, where the cursor goes once they are sent; and, read only for a
 *  window that is sent, `offLeftOut(view)`, whether an off-the-record turn was
 *  left out of them, and `session()`: `before`, the turns ahead of the cursor,
 *  and `objs`, the transcript rows the session's tool calls and edits are read
 *  from. A transcript's cursor is a byte offset, and only the last
 *  MAX_TRANSCRIPT_BYTES of the file are read. A client whose transcript holds
 *  no row this script reads (it names none, or one in a shape of its own) is
 *  read from the turn journal, whose cursor is a row index. */
function memoryWindowSince(transcript, sid, from, view) {
  const size = transcript ? fileSize(transcript) : 0;
  const floor = Math.max(0, size - MAX_TRANSCRIPT_BYTES);
  const start = from <= size ? from : 0;
  // A read from the floor begins inside a line; one from the cursor does not.
  const rows = (lo, hi, partialHead) => completeLines(readRange(transcript, lo, hi - lo), lo, { partialHead });
  const parsed = (lines) => parseLines(lines.map((l) => l.text).join("\n"));
  const fresh = size ? rows(Math.max(start, floor), size, floor > start) : [];
  const objs = parsed(fresh);
  if (readsAsTranscript(objs)) {
    return {
      turns: transcriptTurns(keptObjs(objs, view)),
      // The person's prompts a switch line is looked for in, read as `keptObjs` reads them.
      all: personTurns(objs),
      next: fresh[fresh.length - 1].end,
      offLeftOut: (noted) => anyOff(transcriptTurns(objs), noted),
      session: () => {
        const prior = start > floor ? keptObjs(parsed(rows(floor, start, floor > 0)), view) : [];
        return { before: transcriptTurns(prior), objs: [...prior, ...keptObjs(objs, view)] };
      },
    };
  }
  const journal = readJournal(sid);
  const after = journalTurns(rowsSince(journal, from), sid);
  return {
    turns: keptTurns(after, view),
    all: after,
    next: after.length ? journal.at(-1).i + 1 : from,
    offLeftOut: (noted) => anyOff(after, noted),
    session: () => ({
      before: keptTurns(
        journalTurns(
          journal.filter((r) => r.i < from),
          sid,
        ),
        view,
      ),
      objs: size ? keptObjs(parseLines(readTail(transcript, MAX_TRANSCRIPT_BYTES)), view) : [],
    }),
  };
}

/** The rows since the brief cursor: transcript rows (`objs`) when there is a
 *  transcript this script can read, else turn journal rows (`rows`).
 *  {objs | rows, next}. A transcript cursor is a byte offset; a window larger
 *  than WINDOW_HEAD + WINDOW_TAIL keeps its head and its tail. */
function briefWindowSince(transcript, sid, from) {
  const size = transcript ? fileSize(transcript) : 0;
  if (size) {
    const start = from <= size ? from : 0;
    if (size - start <= WINDOW_HEAD + WINDOW_TAIL) {
      const { lines, next } = readLinesFrom(transcript, start, size - start);
      return { objs: parseLines(lines.map((l) => l.text).join("\n")), next };
    }
    const head = readLinesFrom(transcript, start, WINDOW_HEAD).lines;
    const tail = completeLines(readRange(transcript, size - WINDOW_TAIL, WINDOW_TAIL), size - WINDOW_TAIL, {
      partialHead: true,
    });
    const objs = parseLines([...head, ...tail].map((l) => l.text).join("\n"));
    return { objs, next: tail.length ? tail[tail.length - 1].end : start };
  }
  const rows = readJournal(sid);
  return { rows: rows.slice(from), next: rows.length };
}

/** Whether a window's rows reach into an off span or copied history of
 *  `view`; a window with no time does in a session that ever went off. */
function touchesOff(rows, view) {
  const times = rows.map(turnMs).filter(Number.isFinite);
  if (!times.length) return view.everOff || view.inheritedBeforeMs > 0;
  const start = Math.min(...times);
  const end = Math.max(...times);
  return start < view.inheritedBeforeMs || view.spans.some(([s, e]) => s <= end && (e ?? Infinity) > start);
}

/** Capture review's fields for this window: the switch, and this token's
 *  cached ownership of the namespace, read now; the session's start from the
 *  state its SessionStart wrote (0 without one). */
function reviewFields(scope, sid) {
  const startedAt = Number(readJsonFile(sessionStatePath("capreview", sid)).started_at) || 0;
  const entry = readEntry(entryKey(resolveServerUrl(), scope.org, scope.namespace));
  return captureFields(entry, { sessionId: sid, startedAt, digest: tokenId(resolveToken()) });
}

/** What the session changed in its checkout, for its fix record: asked of git
 *  only for a session that is sent, and left out when it is not known. A
 *  transcript read from its tail shows neither when the session began nor
 *  every edit-tool call, so its session's change is not known. */
async function addChange(body, payload, transcript, objs) {
  const whole = fileSize(transcript) <= MAX_TRANSCRIPT_BYTES;
  const began = sessionStart(objs);
  const edited = editedFiles(objs);
  const changed = whole ? changedFiles(payload.cwd || process.cwd(), began, edited) : null;
  if (changed) body.changed_files = changed;
  // The commit that holds those changes, when HEAD's history has one of the
  // session's own that touches every file its edit tool wrote.
  const commit = changed && changed.length ? await changeCommit(payload.cwd || process.cwd(), began, edited) : "";
  if (commit) body.extra_tags.push(`change:${commit}`);
}

/** Take this session's `kind` lease for a hand-off bounded by `timeoutMs`:
 *  `{ok: true, held}`, where `held` ({path, id}) is null for SessionEnd, which
 *  sends without it, or `{ok: false, busySince}` when another hand-off holds it. */
async function handOffLease(kind, sid, trigger, opts, timeoutMs) {
  if (trigger === "SessionEnd") return { ok: true, held: null };
  const got = await waitLease(kind, sid, {
    trigger,
    waitMs: opts.leaseWaitMs ?? 0,
    holdMs: timeoutMs + LEASE_SLACK_MS,
  });
  return got.ok
    ? { ok: true, held: { path: got.path, id: got.lease.id } }
    : { ok: false, busySince: got.held?.at ?? null };
}

/** Move the cursor past the window and hand `post` to the flusher, which
 *  settles the cursor by the post's outcome and then releases `held`; `extra`
 *  adds fields to the job. When no flusher starts, the cursor goes back before
 *  the caller releases the lease. With `rollback` false the cursor stays past
 *  the window whatever happens to the post. True when a flusher started. */
function dispatchWindow(post, { cursorFile, from, next, held, dispatch, timeoutMs, extra, rollback = true }) {
  writeCursor(cursorFile, next);
  const job = {
    posts: [post],
    cursorPath: cursorFile,
    advanceTo: next,
    ...(rollback && { rollbackTo: from }),
    ...(held && { lease: held }),
    ...extra,
  };
  if (dispatch(job, { timeoutMs })) return true;
  if (rollback) writeCursor(cursorFile, from);
  return false;
}

/** A new memory window's id: a save's `save:<id>` tag and its notices' key. */
export const newWindowId = () => crypto.randomBytes(6).toString("hex");

/** A HandOffResult of `status`: no turns, holder or id unless `extra` names them. */
const handOffResult = (status, lastAt, extra) => ({
  status,
  turns: 0,
  offLeftOut: false,
  lastAt,
  busySince: null,
  id: "",
  ...extra,
});

/** The tag a memory hand-off carries for the session's workstream:
 *  `["work:<name>"]` when it is bound in `scope`'s org and namespace, else []. */
export function workTags(view, scope) {
  const name = boundWorkName(view, scope);
  return name ? [`work:${name}`] : [];
}

/** The memory.set_from_messages body for `window`, or null, so the cursor
 *  stays and the turns join the next window: no turn follows the cursor, a
 *  Stop's window is not due, or the window has too little to extract. */
async function memoryBody(trigger, payload, window, lastAt, view) {
  if (!window.turns.length) return null;
  if (trigger === "Stop") {
    // The last hand-off is the cursor's last write, or the session's first
    // turn for a session that has no cursor yet.
    const since = lastAt ?? Date.parse(window.turns[0].timestamp);
    if (!stopHandsOff(window.turns, { everyTurns: EVERY_TURNS, idleMinutes: IDLE_MINUTES, since })) return null;
  }
  const { before, objs } = window.session();
  const scope = resolveScope(payload.cwd);
  const body = sessionMemoryBody(scope, payload, window.turns, {
    echoes: sessionToolEchoes(objs),
    before,
    review: reviewFields(scope, payload.session_id),
    // Whether the server counts the user's corrections in this window, and the
    // keys the session was served, which those corrections may name.
    declaration: captureDeclaration({ scopeKey: `${resolveServerUrl()}|${scope.org}|${scope.namespace}` }),
    servedKeys: readRecalledStash(payload.session_id),
  });
  if (!body) return null;
  body.extra_tags.push(...workTags(view, scope));
  // What the session changed is known only once it ends, and read from the whole session.
  // Only SessionEnd, which holds no lease, may await here: a held lease must
  // reach the spawn without yielding (see the header).
  if (trigger === "SessionEnd" && !view.everOff) await addChange(body, payload, payload.transcript_path || "", objs);
  return body;
}

/**
 * Hand the turns after the memory cursor to memory.set_from_messages through
 * the flusher. SessionEnd removes the cursor and sends `extraPosts` with the
 * window, or alone when no window goes. Any other window, once dispatched, is
 * a `sent` event of the notices file; a save's flusher also reports there what
 * the save kept.
 * @param {HandOffTrigger} trigger
 * @param {object} payload  the hook payload (session_id, transcript_path, cwd)
 * @param {{view: object, extraTags?: string[], defer?: boolean, timeoutMs?: number,
 *          headers?: Record<string, string>, id?: string, extraPosts?: object[],
 *          leaseWaitMs?: number, dispatch?: typeof dispatchFlush}} opts
 * @returns {Promise<HandOffResult>}
 */
export async function memoryHandOff(trigger, payload, opts) {
  const sid = String(payload.session_id || "");
  const ends = trigger === "SessionEnd";
  const save = trigger === "save";
  const timeoutMs = opts.timeoutMs ?? MEMORY_TIMEOUT_MS;
  const dispatch = opts.dispatch ?? dispatchFlush;
  // With both rules off no Stop hands off: the transcript is not read for it.
  if (trigger === "Stop" && !EVERY_TURNS && !IDLE_MINUTES) return handOffResult("nothing", null);
  // A save's flusher may ask the queue's status before its post (runFlushJob).
  const lease = await handOffLease("memory", sid, trigger, opts, timeoutMs + (save ? REPORT_REQUEST_MS : 0));
  if (!lease.ok) return handOffResult("busy", null, { busySince: lease.busySince });
  // The flusher releases the lease once it started; a return or throw before that releases it here.
  let dispatched = false;
  try {
    const cursorFile = memoryCursorPath(sid);
    const from = readCursor(cursorFile);
    const lastAt = handedOffAt(sid);
    if (ends) removeFile(cursorFile);
    const window = memoryWindowSince(payload.transcript_path || "", sid, from, opts.view);
    // A switch line the prompt hook did not see holds for later windows too.
    const noted = noteLineSpans(sid, window.all, opts.view);
    const body = await memoryBody(trigger, payload, window, lastAt, opts.view);
    if (!body) {
      // A spawn failure loses nothing the next session cannot say again.
      if (ends && opts.extraPosts?.length) dispatch({ posts: opts.extraPosts });
      return handOffResult("nothing", lastAt);
    }
    body.extra_tags.push(...(opts.extraTags ?? []));
    if (opts.defer === false) body.defer = false;
    const post = { op: "memory.set_from_messages", body, ...(opts.headers && { headers: opts.headers }) };
    const sent = { turns: body.messages.length, offLeftOut: window.offLeftOut(noted), id: opts.id ?? newWindowId() };
    if (ends) {
      // The notices file goes with the session.
      dispatched = dispatch({ posts: [post, ...(opts.extraPosts ?? [])] }, { timeoutMs });
      return handOffResult(dispatched ? "sent" : "failed", lastAt, sent);
    }
    const notice = { path: noticesPath(sid), id: sent.id };
    const extra = { notice, ...(save && { report: reportFor(sent.id, body) }) };
    dispatched = dispatchWindow(post, {
      cursorFile,
      from,
      next: window.next,
      held: lease.held,
      dispatch,
      timeoutMs,
      extra,
    });
    if (dispatched) {
      const at = Date.now();
      const exit = save && { exit_at: at + reportExitMs(timeoutMs) };
      appendNotice(notice.path, { e: "sent", id: sent.id, trigger, n: sent.turns, at, ...exit });
    }
    return handOffResult(dispatched ? "sent" : "failed", lastAt, sent);
  } finally {
    if (lease.held && !dispatched) releaseLease(lease.held.path, lease.held.id);
  }
}

const PASS_OVER = { passOver: true };
const BELOW_BAR = { belowBar: true };

/** What goes for the brief `window` after the cursor `from`: `{body}`, the
 *  session.brief_save body, saved to `key` or else to `resolveBriefKey`'s;
 *  `{passOver: true}` for a window that touches an off-the-record span or
 *  comes while recording is off, which the cursor moves past and is never
 *  sent; `{belowBar: true}` for one with no events or below the save bar,
 *  which the cursor stays before so the window grows until it is worth a
 *  brief; `{}` when there is no window, or one holding an `off-record` line
 *  that could not be kept, which the cursor stays before too. */
function briefWindowBody({ trigger, payload, sid, window, from, view, key }) {
  const { objs, rows, next } = window;
  if (next <= from) return {};
  // An `off-record` line the prompt hook did not see becomes a span of the
  // record. One that cannot be kept holds the cursor: the next save finds the
  // line again, so no later window sends what followed it.
  const prompts = objs ? personTurns(objs) : rows;
  const noted = noteLineSpans(sid, prompts, view);
  if (unrecordedLines(prompts, noted).length) return {};
  // A brief condenses its whole window: one that touches an off span is passed over.
  if (touchesOff(objs ?? rows, noted)) return PASS_OVER;
  // Switch lines are left out (`keptObjs`, `keptTurns`), as from every send.
  const events = objs ? transcriptEvents(keptObjs(objs, noted)) : journalEvents(keptTurns(rows, noted));
  // A save asked for now needs only the bar of a later save.
  if (!events.length || !worthSaving(events, { firstSave: trigger !== "save" && from === 0 })) return BELOW_BAR;
  const cwd = String(payload.cwd || process.cwd());
  const scope = resolveScope(cwd);
  // An automatic brief follows the owner's Record conversations switch. With
  // recording off (the server said so on a recent call) the window is not
  // sent, so turning recording back on never sends what happened while it was
  // off. The server refuses the save too; this only spares the round trip.
  if (readRecording(resolveServerUrl(), scope.org, scope.namespace) === false) return PASS_OVER;
  const head = git(["rev-parse", "--verify", "HEAD"], cwd);
  const branch = briefBranch(cwd);
  const body = briefBody(scope, {
    key: key || resolveBriefKey({ view, scope, branch }),
    sessionId: sid,
    // The run the session works under, unless the run ledger is off.
    runId: planeEnabled("ledger") && runLedgerEnabled() ? sessionRunId(sid) : "",
    branch,
    head,
    checkout: briefCheckout(cwd, head),
    trigger: BRIEF_TRIGGERS[trigger] || "manual",
    events,
    cursor: next,
  });
  return { body };
}

/**
 * Hand the events after the brief cursor to session.brief_save through the
 * flusher, saved to `opts.key`, else to the brief `resolveBriefKey` names. A
 * session with no id, or one that is off the record, saves nothing.
 * `opts.rollback` false is a work switch leaving the brief it was saving to:
 * the cursor is per session, not per brief, and the switch binds another
 * brief right after, so the cursor never goes back before these events (a
 * refused or unreached post, a spawn that failed) and moves past a window too
 * small to send. Those events would otherwise reach the next brief.
 * @param {HandOffTrigger} trigger  "save" goes on the wire as "stop"
 * @param {object} payload  the hook payload (session_id, transcript_path, cwd)
 * @param {{view: object, key?: string, timeoutMs?: number, headers?: Record<string, string>,
 *          leaseWaitMs?: number, dispatch?: typeof dispatchFlush, rollback?: boolean}} opts
 * @returns {Promise<HandOffResult>}
 */
export async function briefHandOff(trigger, payload, opts) {
  const sid = String(payload.session_id || "");
  const timeoutMs = opts.timeoutMs ?? BRIEF_TIMEOUT_MS;
  if (!sid || opts.view.off) return handOffResult("nothing", null);
  const lease = await handOffLease("brief", sid, trigger, opts, timeoutMs);
  if (!lease.ok) return handOffResult("busy", null, { busySince: lease.busySince });
  // The flusher releases the lease once it started; a return or throw before that releases it here.
  let dispatched = false;
  try {
    const cursorFile = briefCursorPath(sid);
    const from = readCursor(cursorFile);
    const lastAt = writtenAt(cursorFile);
    const window = briefWindowSince(String(payload.transcript_path || ""), sid, from);
    const rollback = opts.rollback ?? true;
    const { body, passOver, belowBar } = briefWindowBody({
      trigger,
      payload,
      sid,
      window,
      from,
      view: opts.view,
      key: opts.key,
    });
    if (passOver || (belowBar && !rollback)) writeCursor(cursorFile, window.next);
    if (!body) return handOffResult("nothing", lastAt);
    const post = { op: "session.brief_save", body, ...(opts.headers && { headers: opts.headers }) };
    const dispatch = opts.dispatch ?? dispatchFlush;
    dispatched = dispatchWindow(post, {
      cursorFile,
      from,
      next: window.next,
      held: lease.held,
      dispatch,
      timeoutMs,
      rollback,
    });
    return handOffResult(dispatched ? "sent" : "failed", lastAt);
  } finally {
    if (lease.held && !dispatched) releaseLease(lease.held.path, lease.held.id);
  }
}
