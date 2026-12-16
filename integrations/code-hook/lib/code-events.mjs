// The code hook's event spool. Every read or search the hook judged
// (lib/code-policy.mjs) is one JSON line in a per-session file in $TMPDIR, and
// a line leaves that file only once code.hook_events accepted it, or can never
// accept it.
//
// Files, all owner-only through lib/tmp-state.mjs and named by hashes:
//   loom-code-events-<h>.events.jsonl         the spool of one server, token
//                                             (its jti), repository and session
//   loom-code-events-claim-<h>.events.jsonl   lines a flusher took to post
//   loom-code-events-retry-<h16>.jsonl        one chunk the server may have
//                                             stored: posted again unchanged
//   loom-code-events-job-<ms>-<pid>.json      a detached flusher's claims
//   loom-code-events-{posted,n1,sweep}-<h>.json   the last post of a spool, the
//                                             last 404 of a server, the last
//                                             idle sweep
// The day-old sweep of lib/tmp-state.mjs leaves them all alone: this module
// drops lines older than MAX_AGE_MS itself, by their ts_ms. The two
// extensions of a spool and a claim, and a retry file's 16 hex digits, keep
// them out of an older plugin's day-old sweep too, which takes any
// `loom-<kind>-<12 hex>` name with one extension.
//
// A spool is flushed when it holds FLUSH_LINES lines, FLUSH_EVERY_MS after its
// last post, at the session's end (flushSession), and when it has been idle
// for IDLE_MS (sweepIdleSpools, at most once per SWEEP_EVERY_MS). A flush
// claims the spool by renaming it, so of two flushers only one posts a line,
// and hands the claim to hooks/loom-code-events-flush.mjs, started detached
// with the hook's client: the hook replies without waiting for the server. In
// a host that runs the hook in its own process (OpenCode), whose
// process.execPath is the host and not Node, startInlineFlush has this process
// post the claims instead, one flush at a time, never awaited by a judged call
// and naming no call, as the flusher's posts do.

import { createHash, randomBytes } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { ID_RE, TOKENS_MAX } from "./code-contract.mjs";
import { DEFAULT_READ_LIMIT, UNCOUNTED_LINES, readSpan } from "./code-shunt.mjs";
import { spawnDetached } from "./flush-job.mjs";
import { hookClient } from "./hook-client.mjs";
import {
  asHookScript,
  envSwitch,
  planeEnabled,
  postBoundedResult,
  resolveServerUrl,
  resolveToken,
  tokenId,
} from "./loom-client.mjs";
import { pluginVersion } from "./server-version.mjs";
import {
  readJsonFile,
  readPrivateFile,
  removeFile,
  tmpStatePath,
  writeJsonFile,
  writePrivateFile,
} from "./tmp-state.mjs";

const FLUSHER = fileURLToPath(new URL("../hooks/loom-code-events-flush.mjs", import.meta.url));
const MINUTE_MS = 60 * 1000;
export const FLUSH_LINES = 20;
export const FLUSH_EVERY_MS = MINUTE_MS;
// Past it a spool drops its oldest lines, and a user's retry files, which
// hold at most this many lines together, their oldest files: a server that
// never answers costs bounded files.
export const SPOOL_MAX_LINES = 2000;
export const MAX_AGE_MS = 7 * 24 * 60 * MINUTE_MS;
export const IDLE_MS = 10 * MINUTE_MS;
const SWEEP_EVERY_MS = 10 * MINUTE_MS;
// A claim this old lost its flusher: the next sweep takes it over.
const CLAIM_STALE_MS = 10 * MINUTE_MS;
// A server that answered 404 does not serve code.hook_events yet: nothing is
// posted to it for an hour, and the lines wait in their spool.
const OLD_SERVER_MS = 60 * MINUTE_MS;
// code.hook_events takes at most this many events per post.
export const CHUNK_EVENTS = 200;
const POST_TIMEOUT_MS = 10_000;
// What one post of a flush in the host's process (startInlineFlush) may
// wait: the host's exit waits for every such post still running. A post past
// it keeps its chunk for a retry.
const INLINE_POST_TIMEOUT_MS = 2_000;
// The fields every line of one post shares, in the order of the group key.
const GROUP = ["srv", "tid", "org", "namespace", "session_id", "client", "hook_version"];

