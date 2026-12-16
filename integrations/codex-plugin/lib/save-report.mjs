// The save report channel: a per-session notices file that hand-offs and
// their flushers append events to, and the fold that turns those events into
// the lines a later prompt delivers about a save.
//
// The file (`loom-notices-<hash>.jsonl`, mode 0600) holds one JSON object per
// line, `e` naming it:
//   sent    {id, trigger, n, at, exit_at?}  a hand-off that dispatched; exit_at, the
//                                           latest its flusher runs, only for a save
//   queued  {id, queue_id, at}              a deferred reply (runFlushJob)
//   done    {id, n, proposed, titles, keys, at}  what a save kept (runReport)
//   failed  {id, reason, denied?, at}       a save the server refused (denied: a 401
//                                           or 403) or was never reached
//   unknown {id, at}                        a save whose outcome could not be learned
//   brief   {id, key, text, at}             a workstream the session now continues: its
//                                           brief for the agent (lib/switch-actions.mjs)
//   told    {id, what, at}                  a line was delivered: "pending" or "final";
//                                           a brief is also told when the session leaves
//                                           its workstream first (forgetBriefs)
// Each line stays under NOTICE_LINE_MAX, so concurrent O_APPEND writes from a
// hook and a flusher do not interleave. SessionEnd removes the file and the
// day-old sweep removes one a session left behind.
//
// The durable session record is not used for this: it has no lock, and a
// flusher writing there could drop an off-record span written at the same time.

import { readPrivateFile, sessionStatePath, writePrivateFile } from "./tmp-state.mjs";

/** How long a save's flusher polls for what the save kept. */
export const SAVE_POLL_MS = 600_000;
/** The bound of each report poll's request. */
export const REPORT_REQUEST_MS = 15_000;
/** How often a deferred save's batch status is asked. */
export const STATUS_POLL_MS = 15_000;
/** How often a save whose outcome is unknown lists its rows. */
export const LIST_POLL_MS = 30_000;
/** How long past its flusher's exit a save with no outcome waits before it reads unconfirmed. */
export const UNCONFIRMED_GRACE_MS = 60_000;
/** The most UTF-8 bytes one notices line holds, its newline included. */
export const NOTICE_LINE_MAX = 4_000;

/** The most queue ids one memory.extraction_status_mine takes. */
export const QUEUE_IDS_MAX = 20;
/** How far back a save looks for this session's deferred windows it must not overtake. */
export const ORDER_WINDOW_MS = 1_800_000;

const TITLES_MAX = 3;
const KEYS_MAX = 20;
const TITLE_CHARS = 60;

/** The latest a save's flusher runs, from its start, under request bound
 *  `bound`: the post, the polling, then the last poll's own request. */
export function reportExitMs(bound) {
  return bound + SAVE_POLL_MS + REPORT_REQUEST_MS;
}

/** This session's notices file. */
export function noticesPath(sid, { tmp } = {}) {
  return sessionStatePath("notices", sid, { ext: ".jsonl", tmp });
}

/** The UTF-8 bytes `event` takes as a notices line, its newline included. */
export function noticeBytes(event) {
  return Buffer.byteLength(JSON.stringify(event)) + 1;
}

/** `event` cut to fit NOTICE_LINE_MAX, or null. A `done` event loses keys
 *  first, since they are the agent's, then titles, from the last. */
function fitted(event) {
  if (noticeBytes(event) <= NOTICE_LINE_MAX) return event;
  if (event.e !== "done") return null;
  const cut = { ...event, keys: [...(event.keys ?? [])], titles: [...(event.titles ?? [])] };
  while (noticeBytes(cut) > NOTICE_LINE_MAX && (cut.keys.length || cut.titles.length)) {
    if (cut.keys.length) cut.keys.pop();
    else cut.titles.pop();
  }
  return noticeBytes(cut) <= NOTICE_LINE_MAX ? cut : null;
}

/** Append `event` as one line of the notices file `file`; never throws. */
export function appendNotice(file, event) {
  try {
    const line = fitted(event);
    if (line) writePrivateFile(file, `${JSON.stringify(line)}\n`, { append: true });
  } catch {
    // A report that cannot be written reads as unconfirmed once its save is old enough.
  }
}

