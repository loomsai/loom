// Capture review: memories Loom learns from the developer's sessions wait for
// their OK in a namespace that is theirs alone, instead of being used at once.
//
// The switch is the developer's: LOOM_CAPTURE_REVIEW, then `capture_review` in
// ~/.loom/config.json (what "hold Loom memories" and "stop holding Loom
// memories" write), then the Claude Code plugin option. With it on:
//   - each session capture sends `proposed` (`captureFields`), and the server
//     holds it where the namespace is the token's own and serves it elsewhere;
//   - SessionStart counts what waits and adds one "needs attention" line, never
//     a question (`captureReviewItems`, `attentionItem`);
//   - a Stop sends at most one line a session that ends with a trigger phrase
//     (`stopLine`, `atBoundary`): the offer of a review, the line that offers
//     the switch (X2), or the one that offers to stop holding. The offer also
//     names Loom's suggestions (lib/link-suggestions.mjs), which it makes
//     whether review is on or off, in any namespace;
//   - bin/loom-memories-waiting.mjs lists, applies, undoes and switches.
//
// Durable markers live in ~/.loom/capture-review.json, one entry per
// server|org|namespace (`readEntry`, `updateEntry`): ~/.loom is never swept,
// unlike $TMPDIR, whose day-old files the session start removes. The session's
// own counts live in its tmp state ("capreview"). Every time below is epoch
// milliseconds: never `| 0` one, which keeps 32 bits.

import { homedir } from "node:os";
import { join } from "node:path";
import { countLabel, gapLine } from "./attention.mjs";
import {
  agentMode,
  envSwitch,
  git,
  loomConfig,
  planeEnabled,
  postBounded,
  readConfigFile,
  tokenId,
  writePrivateFile,
} from "./loom-client.mjs";
import { lastAssistantText } from "./run-hook.mjs";
import { readJsonFile, sessionStatePath, writeJsonFile } from "./tmp-state.mjs";
import { parseLines, readTail } from "./transcript.mjs";

export const OWN_TTL_MS = 24 * 3600 * 1000;
const DAY_MS = 86400 * 1000;
const MONTH_MS = 30 * DAY_MS;
const STOP_HOLDING_WINDOW_MS = 21 * DAY_MS;
const BOUNDARY_TURNS = 10;
const NAMESPACE_SHOWN = 56; // a primer line names the namespace to this many characters
export const KEYS = { waiting: "capture-review:waiting", gap: "capture-review:gap:" };
export const PHRASE = {
  review: "review Loom memories",
  hold: "hold Loom memories",
  stop: "stop holding Loom memories",
};

/** ~/.loom/capture-review.json, read at call time so a test's HOME applies. */
export const reviewFile = () => join(homedir(), ".loom", "capture-review.json");

// --- the switch ---------------------------------------------------------------

/** Whether review is on, and which switch says so: LOOM_CAPTURE_REVIEW, then
 *  `capture_review` in ~/.loom/config.json, then the plugin option. */
export function captureReviewSource(env = process.env, config = loomConfig()) {
  const fromEnv = envSwitch("LOOM_CAPTURE_REVIEW", null, env);
  if (fromEnv !== null) return { on: fromEnv, source: "LOOM_CAPTURE_REVIEW" };
  if (typeof config.capture_review === "boolean") return { on: config.capture_review, source: "~/.loom/config.json" };
  const option = envSwitch("CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW", null, env);
  return option === null ? { on: false, source: "default" } : { on: option, source: "plugin option" };
}

export const captureReviewOn = (env = process.env, config = loomConfig()) => captureReviewSource(env, config).on;

/** Held memories still to show and offer: review on, or turned off while some
 *  waited (`waiting_at_off`) and session capture runs, since only a capture
 *  batch expires them. */
export const reviewing = (on, entry, env = process.env) =>
  on || ((entry.waiting_at_off || 0) > 0 && envSwitch("LOOM_SESSION_MEMORY", true, env));