// The extension of a spool and of a claim.
const LINES_EXT = ".events.jsonl";
const SPOOL_RE = /^loom-code-events-[0-9a-f]{12}\.events\.jsonl$/;
const CLAIM_RE = /^loom-code-events-claim-[0-9a-f]{12}\.events\.jsonl$/;
const RETRY_RE = /^loom-code-events-retry-[0-9a-f]{16}\.jsonl$/;
// Markers and job files, dropped by their mtime.
const AGED_RE = /^loom-code-events-(?:(?:posted|n1|sweep)-[0-9a-f]{12}|job-\d+-\d+)\.json$/;
const UID = typeof process.getuid === "function" ? process.getuid() : null;

/** A hook event's id: 12 hex digits of milliseconds, then 8 random ones. */
export function eventId(now = Date.now()) {
  return now.toString(16).padStart(12, "0") + randomBytes(4).toString("hex");
}

/**
 * Tokens a read puts into the model's context: the file's bytes/4, scaled to
 * the share of lines a ranged read's span covers, then cut to what the
 * client shows for one call (`cap`, the adapter's READ_CAPS entry for the
 * tool): `lines` (the span's first lines), `tokens`, `inlineChars` (4
 * characters a token), and for a whole read of a file over `refuseBytes`,
 * which the client refuses, `refusedTokens`. A file whose lines were not
 * counted (UNCOUNTED_LINES) has no known end, so a ranged or line-capped read
 * of it, a `tail -n N` included, is priced at every line it asks for (2,000
 * without a limit) wherever it starts, each `lineBytes`, the mean length of a
 * line in the file's first bytes, and at most the whole file. Never over
 * TOKENS_MAX, past which the server drops the event.
 */
export function estimateTokensRead({ bytes, lineCount, lineBytes, offset, limit, cap = {} }) {
  const b = Number(bytes);
  if (!Number.isFinite(b) || b <= 0) return 0;
  const whole = offset == null && limit == null;
  if (whole && cap.refuseBytes && b > cap.refuseBytes) return cap.refusedTokens;
  const shown = cap.lines ? Math.min(limit ?? cap.lines, cap.lines) : limit;
  let tokens = Math.floor(b / 4);
  if (!whole || shown != null) {
    if (lineCount === UNCOUNTED_LINES) {
      const want = shown > 0 ? Math.floor(shown) : DEFAULT_READ_LIMIT;
      tokens = Math.min(tokens, Math.floor((want * lineBytes) / 4));
    } else {
      const { start, end } = readSpan({ lineCount, offset, limit: shown });
      tokens = start ? Math.floor((b * (end - start + 1)) / Number(lineCount) / 4) : 0;
    }
  }
  return Math.min(
    tokens,
    TOKENS_MAX,
    cap.tokens ?? Infinity,
    cap.inlineChars ? Math.floor(cap.inlineChars / 4) : Infinity,
  );
}

/** The spool of the scope a line's `head` names. */
function spoolPath(head, tmp) {
  const key = `${head.srv}|${head.tid}|${head.org}/${head.namespace}|${head.session_id}`;
  return tmpStatePath("code-events", key, { ext: LINES_EXT, tmp });
}

/** The lines of `file`, [] when it is missing or not ours. */
function fileLines(file) {
  try {
    return readPrivateFile(file).split("\n").filter(Boolean);
  } catch {
    return [];
  }
}

/** A spool line as {raw, line}, null when it does not parse as one. */
function parsed(raw) {
  try {
    const line = JSON.parse(raw);
    return line?.v === 1 && line.ev && typeof line.ev === "object" ? { raw, line } : null;
  } catch {
    return null;
  }
}

/** This user's regular files in `tmp` whose name matches one of `res`, as
 *  {name, file, st}, from one listing: a link, a hard link or another user's
 *  file is left alone. */
function ownFiles(tmp, ...res) {
  let names = [];
  try {
    names = fs.readdirSync(tmp);
  } catch {
    return [];
  }
  return names.flatMap((name) => {
    if (!res.some((re) => re.test(name))) return [];
    const file = path.join(tmp, name);
    try {
      const st = fs.lstatSync(file);
      return st.isFile() && st.nlink === 1 && (UID === null || st.uid === UID) ? [{ name, file, st }] : [];
    } catch {
      return [];
    }
  });
}

/** Take `file` for this process by renaming it to a claim of its own; the
 *  claim's path, "" when another process took it first. */
function claim(file, tmp) {
  const to = tmpStatePath("code-events-claim", `${file}|${process.pid}|${randomBytes(8).toString("hex")}`, {
    ext: LINES_EXT,
    tmp,
  });
  try {
    fs.renameSync(file, to);
    return to;
  } catch {
    return "";
  }
}