/** The events of this session's notices file, each line parsed; a torn or foreign line is skipped. */
export function readNotices(sid, { tmp } = {}) {
  return readNoticeFile(noticesPath(sid, { tmp }));
}

/** The events of the notices file `file`, as readNotices reads them. */
export function readNoticeFile(file) {
  let text = "";
  try {
    text = readPrivateFile(file);
  } catch {
    return [];
  }
  const events = [];
  for (const line of text.split("\n")) {
    try {
      const ev = JSON.parse(line);
      if (typeof ev?.e === "string" && typeof ev.id === "string") events.push(ev);
    } catch {
      // A torn line: its save's age rule reports it unconfirmed.
    }
  }
  return events;
}

/** The distinct queue ids of this session's deferred hand-offs since `since`, newest first, at most 20. */
export function queuedSince(events, since) {
  const ids = new Set();
  for (let i = events.length - 1; i >= 0 && ids.size < QUEUE_IDS_MAX; i--) {
    const ev = events[i];
    if (ev.e === "queued" && ev.at >= since && typeof ev.queue_id === "string" && ev.queue_id) ids.add(ev.queue_id);
  }
  return [...ids];
}

/** A list entry's title: its value (its JSON when not a string, its key when
 *  withheld), first line, cut to 60 characters with "…" when cut; and where it
 *  applies when that is one session or one branch. */
function titleOf(entry) {
  const v = entry?.value;
  const text = typeof v === "string" ? v : v == null ? String(entry?.memory_key ?? "") : JSON.stringify(v);
  const chars = [...text.split("\n", 1)[0]];
  const scope = entry?.fact_scope === "session" || entry?.fact_scope === "branch" ? entry.fact_scope : "";
  return { t: chars.length > TITLE_CHARS ? `${chars.slice(0, TITLE_CHARS).join("")}…` : chars.join(""), scope };
}

/** A done event's fields for the memory.list `entries` of a save's rows:
 *  the rows kept and those held for review (`status: "proposed"`), and the
 *  first kept rows' titles and keys. */
export function keptOf(entries) {
  const kept = entries.filter((e) => e?.status !== "proposed");
  return {
    n: kept.length,
    proposed: entries.length - kept.length,
    titles: kept.slice(0, TITLES_MAX).map(titleOf),
    keys: kept.slice(0, KEYS_MAX).map((e) => String(e?.memory_key ?? "")),
  };
}

const scopeWords = (scope) =>
  scope === "session" ? " (this session only)" : scope === "branch" ? " (this branch only)" : "";

/** Up to 3 titles joined by " · ", each with its scope words, and how many of `n` are not shown. */
function titleList(titles, n) {
  const shown = titles.slice(0, TITLES_MAX);
  const list = shown.map((t) => t.t + scopeWords(t.scope)).join(" · ");
  return n > shown.length ? `${list} (${n - shown.length} more)` : list;
}

/** What one save kept. */
export function keptLine(done) {
  const titles = titleList(done.titles, done.n);
  return done.n === 1
    ? `Loom kept 1 memory from your save: ${titles}.`
    : `Loom kept ${done.n} memories from your save: ${titles}.`;
}

/** The rows one save left for the person's review. */
function reviewLine(n) {
  return n === 1
    ? `Loom: 1 memory from your save waits for your review; other sessions see it once you keep it. Say "review Loom memories".`
    : `Loom: ${n} memories from your save wait for your review; other sessions see them once you keep them. Say "review Loom memories".`;
}

/** The rows `k` saves left for the person's review. */
function reviewSeveralLine(n, k) {
  return n === 1
    ? `Loom: 1 memory from your last ${k} saves waits for your review; other sessions see it once you keep it. Say "review Loom memories".`
    : `Loom: ${n} memories from your last ${k} saves wait for your review; other sessions see them once you keep them. Say "review Loom memories".`;
}

