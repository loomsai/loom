// Detached delivery. A write the host must not wait for (a conversation
// append that embeds server-side, a brief revision that runs a model) is
// written to a job file and handed to hooks/loom-flush.mjs, spawned detached
// and unref'd: the hook exits at once and the flusher outlives it.
//
// Job shapes (the flusher's contract):
//   { appends: [<conversation.append body>], cursorPath, advanceTo }
//       sent one at a time, in transcript order (appendInOrder); the flusher
//       moves the cursor to advanceTo only when every append landed
//   { posts: [{ op, body, headers? }] }
//       any wire op, no cursor; `headers` are added to that request alone
//   { posts, cursorPath, advanceTo, rollbackTo, lease?, notice?, report? }
//       the sender already moved the cursor. A post the server refused or
//       never got restores rollbackTo; one whose outcome is unknown keeps the
//       moved cursor and is not resent (outcomeOf). `lease` ({path, id}) is
//       the sender's cursor lease (lib/cursor-lease.mjs), released once the
//       cursor is settled. `notice` ({path, id}) names the session's notices
//       file (lib/save-report.mjs) and the window, whose deferred reply's
//       queue id goes there. `report` (reportFor) makes the window a save:
//       one that would overtake this session's window still in the queue is
//       posted deferred, behind it (savePending), and once the cursor is
//       settled, the flusher learns what the save kept and writes that there
//       too (runReport).
//
// hooks/loom-record.mjs hands a whole hook payload to a detached copy of
// itself the same way (spawnDetached). That file is not a flusher job: the
// launcher replays it, and the flusher would find nothing in it to send.
//
// A flusher job is named loom-flush-<ms>-<pid>.json and a handed-off payload
// loom-record-<Event>-<ms>-<pid>.json; the client status check counts the
// ones older than ten minutes as stranded.

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { releaseLease } from "./cursor-lease.mjs";
import { redactSecrets } from "./loom-client.mjs";
import {
  LIST_POLL_MS,
  ORDER_WINDOW_MS,
  QUEUE_IDS_MAX,
  REPORT_REQUEST_MS,
  STATUS_POLL_MS,
  appendNotice,
  keptOf,
  queuedSince,
  readNoticeFile,
} from "./save-report.mjs";
import { writePrivateFile } from "./tmp-state.mjs";

const FLUSHER = fileURLToPath(new URL("../hooks/loom-flush.mjs", import.meta.url));

let lastStamp = 0;

/**
 * `<tmp>/loom-<kind>-<ms>-<pid>.json`. `ms` is the time, or one past the last
 * stamp this process took: the scripts hooks/loom-record.mjs runs dispatch
 * from one process, and two jobs of one millisecond would share a file.
 */
export function jobPath(kind, tmp = os.tmpdir()) {
  lastStamp = Math.max(Date.now(), lastStamp + 1);
  return path.join(tmp, `loom-${kind}-${lastStamp}-${process.pid}.json`);
}

/**
 * Write `text` to a new job file of `kind` and start `node <argv> <job file>`
 * detached: in its own session with no inherited stdio, so it outlives the
 * hook and the host process, though not a machine or container that goes
 * with the host. True when it was started; false (job file removed)
 * otherwise.
 */
export function spawnDetached(argv, text, { kind = "flush", env = process.env, spawnImpl = spawn, tmp } = {}) {
  const file = jobPath(kind, tmp);
  try {
    // The job carries session text: owner-only, like the other tmp state.
    writePrivateFile(file, text);
  } catch {
    return false;
  }
  try {
    const child = spawnImpl(process.execPath, [...argv, file], {
      detached: true,
      stdio: "ignore",
      // A detached child on Windows gets its own console unless hidden: no
      // window flashes per Stop.
      windowsHide: true,
      env,
    });
    // A spawn failure arrives as an 'error' event; unheard, it would crash the hook.
    child.on("error", () => {});
    child.unref();
    return true;
  } catch {
    try {
      fs.unlinkSync(file);
    } catch {
      /* already gone */
    }
    return false;
  }
}

/** Hand `job` to the flusher, whose requests are bounded by `timeoutMs`
 *  (spawnDetached's result). */
export function dispatchFlush(job, { timeoutMs = 15000, spawnImpl = spawn, tmp } = {}) {
  const env = { ...process.env, LOOM_HOOK_TIMEOUT_MS: String(timeoutMs) };
  return spawnDetached([FLUSHER], JSON.stringify(job), { env, spawnImpl, tmp });
}