/** Append `lines` ({raw}) to their spool, best effort. */
function reappend(head, lines, tmp) {
  try {
    writePrivateFile(spoolPath(head, tmp), lines.map((l) => `${l.raw}\n`).join(""), { append: true });
  } catch {
    /* tmp not writable: those lines are lost */
  }
}

const oldServerPath = (srv, tmp) => tmpStatePath("code-events-n1", srv, { tmp });

/** Whether `srv` answered code.hook_events with 404 in the last hour. */
function oldServer(srv, tmp, now) {
  const marker = readJsonFile(oldServerPath(srv, tmp), null);
  return Boolean(marker) && now - Number(marker.ts) < OLD_SERVER_MS;
}

// Set by startInlineFlush: the spools this process wrote and no flush has
// taken yet ({spool: tmp}), and its posts, each after the one before.
let inline = null;

/** Start the detached flusher on `claims`, or post them in this process
 *  after startInlineFlush, as the flusher's script and so naming none of the
 *  calls this process judges (asHookScript), each post there waiting at most
 *  INLINE_POST_TIMEOUT_MS; true when it started. The flusher is given this
 *  hook's client, so it resolves the server this hook resolved. Either posts
 *  only while the code plane runs. A claim whose flusher never starts, or
 *  posts nothing, is taken over by a later sweep. */
function startFlusher(claims, { tmp, spawn = spawnDetached }) {
  if (!claims.length) return false;
  if (inline) {
    const post = () => planeEnabled("code") && postClaims(claims, { tmp, timeoutMs: INLINE_POST_TIMEOUT_MS });
    inline.posts = inline.posts.then(() => asHookScript(FLUSHER, post)).catch(() => {});
    return true;
  }
  const env = { ...process.env, LOOM_CLIENT: hookClient() };
  return spawn([FLUSHER], JSON.stringify({ v: 1, claims }), { kind: "code-events-job", env, tmp });
}

/** Claim `files`, spools in `tmp`, and flush them in one flush; nothing
 *  while the server answers 404. True when a flusher started. */
function flushFiles(files, { tmp, now, spawn }) {
  if (oldServer(resolveServerUrl(), tmp, now)) return false;
  return startFlusher(files.map((file) => claim(file, tmp)).filter(Boolean), { tmp, spawn });
}

/**
 * From now on, flush in this process and start no child: for a host that
 * runs the hook in its own process (OpenCode), where process.execPath starts
 * the host, not the flusher. Every FLUSH_EVERY_MS the spools this process
 * wrote are flushed when due (claimDue), and all of them when the host
 * disposes the hook or its process runs out of work. Returns that dispose,
 * which resolves once every post started so far settles, a flush already
 * running included, each post waiting at most INLINE_POST_TIMEOUT_MS. It
 * leaves the minute's flush running: its timer never holds the process, and a
 * host that sets the hook up again keeps it. Once per process; a second call
 * returns the first's.
 */
export function startInlineFlush() {
  if (inline) return inline.dispose;
  const spools = new Map();
  // Flush the spools of each tmp in one flush, whose posts stop at the first
  // that fails (postClaims), and forget each spool a flush took or another
  // process did: appendEvents adds it again at its next line. A throw here
  // would reach the host's process.
  const each = (flush) => {
    const byTmp = new Map();
    for (const [spool, tmp] of spools) byTmp.set(tmp, [...(byTmp.get(tmp) ?? []), spool]);
    try {
      for (const [tmp, files] of byTmp) flush(files, tmp);
    } catch {
      /* an unresolvable server: the spools wait for a later flush or sweep */
    }
    for (const spool of spools.keys()) if (!fs.existsSync(spool)) spools.delete(spool);
  };
  const flushDue = (files, tmp) => {
    const now = Date.now();
    startFlusher(files.map((file) => claimDue(file, { tmp, now })).filter(Boolean), { tmp });
  };
  setInterval(() => each(flushDue), FLUSH_EVERY_MS).unref();
  const dispose = () => {
    each((files, tmp) => flushFiles(files, { tmp, now: Date.now() }));
    return inline.posts;
  };
  inline = { spools, posts: Promise.resolve(), dispose };
  process.once("beforeExit", dispose);
  return dispose;
}

