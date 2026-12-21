// Which coding session a hook serves, and whether it is off the record.
//
// SessionStart writes one record per session (lib/durable-state.mjs): its
// lineage (the session it continues), its off-the-record spans
// `[start_ms, end_ms | null)`, the time before which its history was copied
// from another session (`inherited_before_ms`: never sent), the prompt a
// `loom: no-recall` covers and the workstream the session is bound to
// (`work`). The switch writers (lib/session-switches.mjs) and `setSessionWork`
// change it. Every other hook only reads it, through `sessionView`.
//
// A session whose record cannot be read is off. One whose off switch could
// not be written there is held off by an offhold file in $TMPDIR, which
// `sessionView` folds in whatever the record says (the whole session when
// its spans cannot be read); a cleared temp directory loses it, which the
// confirmation says.
//
// Imports only node: modules, tmp-state, attention, end-strip and the other
// off-the-record modules (lib/loom-client.mjs imports the send gate).

import fs from "node:fs";
import os from "node:os";

import { withoutTrailing } from "./end-strip.mjs";
import {
  MAX_SPANS,
  durablePath,
  durableRootState,
  readDurable,
  updateDurable,
  writeDurable,
} from "./durable-state.mjs";
import { readPrivateFile, tmpStatePath } from "./tmp-state.mjs";

// How far a fork's parent is looked for: a first prompt with pasted images
// runs to megabytes.
const FORK_READ_MAX_BYTES = 32 * 1024 * 1024;
const FORK_CHUNK_BYTES = 1024 * 1024;

/** `$TMPDIR/loom-offhold-<12 hex>.hold.json`: while it exists the session is
 *  off. Two extensions, so the stale-state sweep's pattern for other state,
 *  an older plugin's included, never takes it (lib/tmp-state.mjs). */
export function offholdPath(sessionId, { tmp = os.tmpdir() } = {}) {
  return tmpStatePath("offhold", String(sessionId ?? "").toLowerCase(), { ext: ".hold.json", tmp });
}

/** A fresh record for `payload`'s session: on, no span, its own lineage. */
export function newRecord(payload, now, client) {
  const session = String(payload?.session_id ?? "");
  return {
    v: 1,
    session,
    lineage: session.toLowerCase(),
    parent: "",
    client: String(client ?? ""),
    transcript: String(payload?.transcript_path || ""),
    started_ms: now,
    off: false,
    ever_off: false,
    spans: [],
    inherited_before_ms: 0,
    no_recall: { turn: "", at_ms: 0 },
    carried: "",
    closes: [],
    work: null,
  };
}

/** A workstream name: what `normalizeWorkName` keeps. */
export const WORK_NAME_RE = /^[a-z0-9](?:[a-z0-9._-]{0,58}[a-z0-9])?$/;

/** `raw` as a workstream name: trailing `.,;:!?` stripped, then lowercased.
 *  Null unless it matches WORK_NAME_RE, and for `new` and `close`, which are
 *  `loom: work` forms. */
export function normalizeWorkName(raw) {
  const name = withoutTrailing(String(raw ?? ""), /[.,;:!?]/).toLowerCase();
  return WORK_NAME_RE.test(name) && name !== "new" && name !== "close" ? name : null;
}

/** `value` as a WorkBinding `{name, org, namespace, at_ms}`, or null for
 *  anything malformed; never throws. */
export function workOf(value) {
  if (!value || typeof value !== "object") return null;
  const { name, org, namespace, at_ms } = value;
  const ok =
    typeof name === "string" &&
    normalizeWorkName(name) === name &&
    typeof org === "string" &&
    org !== "" &&
    typeof namespace === "string" &&
    namespace !== "" &&
    Number.isSafeInteger(at_ms);
  return ok ? { name, org, namespace, at_ms } : null;
}

/** The name of `view`'s workstream when its binding is for `scope`'s org and
 *  namespace, else "": a binding made under another token's scope is none. */
export function boundWorkName(view, scope) {
  const work = view?.work;
  return work && work.org === scope.org && work.namespace === scope.namespace ? work.name : "";
}

const sameWork = (a, b) =>
  a === b ||
  Boolean(a && b && a.name === b.name && a.org === b.org && a.namespace === b.namespace && a.at_ms === b.at_ms);

/** Write `work` (a WorkBinding, or null for none) to `payload`'s session
 *  record, every other field kept. `updateDurable` takes no lock, so a writer
 *  that read the record before this write (a Stop noting line spans, an off
 *  or on switch) drops the binding with its own: the record is read back, and
 *  written once more when it does not hold `work`. True when a read-back
 *  holds it; never throws. `update` is a test seam. */
export function setSessionWork(
  payload,
  work,
  { client = "", now = Date.now(), env = process.env, update = updateDurable } = {},
) {
  const sid = String(payload?.session_id ?? "");
  if (!sid) return false;
  const file = durablePath("sessions", sid, { env });
  for (let attempt = 0; attempt < 2; attempt++) {
    update(file, (rec) => ({ ...(rec ?? newRecord(payload, now, client)), work }));
    const got = readDurable(file);
    if (got.state === "ok" && sameWork(workOf(got.value.work), work)) return true;
  }
  return false;
}