/** `off` ran on this machine after this namespace last counted for it, and
 *  review is still off: count here once, then write `offPatch`. Pass the
 *  config `on` was read from, so the switch and its time come from one read. */
export const offUnseen = (on, entry, config = loomConfig()) =>
  !on && (Number(config.capture_review_off_at) || 0) > (entry.off_checked_at || 0);

/** The entry update after a count for `off`: what waits, when `off` ran, when this counted. */
export const offPatch = (n, offAt, now) => ({ waiting_at_off: n, off_at: offAt, off_checked_at: now });

// --- the durable file ---------------------------------------------------------

export const entryKey = (serverUrl, org, namespace) => `${serverUrl}|${org}|${namespace}`;

export function readEntry(key, file = reviewFile()) {
  const entry = readConfigFile(file)[key];
  return entry && typeof entry === "object" ? entry : {};
}

/** Merge `patch` into the entry at `key`. Two sessions writing at once: the
 *  last write wins, which costs at most one repeated line or call. False when
 *  the file cannot be written; never throws. */
export function updateEntry(key, patch, file = reviewFile()) {
  try {
    const all = readConfigFile(file);
    all[key] = { ...(all[key] || {}), ...patch };
    writePrivateFile(file, `${JSON.stringify(all, null, 2)}\n`);
    return true;
  } catch {
    return false;
  }
}

/** Another namespace this machine once found own, any token (`off`'s last sentence). */
export const otherOwn = (key, file = reviewFile()) =>
  Object.entries(readConfigFile(file)).some(([k, e]) => k !== key && e && e.own === true);

/** The cached `own`: true, false, or null (unknown). Only `namespace.get`'s
 *  answer to this token within a day counts: own is per credential, so after
 *  a token change the next capture holds and SessionStart asks again. */
export const cachedOwn = (entry, digest, now = Date.now()) =>
  Boolean(digest) &&
  typeof entry.own === "boolean" &&
  entry.own_token === digest &&
  now - (entry.own_at || 0) < OWN_TTL_MS
    ? entry.own
    : null;

/** Whether a token acting as the person who made the namespace would find it
 *  own (`namespace.get` `own_with_personal_token`). It picks the gap line's
 *  cause, never a gate. */
export const ownShaped = (body) => Boolean(body) && body.own_with_personal_token === true;

/** The entry fields that cache a found `namespace.get` answer for this token. */
export const ownPatch = (body, digest, now) => ({
  own: body.own,
  own_at: now,
  own_token: digest,
  own_shaped: ownShaped(body),
});

/** A `namespace.get` answer that says whether the namespace is own; anything else is unknown. */
export const foundOwn = (body) => Boolean(body) && body.found === true && typeof body.own === "boolean";

// --- expiry and the capture body ------------------------------------------------

/** The offer an expiry may count (ISO), or null: the latest offer of an
 *  earlier session. With review off and memories left from before `off`, a
 *  session that began after `off` counts its own start, since `off` named
 *  every waiting memory and nothing is held after it. A session that began
 *  before `off_at` never does. The script passes sessionId "" and now. */
export function offeredBefore(entry, { sessionId, startedAt, on }) {
  let at = entry.offer_session && entry.offer_session !== sessionId ? entry.offer_at : entry.prev_offer_at;
  if (!on && (entry.waiting_at_off || 0) > 0 && (entry.off_at || Infinity) < startedAt) {
    at = Math.max(at || 0, startedAt);
  }
  return at ? new Date(at).toISOString() : null;
}

/** The capture body's review fields: `proposed` whenever review is on and the
 *  namespace is not known to be shared for this token, and
 *  `expire_offered_before` once something was offered. The server's own check
 *  decides the rest, so a missed SessionStart count never serves a capture
 *  unreviewed. `startedAt` is the session's start from its state, 0 without
 *  one (then `off` never counts). */