/**
 * Keep the `events` lib/code-policy.mjs judged for one `call` in `scope`
 * ({org, namespace}), then flush the spool when it is due (maybeFlush).
 * Nothing is kept with LOOM_SHUNT_REPORT off (the developer's own opt-out),
 * without a token that carries a jti (tokenId), or for a session id the
 * server would not store. Never throws.
 */
export function appendEvents(scope, call, events, { tmp = os.tmpdir(), now = Date.now(), spawn } = {}) {
  if (!events.length || !envSwitch("LOOM_SHUNT_REPORT", true) || !ID_RE.test(String(call.session_id))) return;
  try {
    const tid = tokenId(resolveToken());
    if (!tid) return;
    const head = {
      v: 1,
      srv: resolveServerUrl(),
      tid,
      org: scope.org,
      namespace: scope.namespace,
      session_id: call.session_id,
      client: call.client,
      hook_version: pluginVersion(),
    };
    const spool = spoolPath(head, tmp);
    writePrivateFile(spool, events.map((ev) => `${JSON.stringify({ ...head, ev })}\n`).join(""), { append: true });
    inline?.spools.set(spool, tmp);
    let lines = fileLines(spool).length;
    if (lines > SPOOL_MAX_LINES) {
      const taken = claim(spool, tmp);
      if (taken) {
        reappend(
          head,
          fileLines(taken)
            .slice(-SPOOL_MAX_LINES)
            .map((raw) => ({ raw })),
          tmp,
        );
        removeFile(taken);
        lines = SPOOL_MAX_LINES;
      }
    }
    maybeFlush(spool, { srv: head.srv, tmp, now, spawn, lines });
  } catch {
    /* an unresolvable server or an unwritable tmp: the events are lost, never the verdict */
  }
}

/** Claim `spool` when it is due: FLUSH_LINES lines, or a line and no post in
 *  FLUSH_EVERY_MS. Nothing while its server answers 404. `lines` is the
 *  spool's count when the caller has it; the file is read without one. The
 *  claim, or null. */
function claimDue(spool, { srv = resolveServerUrl(), tmp, now, lines }) {
  if (oldServer(srv, tmp, now)) return null;
  lines ??= fileLines(spool).length;
  const marker = tmpStatePath("code-events-posted", spool, { tmp });
  const last = readJsonFile(marker, null);
  if (!lines || (lines < FLUSH_LINES && last && now - Number(last.ts) < FLUSH_EVERY_MS)) return null;
  const taken = claim(spool, tmp);
  if (taken) writeJsonFile(marker, { ts: now });
  return taken;
}

/** Flush `spool` when it is due (claimDue). True when a flusher started. */
export function maybeFlush(spool, { srv, tmp = os.tmpdir(), now = Date.now(), spawn, lines } = {}) {
  const taken = claimDue(spool, { srv, tmp, now, lines });
  return taken ? startFlusher([taken], { tmp, spawn }) : false;
}

/** What waits to be posted, for the status checks (lib/code-check.mjs), from
 *  this user's spool, claim and retry files: `events`, the lines a flush by
 *  the current server and token would post (ownedBy, not older than
 *  MAX_AGE_MS), `oldestMs` the ts_ms of the oldest of them (0 for none),
 *  `others`, the lines of another server or token, which only that identity
 *  posts, and whether the current server answered code.hook_events with 404
 *  in the last hour. Never throws. */
export function spoolBacklog({ tmp = os.tmpdir(), now = Date.now() } = {}) {
  let current = null;
  let old = false;
  try {
    current = { srv: resolveServerUrl(), tid: tokenId(resolveToken()) };
    old = oldServer(current.srv, tmp, now);
  } catch {
    /* an unresolvable server answers nothing, and no line is this identity's */
  }
  let events = 0;
  let others = 0;
  let oldestMs = 0;
  for (const { file } of ownFiles(tmp, SPOOL_RE, CLAIM_RE, RETRY_RE)) {
    for (const l of fileLines(file).map(parsed)) {
      if (!l || !postable(l, now)) continue;
      if (!current || !ownedBy(l.line, current)) {
        others += 1;
        continue;
      }
      const ts = Number(l.line.ev.ts_ms);
      events += 1;
      oldestMs = oldestMs ? Math.min(oldestMs, ts) : ts;
    }
  }
  return { events, oldestMs, others, oldServer: old };
}

/** Flush every spool of session `sessionId` (Stop, SessionEnd). True when a
 *  flusher started. */