/**
 * Post `appends` to conversation.append one at a time, in transcript order,
 * and resolve to the replies of those that landed. The server stamps a turn
 * when its append arrives, and appends sent side by side can arrive out of
 * order: a reply stamped before its own prompt. The first failure ends the
 * batch, so the next Stop's re-send never lands a later turn before an
 * earlier one. No append starts after `startBy` (epoch ms).
 */
export async function appendInOrder(appends, post, startBy = Infinity) {
  const replies = [];
  for (const append of appends) {
    if (Date.now() >= startBy) break;
    let reply = null;
    try {
      reply = await post("conversation.append", append);
    } catch {
      // A post that throws failed, like one that answers null.
    }
    if (!reply) break;
    replies.push(reply);
  }
  return replies;
}

/** @typedef {"ok"|"refused"|"unreached"|"unknown"} Outcome
 *  @typedef {{status: number, body: any, error?: string, code?: string}} WireResult */

/** Failure codes of a request that never reached the server: a connect that
 *  failed (refused, or a host or network unreachable or down), a failed name
 *  lookup, a send the off-record gate held, no token, a post that threw
 *  before sending (an invalid endpoint), or a server URL or header Node
 *  refused before opening a connection (a base URL with no scheme, a header
 *  value with a newline or none). */
export const UNREACHED_CODES = new Set([
  "ECONNREFUSED",
  "ENOTFOUND",
  "EAI_AGAIN",
  "ENETUNREACH",
  "EHOSTUNREACH",
  "ENETDOWN",
  "EHOSTDOWN",
  "OFF_RECORD",
  "NO_TOKEN",
  "CLIENT_ERROR",
  "ERR_INVALID_URL",
  "ERR_INVALID_PROTOCOL",
  "ERR_INVALID_CHAR",
  "ERR_INVALID_HTTP_TOKEN",
  "ERR_HTTP_INVALID_HEADER_VALUE",
]);
// A TLS handshake that failed: nothing was sent.
const TLS_FAILURE_RE = /^(CERT_|ERR_TLS_|ERR_SSL_)|SELF_SIGNED|UNABLE_TO_(VERIFY|GET)/;

/**
 * What a post's answer says about the request:
 *   ok        2xx with a JSON body
 *   refused   the server answered without keeping it: any 4xx (429 too), a 3xx
 *             (never followed), or a 5xx with a Loom error body that does not
 *             say the outcome is unknown
 *   unreached no request reached the server (UNREACHED_CODES, a TLS failure)
 *   unknown   it may have been kept: a 2xx whose body was cut off, a 5xx
 *             without a Loom error body (a proxy may have forwarded it), a
 *             queue that could not confirm it (EXTRACTION_QUEUE_UNAVAILABLE),
 *             `outcome_unknown`, and every other failure with no answer
 *             (a reset; a timeout, one whose connect never completed too,
 *             so a server whose packets are dropped loses every window
 *             until it answers again)
 * @param {WireResult} res
 * @returns {Outcome}
 */
export function outcomeOf(res) {
  const status = Number(res?.status) || 0;
  const body = res?.body;
  if (status >= 200 && status < 300) return body !== null && typeof body === "object" ? "ok" : "unknown";
  if (status >= 500) {
    const detail = body?.detail;
    if (detail?.code === "EXTRACTION_QUEUE_UNAVAILABLE" || detail?.outcome_unknown === true) return "unknown";
    return typeof detail?.code === "string" ? "refused" : "unknown";
  }
  if (status > 0) return "refused";
  const code = String(res?.code ?? "");
  return UNREACHED_CODES.has(code) || TLS_FAILURE_RE.test(code) ? "unreached" : "unknown";
}

/** The body of an `ok` answer, else null. */
export function bodyOf(res) {
  return outcomeOf(res) === "ok" ? res.body : null;
}

const REASON_CHARS = 120;

/** Why a refused or unreached post failed, in words the person reads:
 *  redacted, on one line, at most 120 characters. */
export function reasonOf(res) {
  const code = String(res?.code ?? "");
  if (code === "NO_TOKEN") return "no Loom token";
  if (code === "OFF_RECORD") return "off the record";
  if (outcomeOf(res) === "unreached") return "could not reach the server";
  const status = Number(res?.status) || 0;
  if (status === 429) return "too many requests";
  const detail = res?.body?.detail;
  const said = (typeof detail === "string" ? detail : detail?.message || detail?.code) || `HTTP ${status}`;
  return [...redactSecrets(String(said)).replace(/\s+/g, " ").trim()].slice(0, REASON_CHARS).join("");
}