export function captureFields(
  entry,
  { sessionId, startedAt = 0, digest, env = process.env, config = loomConfig(), now = Date.now() },
) {
  const on = captureReviewOn(env, config);
  if (!reviewing(on, entry, env) || cachedOwn(entry, digest, now) === false) return {};
  const before = offeredBefore(entry, { sessionId, startedAt, on });
  const expiry = before ? { expire_offered_before: before } : {};
  return on ? { proposed: true, ...expiry } : expiry;
}

// --- words ------------------------------------------------------------------------

/** A server that serves capture review answers `expiring_3d` and does not ignore `mine`. */
export const supports = (body) =>
  Boolean(body && typeof body === "object" && "expiring_3d" in body && !(body.ignored_args || []).includes("mine"));
export const verb = (n) => (n === 1 ? "is" : "are"); // countLabel's "9+" is plural
/** "<n> memory|memories": countLabel's "9+" in a primer line, the exact count elsewhere. */
export const memories = (n, exact = false) => `${exact ? n : countLabel(n)} ${n === 1 ? "memory" : "memories"}`;
/** "<n> <word>", plural but for 1. */
export const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const nsLabel = (ns) => (ns.length > NAMESPACE_SHOWN ? `${ns.slice(0, NAMESPACE_SHOWN - 1)}…` : ns);

/** The gap line (T4): the token's cause where a token acting as the
 *  namespace's owner would find it own, else a shared namespace. `full`
 *  prints the namespace whole (a script line, not a primer line). */
export function gapText(namespace, shaped, { full = false } = {}) {
  const ns = full ? namespace : nsLabel(namespace);
  return shaped
    ? gapLine("capture review", `this token does not act as ${ns}'s owner`, 'use a "My coding agent" token')
    : gapLine("capture review", `${ns} is shared`, "memories from your sessions there are saved and used as before");
}

/** T13. */
export const UNSUPPORTED = gapLine("capture review", "the server does not support it yet", "upgrade the server");

/** T1 or T2: the agent's primer line. Never asks: the person starts a review. */
function waitingLine(n, expiring) {
  const soon = expiring > 0 ? `; ${countLabel(expiring)} ${verb(expiring)} dropped in 3 days` : "";
  return (
    `${memories(n)} from the user's recent sessions ${verb(n)} waiting for review${soon}. ` +
    `Do not ask now; if the user asks, follow loom-memory "Review".`
  );
}

/** T3: the person's notice. */
function waitingNotice(n, expiring) {
  const soon = expiring > 0 ? ` (${countLabel(expiring)} ${verb(expiring)} dropped in 3 days)` : "";
  return (
    `Loom: ${memories(n)} from your sessions ${verb(n)} waiting for review${soon}. ` +
    `Say "${PHRASE.review}" when you have a minute.`
  );
}

/** A Stop line: the reason that asks the agent to end its reply with `said`. */
const stopReason = (said) =>
  `Before you finish: in your final reply, add one last line: "${said}" Do not ask anything else about it.`;

/** T6: the offer. */
export function offerLine(n, expiring) {
  const soon = expiring > 0 ? ` (${expiring} ${verb(expiring)} dropped in 3 days)` : "";
  return stopReason(
    `Loom has ${memories(n, true)} from your recent sessions waiting for review${soon} — ` +
      `say '${PHRASE.review}' to go through them.`,
  );
}

/** The offer of suggestions alone. */
export function suggestionsLine(n) {
  return stopReason(`Loom has ${count(n, "suggestion")} from your recent sessions. Say "${PHRASE.review}".`);
}

/** The one offer of held memories and suggestions together. */
export function bothLine(held, n) {
  return stopReason(
    `Loom has ${memories(held, true)} and ${count(n, "suggestion")} waiting for your review. Say "${PHRASE.review}".`,
  );
}