export function flushSession(sessionId, { tmp = os.tmpdir(), now = Date.now(), spawn } = {}) {
  // While the server answers 404 no spool is read: a Stop must stay cheap.
  if (!sessionId || oldServer(resolveServerUrl(), tmp, now)) return false;
  const claims = ownFiles(tmp, SPOOL_RE)
    .filter(({ file }) => parsed(fileLines(file)[0] ?? "")?.line.session_id === sessionId)
    .map(({ file }) => claim(file, tmp))
    .filter(Boolean);
  return startFlusher(claims, { tmp, spawn });
}

/** The newest ts_ms of a file's lines; 0 for none. Re-appended lines keep
 *  theirs, so a file's mtime does not say how old its lines are. */
function newestEvent(file) {
  return fileLines(file).reduce((n, raw) => Math.max(n, Number(parsed(raw)?.line.ev.ts_ms) || 0), 0);
}

/** Whether a sweep hands file `name` to a flusher: a spool not written for
 *  `idleMs`, or a claim older than CLAIM_STALE_MS, whose flusher was lost. */
const sweepDue = (name, st, now, idleMs) =>
  (SPOOL_RE.test(name) && now - st.mtimeMs >= idleMs) ||
  // A rename leaves the mtime: ctime is when the claim was taken.
  (CLAIM_RE.test(name) && now - st.ctimeMs >= CLAIM_STALE_MS);

/**
 * At most once per SWEEP_EVERY_MS, from one listing of `tmp`: remove this
 * user's spool, claim and retry files whose newest line is older than
 * MAX_AGE_MS, and markers and jobs older than that; then flush every spool
 * not written for `idleMs`, whatever its session, and take over every claim
 * older than CLAIM_STALE_MS. True when a flusher started. Never throws.
 */
export function sweepIdleSpools({ idleMs = IDLE_MS, tmp = os.tmpdir(), now = Date.now(), spawn } = {}) {
  const marker = tmpStatePath("code-events-sweep", UID ?? "", { tmp });
  const last = readJsonFile(marker, null);
  if (last && now - Number(last.ts) < SWEEP_EVERY_MS) return false;
  writeJsonFile(marker, { ts: now });
  const due = [];
  for (const { name, file, st } of ownFiles(tmp, SPOOL_RE, CLAIM_RE, RETRY_RE, AGED_RE)) {
    const old = AGED_RE.test(name) ? now - st.mtimeMs >= MAX_AGE_MS : newestEvent(file) < now - MAX_AGE_MS;
    if (old) removeFile(file);
    else if (sweepDue(name, st, now, idleMs)) due.push(file);
  }
  try {
    return flushFiles(due, { tmp, now, spawn });
  } catch {
    return false; // an unresolvable server: the spools wait, never the verdict
  }
}

// How a post settled its chunk, and so whether the flush posts on.
const SETTLED = "settled";
const FAILED = "failed";
const ABSENT = "absent";

/**
 * Post one chunk of lines that share `head`, and settle them by the answer:
 * SETTLED when stored (2xx) or never storable (another 4xx), or back in the
 * spool on 401 or 403, posted again by the identity that judged them; ABSENT
 * on 404, a server without the op: back in the spool, and the server is left
 * alone for an hour; FAILED on no answer, 408, 429 or 5xx: the server may
 * have stored them, and the caller keeps them unchanged in a retry file.
 */
async function postChunk(head, lines, { tmp, now, post, timeoutMs }) {
  const body = {
    org: head.org,
    namespace: head.namespace,
    session_id: head.session_id,
    client: head.client,
    hook_version: head.hook_version,
    events: lines.map((l) => l.line.ev),
  };
  const { status } = await post("code.hook_events", body, { timeoutMs });
  if (status === 0 || status === 408 || status === 429 || status >= 500) return FAILED;
  if (status === 404) writeJsonFile(oldServerPath(head.srv, tmp), { ts: now });
  if (status === 404 || status === 401 || status === 403) reappend(head, lines, tmp);
  return status === 404 ? ABSENT : SETTLED;
}

/** A retry file of `lines` (the chunk's own bytes, so a post of it again
 *  sends what the server may have stored); then the user's retry files hold
 *  at most SPOOL_MAX_LINES lines: past that the oldest files go. */