/** `spans` sorted by start, at most MAX_SPANS: the two oldest merge, so the
 *  off range only widens and an open span stays open. */
export function capSpans(spans) {
  const out = spans.map(([s, e]) => [s, e]).sort((a, b) => a[0] - b[0]);
  while (out.length > MAX_SPANS) {
    const [[s1, e1], [, e2]] = out.splice(0, 2);
    out.unshift([s1, e1 === null || e2 === null ? null : Math.max(e1, e2)]);
  }
  return out;
}

/** The `closes` entries whose end is still the end of a span, the last MAX_SPANS. */
export function keepCloses(closes, spans) {
  const ends = new Set(spans.map(([, e]) => e).filter((e) => e !== null));
  return closes.filter(([end]) => ends.has(end)).slice(-MAX_SPANS);
}

/** `a` and `b` as one span list: one span per start, an open end over a closed one. */
export function mergeSpans(a, b) {
  const byStart = new Map();
  for (const [s, e] of [...a, ...b]) {
    const prior = byStart.get(s);
    byStart.set(s, prior === undefined ? e : prior === null || e === null ? null : Math.max(prior, e));
  }
  return capSpans([...byStart]);
}

const isSpan = (p) =>
  Array.isArray(p) && p.length === 2 && Number.isSafeInteger(p[0]) && (p[1] === null || Number.isSafeInteger(p[1]));

// What an offhold file whose spans cannot be read holds off: the whole session.
const WHOLE = [[0, null]];

/** The offhold file's spans; WHOLE when they do not parse. */
function offholdSpans(file) {
  try {
    const hold = JSON.parse(readPrivateFile(file));
    return hold?.v === 1 && Array.isArray(hold.spans) && hold.spans.every(isSpan) ? hold.spans : WHOLE;
  } catch {
    return WHOLE;
  }
}

/**
 * What every hook reads of a session; never throws:
 * {session, lineage, off, everOff, spans, inheritedBeforeMs, noRecall,
 *  unreadable, durableFail, carried, closes, work}. An unreadable record reads
 * off; an offhold file reads off (`durableFail`) with its spans merged in,
 * whatever the record says, and one torn or emptied holds the whole session off.
 * `noRecall` is null when no `loom: no-recall` is pending; `work`, a
 * WorkBinding, is null when no workstream is bound or the record's is malformed.
 */
export function sessionView(sessionId, { env = process.env, tmp = os.tmpdir() } = {}) {
  const session = String(sessionId ?? "");
  const got = session ? readDurable(durablePath("sessions", session, { env })) : { state: "missing" };
  const rec = got.state === "ok" ? got.value : null;
  const unreadable = got.state === "unreadable";
  const view = {
    session,
    lineage: rec?.lineage || session.toLowerCase(),
    off: unreadable || Boolean(rec?.off),
    everOff: unreadable || Boolean(rec?.ever_off),
    spans: rec ? rec.spans.map(([s, e]) => [s, e]) : [],
    inheritedBeforeMs: rec?.inherited_before_ms ?? 0,
    noRecall: rec?.no_recall.at_ms ? { ...rec.no_recall } : null,
    unreadable,
    durableFail: false,
    carried: rec?.carried ?? "",
    closes: rec?.closes ?? [],
    work: workOf(rec?.work),
  };
  if (!session) return view;
  const hold = offholdPath(session, { tmp });
  try {
    fs.lstatSync(hold);
  } catch {
    return view;
  }
  return { ...view, off: true, everOff: true, durableFail: true, spans: mergeSpans(view.spans, offholdSpans(hold)) };
}

/** The session this one continues: its record's lineage, else its own id. */
export function lineageOf(sessionId, { env = process.env } = {}) {
  const got = sessionId ? readDurable(durablePath("sessions", sessionId, { env })) : { state: "missing" };
  return (got.state === "ok" && got.value.lineage) || String(sessionId ?? "").toLowerCase();
}

/** The session id a transcript row names (Claude Code's `sessionId`, Codex's
 *  `session_meta` row), lowercased; "" for none. */
function rowSession(line) {
  try {
    const row = JSON.parse(line);
    const id = row?.type === "session_meta" ? row.payload?.id : row?.sessionId;
    return typeof id === "string" ? id.toLowerCase() : "";
  } catch {
    return "";
  }
}

/** The session a transcript was copied from: the first session id that is
 *  not `ownId` in its rows, lowercased; "" for none or for a transcript that
 *  cannot be opened (a new session has none yet), and null when a read fails
 *  or the file fills FORK_READ_MAX_BYTES before a row names another session.
 *  Each row is read whole: Claude Code writes a row's `sessionId` after its
 *  message, and a Codex fork writes its own `session_meta` before the copied
 *  one, both holding the checkout's instructions. */