/** T7: the switch, offered to a person who corrects what Loom saved. */
export function x2Line(corrected) {
  return stopReason(
    `You corrected ${memories(corrected, true)} Loom saved from your sessions this week. ` +
      `Loom can hold new ones until you keep them — say '${PHRASE.hold}' to turn that on.`,
  );
}

/** T8. */
export const STOP_HOLDING_LINE = stopReason(
  "Loom offered you its waiting memories twice in 3 weeks and you did not go through them — " +
    `say '${PHRASE.stop}' to have new ones used right away.`,
);

// --- session start ------------------------------------------------------------------

/** X2 may be asked: review off, neither LOOM_CAPTURE_REVIEW nor the config key
 *  set, not asked for 30 days. A plugin option left at its default cannot be
 *  told from an unset one, so it does not stop X2. */
export const x2Due = (on, entry, now = Date.now(), env = process.env, config = loomConfig()) =>
  !on &&
  !("capture_review" in config) &&
  envSwitch("LOOM_CAPTURE_REVIEW", null, env) === null &&
  !(now - (entry.x2_at || 0) < MONTH_MS);

/** Two offers in 21 days with no apply since the first, not asked for 30 days. */
function stopHolding(entry, now = Date.now()) {
  const recent = (entry.offers || []).filter((at) => now - at < STOP_HOLDING_WINDOW_MS);
  return (
    recent.length >= 2 &&
    (entry.applied_at || 0) < Math.min(...recent) &&
    !(now - (entry.stop_holding_at || 0) < MONTH_MS)
  );
}

/** The provider's one AttentionItem, or null. A question never prints here:
 *  it waits in the session state for `stopLine`. */
export function attentionItem({ state, entry, on, namespace, tokenId: digest }) {
  if (on && state.own === false) {
    // Found and not own to this token: told once per token.
    if ((entry.gap_at || {})[digest]) return null;
    return {
      slot: 6,
      key: KEYS.gap + digest,
      noun: ["operator gap", "operator gaps"],
      line: gapText(namespace, state.own_shaped),
    };
  }
  if (state.own !== true || !state.supported || !(state.waiting > 0) || !reviewing(on, entry)) return null;
  return {
    slot: state.expiring_3d > 0 ? 2 : 3,
    key: KEYS.waiting,
    count: state.waiting,
    noun: ["memory to review", "memories to review"],
    line: waitingLine(state.waiting, state.expiring_3d),
    person: waitingNotice(state.waiting, state.expiring_3d),
  };
}

/** After compose: the gap line's once-per-token marker, only when it printed. */
export function captureReviewShown(printed, { key, now = Date.now(), file = reviewFile() }) {
  const gap = (printed || []).find((k) => k.startsWith(KEYS.gap));
  if (!gap) return;
  const entry = readEntry(key, file);
  updateEntry(key, { gap_at: { ...(entry.gap_at || {}), [gap.slice(KEYS.gap.length)]: now } }, file);
}

/** The session state a SessionStart starts with: nothing known yet. */
const freshState = (own, shaped, on, now) => ({
  own,
  own_shaped: shaped,
  on,
  supported: false,
  waiting: 0,
  expiring_3d: 0,
  corrected_7d: 0,
  ttl_days: 0,
  turns: 0,
  question: "",
  started_at: now,
});

/** SessionStart's attention provider. Where review is on, holds memories,
 *  `off` ran elsewhere since this namespace last counted, or X2 is due, it
 *  reads `own` from its cache for this token, else from the `namespace.get`
 *  the session start sent this session (`namespaceState`, a promise of its
 *  state, `fetched` when it asked), else with one `namespace.get` of its own;
 *  in an own namespace it then counts what waits with one `memory.proposals`.
 *  It stores the counts and the session's Stop question in the session state
 *  and returns at most one item. A compaction rerun reuses the state and asks
 *  nothing. */