function keepForRetry(lines, tmp) {
  const text = lines.map((l) => `${l.raw}\n`).join("");
  const name = `loom-code-events-retry-${createHash("sha256").update(text).digest("hex").slice(0, 16)}.jsonl`;
  try {
    writePrivateFile(path.join(tmp, name), text);
  } catch {
    return; // tmp not writable: the chunk is lost
  }
  const others = ownFiles(tmp, RETRY_RE).filter((f) => f.name !== name);
  others.sort((a, b) => b.st.mtimeMs - a.st.mtimeMs);
  let kept = lines.length;
  for (const { file } of others) {
    kept += fileLines(file).length;
    if (kept > SPOOL_MAX_LINES) removeFile(file);
  }
}

/** Give a claimed retry file back its name, and so its place among the
 *  oldest; a claim left behind is taken over by a later sweep. */
function putBack(taken, file) {
  try {
    fs.renameSync(taken, file);
  } catch {
    /* left as a claim */
  }
}

/** Whether `head` is the current server's and token's: lines are posted only
 *  by the identity that judged them. */
const ownedBy = (head, current) => head.srv === current.srv && head.tid === current.tid;

/** Whether the spool line `l` ({line}) is young enough to post: one older
 *  than MAX_AGE_MS is dropped. */
const postable = (l, now) => Number(l.line.ev.ts_ms) >= now - MAX_AGE_MS;

/**
 * Post this user's retry files of the `current` identity, oldest first, each
 * as the one chunk it holds and taken by a rename, so of two flushers only
 * one posts it. Stops at the first post that does not settle: one that fails
 * again keeps its name, one a 404 answers is back in its spool, and the files
 * after it are not taken. The answer that stopped it, else SETTLED.
 */
async function postRetries(current, opts) {
  const retries = ownFiles(opts.tmp, RETRY_RE).sort((a, b) => a.st.mtimeMs - b.st.mtimeMs);
  for (const { file } of retries) {
    const taken = claim(file, opts.tmp);
    if (!taken) continue;
    const lines = fileLines(taken).map(parsed).filter(Boolean);
    const head = lines[0]?.line;
    // Another identity's chunk waits for it.
    if (!head || !ownedBy(head, current)) {
      putBack(taken, file);
      continue;
    }
    const answer = await postChunk(head, lines, opts);
    if (answer === FAILED) putBack(taken, file);
    else removeFile(taken);
    if (answer !== SETTLED) return answer;
  }
  return SETTLED;
}

/** The lines of claim `file` not older than MAX_AGE_MS, in groups that
 *  share the fields of one post. */
function claimGroups(file, now) {
  const groups = new Map();
  for (const l of fileLines(file).map(parsed)) {
    if (!l || !postable(l, now)) continue;
    const key = JSON.stringify(GROUP.map((f) => l.line[f]));
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(l);
  }
  return groups.values();
}

/**
 * The flusher's body: post this user's retry files (postRetries), then every
 * line of `claims` (paths of claim files in `tmp`) in chunks of CHUNK_EVENTS
 * per scope. A line older than MAX_AGE_MS is dropped; one of another server
 * or token goes back to its spool. Once a post fails (no answer, 408, 429 or
 * 5xx) or answers 404, nothing more is posted to that server: the claims'
 * other lines go back to their spools, which SPOOL_MAX_LINES bounds, so an
 * outage leaves at most one new retry file per flush. A claim is removed once
 * each of its chunks is settled. Each post waits at most `timeoutMs`.
 * `post` is for tests.
 */
export async function postClaims(
  claims,
  { tmp = os.tmpdir(), now = Date.now(), post = postBoundedResult, timeoutMs = POST_TIMEOUT_MS } = {},
) {
  const tid = tokenId(resolveToken());
  if (!tid) return;
  const current = { srv: resolveServerUrl(), tid };
  const opts = { tmp, now, post, timeoutMs };
  let answer = await postRetries(current, opts);
  for (const file of claims) {
    // A job names claims of this tmp only; anything else is not this module's to read or remove.
    if (path.dirname(file) !== tmp || !CLAIM_RE.test(path.basename(file))) continue;
    for (const lines of claimGroups(file, now)) {
      const head = lines[0].line;
      if (!ownedBy(head, current)) {
        reappend(head, lines, tmp);
        continue;
      }
      for (let i = 0; i < lines.length; i += CHUNK_EVENTS) {
        const chunk = lines.slice(i, i + CHUNK_EVENTS);
        if (answer !== SETTLED) {
          reappend(head, chunk, tmp);
          continue;
        }
        answer = await postChunk(head, chunk, opts);
        if (answer === FAILED) keepForRetry(chunk, tmp);
      }
    }
    removeFile(file);
  }
}