const NONE_LINE = "Loom: nothing new to keep from your save.";
const PENDING_LINE = "Loom: your save is still being processed; the result comes with a later prompt.";
const UNCONFIRMED_LINE =
  'Loom could not confirm what your save kept. Search for it, or type loom: save "<sentence>" to keep the key point as written.';
export const failedLine = (reason) =>
  `Loom: the save failed (${reason}). Loom tries those turns again at this session's next capture; type loom: save to retry now.`;
// A 401 or 403 fails again, so no retry is promised.
const deniedLine = (reason) => `Loom: the save failed (${reason}); this token cannot save here, so nothing was kept.`;

/** The sentences for the saves whose outcome is `done`, and the keys they kept. */
function doneSentences(done) {
  if (done.length === 1) {
    const [d] = done;
    const sentences = [];
    if (d.n) sentences.push(keptLine(d));
    if (d.proposed) sentences.push(reviewLine(d.proposed));
    if (!d.n && !d.proposed) sentences.push(NONE_LINE);
    return { sentences, keys: d.keys.slice(0, KEYS_MAX) };
  }
  const kept = done.reduce((n, d) => n + d.n, 0);
  const proposed = done.reduce((n, d) => n + d.proposed, 0);
  const titles = titleList(
    done.filter((d) => d.n).flatMap((d) => d.titles),
    kept,
  );
  const parts = [
    kept ? `kept ${kept} ${kept === 1 ? "memory" : "memories"}: ${titles}` : "",
    done.some((d) => !d.n && !d.proposed) ? "nothing new to keep" : "",
  ].filter(Boolean);
  // Two saves held by review alone say so once, with no empty sentence before it.
  const sentences = parts.length ? [`Loom, from your last ${done.length} saves: ${parts.join("; ")}.`] : [];
  if (proposed) sentences.push(reviewSeveralLine(proposed, done.length));
  return { sentences, keys: [...new Set(done.flatMap((d) => d.keys))].slice(0, KEYS_MAX) };
}

/** A done event's counts and lists, with a malformed field read as empty. */
const doneOf = (ev) => ({
  n: Math.max(0, Number(ev.n) || 0),
  proposed: Math.max(0, Number(ev.proposed) || 0),
  titles: Array.isArray(ev.titles) ? ev.titles : [],
  keys: Array.isArray(ev.keys) ? ev.keys : [],
});

/**
 * What is due at `now` given the notices `events`, leaving out the save ids
 * in `skip` (the save the same prompt started, which gets no line and no
 * `told` until a later prompt). Pure: never writes.
 * Per save, oldest first: an outcome not yet told final is due once; an
 * `unknown`, no outcome past its flusher's exit plus UNCONFIRMED_GRACE_MS, or
 * no outcome and no `queued` while a later hand-off was sent reads
 * unconfirmed; otherwise it is pending, said once.
 * One failed line per prompt: only the oldest due failed save is named, yet
 * every due failed save is told final, so a later refusal due at the same
 * prompt is never reported.
 * `briefs` holds the text of the newest workstream brief not yet told, for the
 * agent; an older one is told with it unshown, since the session has moved on
 * from that workstream. Off the record (`agentKeys` false) the agent gets no
 * keys and no brief, and a brief waits for a prompt on the record.
 * @returns {{person: string, agent: string, briefs: string[], told: object[]}}
 */