export async function captureReviewItems({
  scope,
  token,
  serverUrl,
  payload = {},
  namespaceState = null,
  post = postBounded,
  env = process.env,
  config = loomConfig(),
  now = Date.now(),
}) {
  if (!planeEnabled("memory", env) || !scope || !scope.org || !scope.namespace) return [];
  const sp = sessionStatePath("capreview", payload.session_id);
  if (payload.source === "compact" && readJsonFile(sp).started_at) return [];
  const key = entryKey(serverUrl, scope.org, scope.namespace);
  let entry = readEntry(key);
  const where = { org: scope.org, namespace: scope.namespace };
  const on = captureReviewOn(env, config);
  const unseen = offUnseen(on, entry, config) && envSwitch("LOOM_SESSION_MEMORY", true, env);
  const x2 = x2Due(on, entry, now, env, config);
  const held = reviewing(on, entry, env) || unseen;
  const digest = tokenId(token);
  let own = cachedOwn(entry, digest, now);
  let shaped = Boolean(entry.own_shaped);
  if (own === null && (on || held || x2)) {
    const ns = (await askedThisSession(namespaceState)) || (await post("namespace.get", where, { token, serverUrl }));
    if (foundOwn(ns)) {
      own = ns.own;
      shaped = ownShaped(ns);
      updateEntry(key, ownPatch(ns, digest, now));
    }
  }
  const state = freshState(own, shaped, on, now);
  if (own === true && (held || x2)) {
    const offAt = Number(config.capture_review_off_at) || 0;
    // The entry as it reads once an unseen `off` is recorded below.
    const view = unseen ? { ...entry, ...offPatch(1, offAt, 0) } : entry;
    const before = held ? offeredBefore(view, { sessionId: payload.session_id, startedAt: now, on }) : null;
    const body = await post(
      "memory.proposals",
      {
        ...where,
        count_only: true,
        mine: true,
        ...(before ? { offered_before: before } : {}),
        ...(x2 ? { corrected: true } : {}),
        consumer: x2 ? "capture-review-start:x2" : "capture-review-start",
      },
      { token, serverUrl },
    );
    if (supports(body)) {
      Object.assign(state, {
        supported: true,
        waiting: Number(body.total) || 0,
        expiring_3d: Number(body.expiring_3d) || 0,
        corrected_7d: Number(body.corrected_7d) || 0,
        ttl_days: Number(body.capture_ttl_days) || 0,
      });
      if (unseen) {
        const patch = offPatch(state.waiting, offAt, now);
        updateEntry(key, patch);
        entry = { ...entry, ...patch };
      } else if (!on && entry.waiting_at_off && !state.waiting) {
        updateEntry(key, { waiting_at_off: 0 }); // nothing waits from before `off` any more
        entry = { ...entry, waiting_at_off: 0 };
      }
    }
  }
  if (state.supported) {
    if (on && stopHolding(entry, now)) state.question = "stop";
    else if (x2 && state.corrected_7d >= 2) state.question = "x2";
  }
  writeJsonFile(sp, state);
  const item = attentionItem({ state, entry, on, namespace: scope.namespace, tokenId: digest });
  return item ? [item] : [];
}

/** The session start's own `namespace.get` answer, as a body, when it asked
 *  this session; null when the provider should ask. A start that asked and
 *  got no found answer (a timeout, a 5xx, `found: false`) resolves to null:
 *  `own` stays unknown and nothing is asked again. A cached state may be
 *  another token's, so it is asked over. */
async function askedThisSession(namespaceState) {
  if (!namespaceState) return null;
  const state = await Promise.resolve(namespaceState).catch(() => null);
  if (!state) return { found: false };
  return state.fetched
    ? { found: true, own: state.ownKnown ? state.own : null, own_with_personal_token: state.ownWithPersonalToken }
    : null;
}

// --- the Stop line ------------------------------------------------------------------

/** The session's one Stop line, or null: stop-holding, else X2, else the
 *  offer of held memories, suggestions or both. `suggestions` is the count
 *  read at `suggestReadAt`. `patch` is the entry update the hook writes when
 *  it sends the line. Pure. */