/** The answer of a post that threw before it was sent. */
const CLIENT_ERROR = { status: 0, body: null, code: "CLIENT_ERROR" };

const isPathId = (v) => typeof v?.path === "string" && typeof v.id === "string";

/**
 * Deliver one job; the flusher's policy, with its I/O injected:
 *   post(op, body, headers, timeoutMs) → a WireResult
 *   cursor.read(path)       → the cursor file's text ("" when missing)
 *   cursor.write(path, n)
 *   release(path, id)       — removes the job's cursor lease
 *   noteRecording(appends, replies) — what the replies said about recording
 *   appendsStartBy          — epoch ms after which no append starts
 * Returns { postsOk, appendsOk, outcomes, results }: each post's Outcome and answer.
 */
export async function runFlushJob(
  input,
  { post, cursor, release = releaseLease, noteRecording = () => {}, appendsStartBy = Infinity },
) {
  const job = input && typeof input === "object" ? input : {};
  const appends = Array.isArray(job.appends) ? job.appends : [];
  const posts = (Array.isArray(job.posts) ? job.posts : []).filter((p) => p && typeof p.op === "string" && p.body);
  // Extracted inline, a save would land before this session's earlier window
  // still in the queue, whose facts it may restate or update.
  if (posts.length && (await savePending(job, post))) posts[0].body.defer = true;
  const results = (await Promise.allSettled(posts.map((p) => post(p.op, p.body, p.headers)))).map((r) =>
    r.status === "fulfilled" ? r.value : CLIENT_ERROR,
  );
  const outcomes = results.map(outcomeOf);
  const postsOk = outcomes.length > 0 && outcomes.every((o) => o === "ok");
  // A deferred window's queue id, for its save's report and for a later save
  // that must not overtake it.
  const queueId = bodyOf(results[0])?.queue_id;
  if (isPathId(job.notice) && typeof queueId === "string" && queueId) {
    appendNotice(job.notice.path, { e: "queued", id: job.notice.id, queue_id: queueId, at: Date.now() });
  }
  // A sender that moved its cursor ahead optimistically names rollbackTo: a
  // post the server refused or never got puts it back, unless a later job has
  // moved it on since. An unknown outcome keeps it, since the post may have
  // been kept.
  const rollback = outcomes.some((o) => o === "refused" || o === "unreached");
  if (!appends.length && job.cursorPath && Number.isInteger(job.rollbackTo) && rollback) {
    if (cursor.read(job.cursorPath).trim() === String(job.advanceTo)) cursor.write(job.cursorPath, job.rollbackTo);
  }
  // The cursor is settled: the next hand-off may read it.
  if (isPathId(job.lease)) release(job.lease.path, job.lease.id);

  let appendsOk = false;
  if (appends.length) {
    const replies = await appendInOrder(appends, async (op, body) => bodyOf(await post(op, body)), appendsStartBy);
    appendsOk = replies.length === appends.length;
    noteRecording(appends, replies);
    // The cursor moves only when every turn landed; otherwise the next Stop
    // re-reads and retries (msg_id makes a resend idempotent).
    if (appendsOk && job.cursorPath && Number.isInteger(job.advanceTo)) cursor.write(job.cursorPath, job.advanceTo);
  }
  return { postsOk, appendsOk, outcomes, results };
}

/** A save's JobReport: its id and the identity of the window body `body`
 *  it posts, user_id only when the body has one. */
export function reportFor(id, body) {
  return {
    id,
    org: body.org,
    namespace: body.namespace,
    agent: body.agent,
    ...("user_id" in body && { user_id: body.user_id }),
    session_id: body.session_id,
  };
}

const NOT_EXTRACTED = new Set(["pending", "running", "held"]);

/** Whether save `job`'s session has a deferred window from the last
 *  ORDER_WINDOW_MS not extracted yet, by one status call of the queue ids its
 *  notices file holds; false for a job that is no save, and when the call
 *  failed. */
async function savePending(job, post) {
  if (!isPathId(job.notice) || typeof job.report?.id !== "string") return false;
  const ids = queuedSince(readNoticeFile(job.notice.path), Date.now() - ORDER_WINDOW_MS);
  return ids.length > 0 && Boolean((await queueStatus(post, job.report, ids, job.posts[0]?.headers))?.pending);
}

