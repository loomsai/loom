// Loom's link and kind suggestions in a coding session: the count a Stop
// offers a review with, and the words the review list prints them in.
//
// The count is one `memory.suggestions {count_only, mine, since}`, asked by the
// prompt hook's detached copy (loom-namespace-health) at the session's first
// prompt, then at most every 10 minutes and only once a hand-off is 2 minutes
// old, so the suggestion pass of that capture has had time to run. An ask
// that got no answer is asked again 10 minutes on, hand-off or not. A wiring
// that starts the hook at Stop only (Codex) asks at Stop: at the first one,
// and 10 minutes after an ask that got no answer. So does a Stop that finds an
// ask that died. `since` is the person's last list in this namespace that read
// the suggestions: what they saw is not offered again. The session's state
// ("suggest"):
//   {asked_at}                     an ask is at work, or died
//   {asked_at, read_at, waiting}   its answer
//   {asked_at, failed_at}          it ended with no answer: the last answer,
//                                  if any, stands until the next ask
//   {..., unsupported: true}       the server does not serve suggestions to
//                                  this token: no more asks this session

import { entryKey, readEntry } from "./capture-review.mjs";
import { postBoundedResult, requestTimeoutMs } from "./loom-client.mjs";
import { handedOffAt } from "./session-handoff.mjs";
import { readSessionState, writeSessionState } from "./tmp-state.mjs";

export const SUGGEST_STATE = "suggest";
export const COUNT_EVERY_MS = 10 * 60 * 1000;
export const AFTER_HANDOFF_MS = 2 * 60 * 1000;
const CONSUMER = "link-suggestions-stop";

export const readSuggestState = (sessionId) => readSessionState(SUGGEST_STATE, sessionId);

/** Merge `patch` into the session's state. */
export const writeSuggestState = (sessionId, patch) =>
  writeSessionState(SUGGEST_STATE, sessionId, { ...readSuggestState(sessionId), ...patch });

/** Whether the last ask ended with no answer. */
const unanswered = (state) => state.failed_at >= state.asked_at;

/** Whether this prompt's detached copy should read the count: no ask this
 *  session; or, with the last ask at least 10 minutes old, that ask got no
 *  answer or a hand-off is at least 2 minutes old. The last ask, not the last
 *  read: a server that does not answer is asked at most every 10 minutes too. */
export function countDue(state, handedOff, now = Date.now()) {
  if (!state.asked_at) return true;
  if (state.unsupported || now - state.asked_at < COUNT_EVERY_MS) return false;
  return unanswered(state) || (Boolean(handedOff) && now - handedOff >= AFTER_HANDOFF_MS);
}

/** One `memory.suggestions` count of the person's own suggestions made since
 *  `since` (epoch ms; none: all). {waiting, read_at}; {waiting: 0, read_at,
 *  unsupported: true} on a 404 or 403; null on no answer. */
export async function readCount({ scope, token, serverUrl, since, post = postBoundedResult, now = Date.now() }) {
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    count_only: true,
    mine: true,
    ...(since ? { since: new Date(since).toISOString() } : {}),
    consumer: CONSUMER,
  };
  const res = await post("memory.suggestions", body, { token, serverUrl });
  if (res.status === 404 || res.status === 403) return { waiting: 0, read_at: now, unsupported: true };
  const answered = res.status >= 200 && res.status < 300 && res.body && typeof res.body === "object";
  return answered ? { waiting: Number(res.body.total) || 0, read_at: now } : null;
}

/** Stamp the ask, then look the checkout up (`scopeOf()` runs git), read the
 *  count and keep how the ask ended: its answer, or `failed_at` when there was
 *  none, so a Stop does not take it for an ask whose copy died. */
async function askCount({ sessionId, scopeOf, token, serverUrl, post, now }) {
  writeSuggestState(sessionId, { asked_at: now });
  const scope = scopeOf();
  let read = null;
  if (scope && scope.namespace) {
    const since = readEntry(entryKey(serverUrl, scope.org, scope.namespace)).suggestions_listed_at;
    read = await readCount({ scope, token, serverUrl, since, post, now });
  }
  writeSuggestState(sessionId, read || { failed_at: now });
  return read;
}

/** At a prompt (the detached copy): read the count when `countDue` says so. */
export async function countIfDue({ sessionId, scopeOf, token, serverUrl, post, now = Date.now() }) {
  if (countDue(readSuggestState(sessionId), handedOffAt(sessionId), now)) {
    await askCount({ sessionId, scopeOf, token, serverUrl, post, now });
  }
}

/** The count for this Stop, {waiting, read_at}: a read made here when no ask
 *  was ever stamped (a wiring with no prompt copy), when the last ask is older
 *  than `overdueMs` and never ended (its copy died), or when it got no answer
 *  at least 10 minutes ago, as `countDue` asks again at a prompt; else, or
 *  when that read gets no answer, the last answer stored. Twice the request
 *  bound: a live copy stamps its ask, looks the checkout up and then answers
 *  or gives up inside one bound. */
export async function countAtStop({
  sessionId,
  scopeOf,
  token,
  serverUrl,
  post,
  now = Date.now(),
  overdueMs = 2 * requestTimeoutMs(),
}) {
  const state = readSuggestState(sessionId);
  const age = now - (state.asked_at || 0);
  const ended = Math.max(state.read_at || 0, state.failed_at || 0) >= state.asked_at;
  const ask = !state.asked_at || (ended ? unanswered(state) && age >= COUNT_EVERY_MS : age > overdueMs);
  const read = ask && (await askCount({ sessionId, scopeOf, token, serverUrl, post, now }));
  return read || { waiting: Number(state.waiting) || 0, read_at: state.read_at || 0 };
}

// --- words --------------------------------------------------------------------------

/** A link's relation as the chain read says it (server/memory/domain/chain_text.py). */
export const RELATION_WORDS = {
  depends_on: "rests on",
  derived_from: "comes from",
  supports: "supports",
  refutes: "refutes",
  tests: "tests",
  supersedes: "replaces",
};

/** A set-aside reason's words (server/memory/domain/record_kinds.py); `other`
 *  prints none, since its words are a member's note. */
export const REASON_WORDS = {
  priority: "priorities changed",
  constraint: "a constraint",
  scope: "out of scope",
  premise: "a premise changed",
};

/** The list's line for a `paused_reason`; any other value reads "Suggestions are paused." */
export const PAUSED_LINES = {
  cost_cap:
    "Suggestions are paused: this namespace's spend over the last 24 hours, by suggestions or other work, " +
    "has reached the limit for suggestions. They resume as that spend ages out; a namespace admin can raise " +
    "daily_cost_cap_usd.",
  off: "Suggestions are off here, for this namespace or for this deployment.",
};

/** The target's state on an item line: "(hypothesis, refuted)", else
 *  "(set aside: <words>)" or "(set aside)", else "". Refuted wins: a refuted
 *  premise is the stronger warning to whoever accepts. */
export function targetState(s) {
  if (s.target_status === "refuted") return "(hypothesis, refuted)";
  if (!s.target_set_aside) return "";
  const words = REASON_WORDS[s.target_set_aside];
  return words ? `(set aside: ${words})` : "(set aside)";
}