export function stopLine({ state, entry, on, sessionId, suggestions = 0, suggestReadAt = 0, now = Date.now() }) {
  const heldOk = Boolean(state) && state.own === true && state.supported;
  if (heldOk && state.question === "stop" && on) return { line: STOP_HOLDING_LINE, patch: { stop_holding_at: now } };
  if (heldOk && state.question === "x2" && !on) return { line: x2Line(state.corrected_7d), patch: { x2_at: now } };
  // A list of suggestions since the count was read: the person has seen them.
  const sugg = suggestions >= 1 && !((entry.suggestions_listed_at || 0) > suggestReadAt);
  // A round, or `off`, since this session began: the held counts it read are stale.
  const held =
    heldOk && reviewing(on, entry) && !(Math.max(entry.listed_at || 0, entry.off_at || 0) > state.started_at);
  const heldDue = held && (state.waiting >= 3 || state.expiring_3d >= 1);
  const heldAny = held && state.waiting >= 1;
  if (!heldDue && !sugg) return null;
  const line = !sugg
    ? offerLine(state.waiting, state.expiring_3d)
    : heldAny
      ? bothLine(state.waiting, suggestions)
      : suggestionsLine(suggestions);
  if (!heldDue && !heldAny) return { line, patch: {} };
  return {
    line,
    patch: {
      prev_offer_at: entry.offer_session !== sessionId ? entry.offer_at || 0 : entry.prev_offer_at || 0,
      offer_at: state.started_at, // when the quoted count was read
      offer_session: sessionId,
      offers: [...(entry.offers || []), now].slice(-3),
    },
  };
}

/** Whether this Stop is a boundary for a Stop line. Cheapest first:
 *  `lastReply` reads the transcript's tail and `boundary` may run git. A
 *  reply that ends with a question is mid-task. */
function atBoundary({ interactive: live, questionFree, lastReply: reply, boundary }) {
  return Boolean(live && questionFree && !/\?\s*$/.test(reply()) && boundary());
}

/** The reply this Stop ends: the payload's `last_assistant_message` (both
 *  clients send it), else the transcript's tail. */
const lastReply = (payload) =>
  typeof payload.last_assistant_message === "string"
    ? payload.last_assistant_message
    : payload.transcript_path
      ? lastAssistantText(parseLines(readTail(payload.transcript_path)))
      : "";

/** Not `claude -p` (Claude Code names its entrypoint `sdk-…` there), CI or
 *  agent mode. `codex exec` sets nothing a hook can read, so it counts as
 *  interactive unless CI or agent mode says otherwise. */
export function interactive(env = process.env) {
  if (agentMode(env) || envSwitch("CI", false, env)) return false;
  return !String(env.CLAUDE_CODE_ENTRYPOINT || "").startsWith("sdk");
}

/** Whether `cwd`'s checkout has a commit since `ms`. */
const commitSince = (cwd, ms) => Boolean(git(["log", "-1", `--since=@${Math.floor(ms / 1000)}`, "--format=%ct"], cwd));

/** At a Stop (loom-namespace-health): count the turn, and pick the session's
 *  one capture-review line when this Stop is a boundary for it, claiming the
 *  session's one question through `claimQuestion`. "" when nothing is sent.
 *  `keyOf()` is the namespace's entry key, "" without a scope. `healthLine`
 *  true: a health line goes alone, and this one waits. `suggestions` and
 *  `suggestReadAt`: the suggestion count for this Stop (`countAtStop`). */
