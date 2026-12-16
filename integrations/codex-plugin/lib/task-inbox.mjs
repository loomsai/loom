// Pure helpers for the session-start task inbox line and question notice
// (the wake-up layer; unit-tested, no I/O).
//
// The task inbox plane is pull-based: an agent learns about work by calling
// task.pull, and nothing pushes a task into a session. This is the cheapest
// wake-up hint the plugin can give — ONE line of additionalContext at
// SessionStart when the caller's namespace owns inboxes with tasks waiting,
// naming the counts, the inbox, the oldest item's age and the op to call.
// The same counts tell the person, never the agent, how many questions
// agents asked them wait in the namespace's question inboxes: a question is
// the person's to answer, so the agent's line leaves those inboxes out.
// Counts come from one `task.counts` call, cached for a minute per scope and
// token so two sessions opened together make one request. Silent on everything else:
// no token, an op the deployment does not serve (404), a token without the read (403), a slow
// server, an empty board.

import { msOf } from "./run-intent.mjs";

export const CACHE_TTL_MS = 60 * 1000;
const WAITING = ["triage", "todo"];
/** A question inbox (`questions-<namespace>`): its tasks wait on a person. */
export const QUESTION_INBOX = /^questions-/;

/** Body for task.counts: the caller's own scope; the server filters the
 *  inboxes whose owner namespace is this one. */
export function countsBody(scope) {
  return { org: scope.org, namespace: scope.namespace, agent: scope.agent || "-" };
}

/** Roll the per-(inbox, status) rows up to what the line needs: how many
 *  wait in triage and todo, which inbox holds most of them, how many inboxes
 *  hold any, and the oldest waiting item's age in ms (null when unknown). */
export function summarizeCounts(result, now = Date.now()) {
  const rows = result && Array.isArray(result.counts) ? result.counts : [];
  const perInbox = new Map();
  let triage = 0;
  let todo = 0;
  let oldestMs = null;
  for (const r of rows) {
    if (!r || !WAITING.includes(String(r.status))) continue;
    const inbox = String(r.inbox || "");
    if (QUESTION_INBOX.test(inbox)) continue;
    const n = Number(r.n) || 0;
    if (n <= 0) continue;
    if (r.status === "triage") triage += n;
    else todo += n;
    perInbox.set(inbox, (perInbox.get(inbox) || 0) + n);
    const t = msOf(r.oldest);
    if (Number.isFinite(t)) {
      const age = Math.max(0, now - t);
      oldestMs = oldestMs === null ? age : Math.max(oldestMs, age);
    }
  }
  return { triage, todo, inbox: busiest(perInbox), inboxes: perInbox.size, oldestMs };
}

/** The inbox of a per-inbox count holding most, the first by name on a tie; "" for none. */
function busiest(perInbox) {
  const ranked = [...perInbox.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  return ranked.length ? ranked[0][0] : "";
}

/** The questions agents asked the caller's person that wait for an answer: the
 *  blocked rows of question inboxes the server marks `for_me`, which leaves out a
 *  teammate's questions in a shared namespace. A server that marks no row answers
 *  none. How many, the inbox holding most of them and how many inboxes hold any. */
export function questionsWaiting(result) {
  const rows = result && Array.isArray(result.counts) ? result.counts : [];
  const perInbox = new Map();
  let n = 0;
  for (const r of rows) {
    const inbox = String(r?.inbox || "");
    if (r?.status !== "blocked" || r.for_me !== true || !QUESTION_INBOX.test(inbox)) continue;
    const count = Number(r.n) || 0;
    if (count <= 0) continue;
    n += count;
    perInbox.set(inbox, (perInbox.get(inbox) || 0) + count);
  }
  return { n, inbox: busiest(perInbox), inboxes: perInbox.size };
}

/** The person's notice of the questions waiting for them (lib/attention.mjs), or
 *  null for none: shown again a day later, whatever the count. `systemMessage`:
 *  the person reads it from the host, so it names the command too; elsewhere the
 *  agent relays it, and it names only the dashboard. */
export function questionsNotice(q, { systemMessage = false } = {}) {
  if (!q || !(q.n > 0)) return null;
  const others = q.inboxes - 1;
  const where = others > 0 ? `${q.inbox} and ${others} other inbox${others > 1 ? "es" : ""}` : q.inbox;
  const them = q.n === 1 ? "it" : "them";
  return {
    priority: 4,
    key: "agent-questions",
    text:
      `${q.n} agent question${q.n === 1 ? "" : "s"} for you in ${where}: answer ${them} in the Loom dashboard` +
      `${systemMessage ? " or with `loom questions`" : ""}.`,
  };
}

/** "40 min" / "3 h" / "2 d"; "" when unknown. */
export function formatAge(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(Number(ms))) return "";
  const min = Math.round(Number(ms) / 60000);
  if (min < 60) return `${Math.max(1, min)} min`;
  const h = Math.round(min / 60);
  if (h < 48) return `${h} h`;
  return `${Math.round(h / 24)} d`;
}

/** The one line, or "" when nothing waits. */
export function renderTaskLine(summary) {
  if (!summary || summary.triage + summary.todo <= 0) return "";
  const parts = [];
  if (summary.triage > 0) parts.push(`${summary.triage} in triage`);
  if (summary.todo > 0) parts.push(`${summary.todo} to do`);
  const where = summary.inboxes > 1 ? `${summary.inbox} +${summary.inboxes - 1} more` : summary.inbox;
  const age = formatAge(summary.oldestMs);
  return (
    `Loom task inbox: ${parts.join(", ")} in ${where || "?"}` +
    `${age ? ` (oldest ${age})` : ""} — pull with the loom \`tasks\` toolset (task.pull)`
  );
}

/** The cached `{ ts, line, questions }` entry is reusable while younger than the TTL. */
export function cacheIsFresh(cache, now = Date.now()) {
  return Boolean(
    cache &&
      typeof cache.line === "string" &&
      cache.questions &&
      typeof cache.questions === "object" &&
      now - Number(cache.ts || 0) < CACHE_TTL_MS,
  );
}