export function forkParent(transcriptPath, ownId) {
  if (!transcriptPath) return "";
  const own = String(ownId ?? "").toLowerCase();
  const other = (parts) => {
    const id = rowSession(Buffer.concat(parts).toString("utf8"));
    return id !== own ? id : "";
  };
  let fd;
  try {
    fd = fs.openSync(transcriptPath, "r");
  } catch {
    return "";
  }
  try {
    let row = [];
    for (let at = 0; at < FORK_READ_MAX_BYTES; ) {
      const buf = Buffer.alloc(FORK_CHUNK_BYTES);
      const n = fs.readSync(fd, buf, 0, FORK_CHUNK_BYTES, at);
      at += n;
      let rest = buf.subarray(0, n);
      for (let nl = rest.indexOf(10); nl >= 0; nl = rest.indexOf(10)) {
        const id = other([...row, rest.subarray(0, nl)]);
        if (id) return id;
        row = [];
        rest = rest.subarray(nl + 1);
      }
      row.push(rest);
      if (n < FORK_CHUNK_BYTES) return other(row);
    }
    return null;
  } catch {
    return null;
  } finally {
    fs.closeSync(fd);
  }
}

/** Hold `payload`'s session off for this temp directory's life: the offhold
 *  file with `spans`, written whole (`writeDurable`). Its transcript is named
 *  only when the file exists now, so the stale sweep never removes the hold
 *  of a session whose host has not written its transcript yet. False when it
 *  could not be written. */
export function writeOffhold(payload, now, spans = [[now, null]]) {
  const sid = String(payload?.session_id ?? "");
  const tp = String(payload?.transcript_path || "");
  const transcript = tp && fs.existsSync(tp) ? tp : "";
  return writeDurable(offholdPath(sid), { v: 1, session: sid, transcript, spans, at_ms: now });
}

/**
 * SessionStart: the session's record by the lineage rules (first match):
 *   1. a readable record stands;
 *   2. an unreadable one (or root) is off and never written;
 *   3. a fork of a session with a readable record takes its lineage, its
 *      spans (open ends clipped to now), its copied-history bound and its
 *      workstream, and is off from now when that session is;
 *   4. a fork of an unknown session never sends its copied history, and is
 *      off from now when that session reads off; a transcript whose read
 *      fails, or that fills what `forkParent` reads before a row names
 *      another session, is taken for one;
 *   5. a `/clear` of a session that is off stays off (`priorHost` names it);
 *   6. otherwise a fresh record.
 * A new record that must keep spans, off or a copied-history bound but
 * cannot be written holds the whole session off through an offhold file;
 * `startWriteLost` says that failed too, and the session then reads on.
 * `forked` says this start made a fork's record (rules 3 and 4: one that
 * names its parent or bounds its copied history): a session new to this
 * machine, though Claude Code starts `--fork-session` as a resume.
 * A record this start creates keeps `mainRoot` as `main_root` (the start
 * hook's `recordRoot`); a readable record keeps what it holds.
 */
export function startSession(
  payload,
  { now = Date.now(), priorHost = "", client = "", env = process.env, mainRoot = "" } = {},
) {
  const sid = String(payload?.session_id ?? "");
  const file = durablePath("sessions", sid, { env });
  const got = durableRootState({ env }) === "unreadable" ? { state: "unreadable" } : readDurable(file);
  if (!sid || got.state === "unreadable") return { ...sessionView(sid, { env }), startWriteLost: false, forked: false };
  const rec =
    got.state === "ok"
      ? got.value
      : { ...startRecord(payload, { now, priorHost, client, env }), main_root: String(mainRoot) };
  const kept = writeDurable(file, rec);
  const mustKeep = got.state === "missing" && (rec.off || rec.spans.length > 0 || rec.inherited_before_ms > 0);
  const held = kept || !mustKeep || writeOffhold(payload, now, [[0, null]]);
  const forked = got.state === "missing" && (Boolean(rec.parent) || rec.inherited_before_ms > 0);
  return { ...sessionView(sid, { env }), startWriteLost: !held, forked };
}

/** Rules 3-6 for a session with no record. */
function startRecord(payload, { now, priorHost, client, env }) {
  const rec = newRecord(payload, now, client);
  const own = rec.lineage;
  const parent = forkParent(String(payload.transcript_path || ""), own);
  if (parent !== "" || payload.source === "fork") {
    const pv = parent ? sessionView(parent, { env }) : null;
    const readable =
      Boolean(pv) && !pv.unreadable && readDurable(durablePath("sessions", parent, { env })).state === "ok";
    const spans = capSpans([...(pv?.spans ?? []).map(([s, e]) => [s, e ?? now]), ...(pv?.off ? [[now, null]] : [])]);
    return {
      ...rec,
      parent: parent ?? "",
      off: Boolean(pv?.off),
      ever_off: spans.length > 0,
      spans,
      lineage: readable ? pv.lineage : own,
      inherited_before_ms: readable ? pv.inheritedBeforeMs : now,
      work: readable ? pv.work : null,
    };
  }
  const prior = String(priorHost || "").toLowerCase();
  if (payload.source === "clear" && prior && prior !== own && sessionView(prior, { env }).off) {
    return { ...rec, off: true, ever_off: true, spans: [[now, null]], carried: "clear" };
  }
  return rec;
}