export function stopReviewLine({
  payload,
  keyOf,
  healthLine,
  questionFree,
  claimQuestion,
  suggestions = 0,
  suggestReadAt = 0,
  env = process.env,
}) {
  const sp = sessionStatePath("capreview", payload.session_id);
  const state = readJsonFile(sp);
  if (!state.started_at) return "";
  state.turns = (state.turns || 0) + 1; // one per turn the user's prompt started
  writeJsonFile(sp, state);
  if (healthLine) return "";
  // Nothing `stopLine` could offer: `keyOf` runs git.
  if (!(state.own === true && state.supported) && !(suggestions > 0)) return "";
  const key = keyOf();
  if (!key) return "";
  const entry = readEntry(key);
  const pick = stopLine({
    state,
    entry,
    on: captureReviewOn(env),
    sessionId: payload.session_id,
    suggestions,
    suggestReadAt,
  });
  const cwd = String(payload.cwd || process.cwd());
  const sends =
    pick &&
    atBoundary({
      interactive: interactive(env),
      questionFree: questionFree(),
      lastReply: () => lastReply(payload),
      boundary: () => state.turns >= BOUNDARY_TURNS || commitSince(cwd, state.started_at),
    });
  if (!sends) return "";
  claimQuestion();
  updateEntry(key, pick.patch);
  return pick.line;
}

// --- loom-status ----------------------------------------------------------------------

/** T21: review off with nothing held from before. */
function offLine(source) {
  return source === "default"
    ? "capture review: off (LOOM_CAPTURE_REVIEW, capture_review in ~/.loom/config.json, or the plugin option turns it on)"
    : `capture review: off (${source})`;
}

/** loom-status's capture review check, {grade, detail}: the switch in
 *  effect and, while review holds memories here or did before `off`, how many
 *  wait. `ask(op, body)` posts one op and answers its body, null for no
 *  answer. Counting for an `off` this namespace had not seen records it, as
 *  SessionStart does, so the count is named even while session capture is
 *  off. */
export async function captureReviewCheck({
  scope,
  key,
  digest,
  ask,
  env = process.env,
  config = loomConfig(),
  now = Date.now(),
}) {
  const { on, source } = captureReviewSource(env, config);
  const entry = readEntry(key);
  const unseen = offUnseen(on, entry, config);
  if (!on && !(entry.waiting_at_off > 0) && !unseen) return { grade: "PASS", detail: offLine(source) };
  const where = { org: scope.org, namespace: scope.namespace };
  let own = cachedOwn(entry, digest, now);
  let shaped = Boolean(entry.own_shaped);
  if (own === null) {
    const ns = await ask("namespace.get", where);
    if (foundOwn(ns)) {
      own = ns.own;
      shaped = ownShaped(ns);
      updateEntry(key, ownPatch(ns, digest, now));
    }
  }
  if (own === false) {
    return on
      ? { grade: "WARN", detail: gapText(scope.namespace, shaped, { full: true }) }
      : { grade: "PASS", detail: offLine(source) };
  }
  const offAt = Number(config.capture_review_off_at) || 0;
  const view = unseen ? { ...entry, ...offPatch(1, offAt, 0) } : entry;
  const before = offeredBefore(view, { sessionId: "", startedAt: now, on });
  const body = await ask("memory.proposals", {
    ...where,
    count_only: true,
    mine: true,
    ...(before ? { offered_before: before } : {}),
  });
  if (!supports(body)) {
    if (!on) return { grade: "PASS", detail: offLine(source) };
    return body
      ? { grade: "WARN", detail: UNSUPPORTED }
      : { grade: "WARN", detail: `capture review: on (${source}); Loom did not answer the count` };
  }
  const n = Number(body.total) || 0;
  if (unseen) updateEntry(key, offPatch(n, offAt, now));
  const head = `capture review: ${on ? "on" : "off"} (${source}) in ${scope.namespace}: ${n} waiting`;
  if (!on && !envSwitch("LOOM_SESSION_MEMORY", true, env)) {
    return { grade: "PASS", detail: `${head}; none is dropped or mentioned while LOOM_SESSION_MEMORY=off` };
  }
  return { grade: "PASS", detail: `${head} (${Number(body.expiring_3d) || 0} dropped in 3 days)` };
}