export function dueNotices(events, now, { agentKeys = true, skip = new Set() } = {}) {
  const saves = new Map();
  const sentAts = [];
  const briefs = [];
  for (const ev of events) {
    if (ev.e === "brief") {
      briefs.push(ev);
      continue;
    }
    if (!saves.has(ev.id)) saves.set(ev.id, { sent: null, queued: false, outcome: null, told: new Set() });
    const s = saves.get(ev.id);
    if (ev.e === "sent") {
      s.sent = ev;
      sentAts.push(ev.at);
    } else if (ev.e === "queued") s.queued = true;
    else if (ev.e === "done" || ev.e === "failed" || ev.e === "unknown") s.outcome = ev;
    else if (ev.e === "told") s.told.add(ev.what);
  }
  const due = [];
  const order = [...saves].filter(([, s]) => s.sent?.trigger === "save").sort(([, a], [, b]) => a.sent.at - b.sent.at);
  for (const [id, { sent, queued, outcome, told }] of order) {
    if (skip.has(id) || told.has("final")) continue;
    if (outcome?.e === "done" || outcome?.e === "failed") {
      due.push({ id, kind: outcome.e, outcome });
      continue;
    }
    // A queued save has an answer: only its age ends its wait.
    const later = !queued && sentAts.some((at) => at > sent.at);
    if (outcome?.e === "unknown" || later || now > sent.exit_at + UNCONFIRMED_GRACE_MS) {
      due.push({ id, kind: "unconfirmed" });
    } else if (!told.has("pending")) due.push({ id, kind: "pending" });
  }
  const { sentences, keys } = doneSentences(due.filter((d) => d.kind === "done").map((d) => doneOf(d.outcome)));
  const failed = due.find((d) => d.kind === "failed")?.outcome;
  if (failed) sentences.push(failed.denied ? deniedLine(failed.reason) : failedLine(failed.reason));
  if (due.some((d) => d.kind === "unconfirmed")) sentences.push(UNCONFIRMED_LINE);
  if (due.some((d) => d.kind === "pending")) sentences.push(PENDING_LINE);
  const person = sentences.join(" ");
  const agent = person && agentKeys ? person + (keys.length ? ` Memory keys: ${keys.join(", ")}.` : "") : "";
  const told = due.map((d) => ({ e: "told", id: d.id, what: d.kind === "pending" ? "pending" : "final", at: now }));
  // A brief's `told` events are grouped under its id with the saves'.
  const owed = agentKeys ? briefs.filter((b) => typeof b.text === "string" && !saves.get(b.id)?.told.size) : [];
  for (const b of owed) told.push({ e: "told", id: b.id, what: "final", at: now });
  return { person, agent, briefs: owed.slice(-1).map((b) => b.text), told };
}

/** dueNotices on this session's file, then a `told` event for each save and brief told. */
export function takeNotices(sid, now = Date.now(), { agentKeys = true, skip, tmp } = {}) {
  const due = dueNotices(readNotices(sid, { tmp }), now, { agentKeys, skip });
  const file = noticesPath(sid, { tmp });
  for (const ev of due.told) appendNotice(file, ev);
  return due;
}

/** A `told` event for each workstream brief of this session not yet told:
 *  the binding moved, so the session has left that workstream. */
export function forgetBriefs(sid, now = Date.now(), { tmp } = {}) {
  const events = readNotices(sid, { tmp });
  const told = new Set(events.filter((ev) => ev.e === "told").map((ev) => ev.id));
  const file = noticesPath(sid, { tmp });
  for (const ev of events) {
    if (ev.e === "brief" && !told.has(ev.id)) appendNotice(file, { e: "told", id: ev.id, what: "final", at: now });
  }
}

// A line of several lines (the workstream list) takes the next on a line of its own.
const joined = (a, b) => [a, b].filter(Boolean).join(a.includes("\n") ? "\n" : " ");

/**
 * A prompt's answer `lines` ({person, agent, startedId?}) followed by what this
 * session's earlier saves kept that is due now, leaving out the save
 * `startedId` names, whose line comes at a later prompt, and the workstream
 * brief due for the agent (`briefs`). Where the agent never
 * reads the person's line (`personToAgent`: Claude Code shows it to the person
 * alone), the agent gets it for each part with no agent line of its own. Call
 * it only for a prompt that reaches the model: what it returns is told.
 */
export function withDueNotices(sid, lines, { agentKeys = true, personToAgent = false, now = Date.now(), tmp } = {}) {
  const due = takeNotices(sid, now, { agentKeys, skip: new Set([lines.startedId].filter(Boolean)), tmp });
  const agentOf = (part) => part.agent || (personToAgent ? part.person : "");
  return {
    person: joined(lines.person, due.person),
    agent: joined(agentOf(lines), agentOf(due)),
    briefs: due.briefs,
  };
}