/** One memory.extraction_status_mine of `queueIds`: whether any is not
 *  extracted yet (a held batch included), the done and failed ids, and the
 *  ids it lists as unknown (no batch this token may read), or null when the
 *  call failed. */
export async function queueStatus(post, report, queueIds, headers) {
  const body = { org: report.org, namespace: report.namespace, queue_ids: queueIds.slice(0, QUEUE_IDS_MAX) };
  const out = bodyOf(await post("memory.extraction_status_mine", body, headers, REPORT_REQUEST_MS).catch(() => null));
  if (!Array.isArray(out?.batches)) return null;
  const ids = (status) => out.batches.filter((b) => b?.status === status).map((b) => b.queue_id);
  return {
    pending: out.batches.some((b) => NOT_EXTRACTED.has(b?.status)),
    done: ids("done"),
    failed: ids("failed"),
    unknown: Array.isArray(out.unknown) ? out.unknown : [],
  };
}

/** One memory.list of the rows a save inserted, the only rows its tag is on:
 *  keptOf's {n, proposed, titles, keys}, or null when the call failed. It
 *  reads the window's own identity, never "*": extracted rows carry the
 *  capture's session id, and a user_id the window did not send reads as the
 *  same default on both. Held rows are included, or the review line would
 *  never show. */
export async function listSaved(post, report, headers) {
  const body = {
    org: report.org,
    namespace: report.namespace,
    agent: report.agent,
    ...("user_id" in report && { user_id: report.user_id }),
    session_id: report.session_id,
    tags: [`save:${report.id}`],
    include_proposed: true,
    limit: 50,
    preview_chars: 120,
  };
  const out = bodyOf(await post("memory.list", body, headers, REPORT_REQUEST_MS).catch(() => null));
  return Array.isArray(out?.entries) ? keptOf(out.entries) : null;
}

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Call `poll` every `everyMs` while a call can start by `deadline`; its
 *  first answer other than undefined. */
async function pollUntil(everyMs, deadline, { now, sleep }, poll) {
  while (now() + everyMs <= deadline) {
    await sleep(everyMs);
    const answer = await poll();
    if (answer !== undefined) return answer;
  }
  return undefined;
}

/**
 * After the post of a save (`result`), learn what it kept and write its
 * outcome to the job's notices file:
 *   failed   the server refused the post or was never reached; `denied` for a 401 or 403
 *   done     what the save's rows are: listed at once after an inline reply, or once a
 *            deferred batch is done (asked every STATUS_POLL_MS); after a post whose
 *            outcome is unknown, at the first list (every LIST_POLL_MS) that finds any,
 *            since the inline write lands as one bulk write
 *   unknown  none of that by `deadline`, a list that failed, or a failed batch, whose
 *            turns are in the queue, not after the cursor; a queue id the server lists
 *            as unknown ends the polling at once, since asking again changes nothing
 */
export async function runReport(job, result, { post, now = Date.now, sleep = delay, deadline }) {
  const { report, notice } = job ?? {};
  if (!isPathId(notice) || typeof report?.id !== "string") return;
  const headers = job.posts?.[0]?.headers;
  const write = ({ e, ...rest }) => appendNotice(notice.path, { e, id: report.id, ...rest, at: now() });
  const clock = { now, sleep };
  const o = outcomeOf(result);
  if (o === "refused" || o === "unreached") {
    const denied = o === "refused" && (result.status === 401 || result.status === 403);
    return write({ e: "failed", reason: reasonOf(result), ...(denied && { denied: true }) });
  }
  let listed = null;
  if (o === "unknown") {
    listed = await pollUntil(LIST_POLL_MS, deadline, clock, async () => {
      const found = await listSaved(post, report, headers);
      return found && found.n + found.proposed > 0 ? found : undefined;
    });
  } else if (result.body.deferred === true || result.body.queue_id) {
    const queueId = String(result.body.queue_id || "");
    // The last status poll ends by the deadline, so a done batch's list still ends before the exit.
    const status =
      queueId &&
      (await pollUntil(STATUS_POLL_MS, deadline - REPORT_REQUEST_MS, clock, async () => {
        const s = await queueStatus(post, report, [queueId], headers);
        return s?.done.length ? "done" : s?.failed.length || s?.unknown.length ? "failed" : undefined;
      }));
    if (status === "done") listed = await listSaved(post, report, headers);
  } else listed = await listSaved(post, report, headers);
  write(listed ? { e: "done", ...listed } : { e: "unknown" });
}
