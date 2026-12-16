// Whether conversation recording is on for a namespace.
//
// The owner's Record conversations switch on the dashboard's Conversations page
// (`conversation_logging_enabled`) is the only thing that decides whether turns
// are kept. The server accepts an append into a namespace with the switch off
// and stores nothing (`stored: false, reason: "logging_disabled"`), so a client
// that ignored the reply would send every turn for nothing and its primer would
// claim logging it does not do. This module keeps what the server said, per
// server + org + namespace, in a small tmp file:
//
//   - the flusher records each append batch's verdict;
//   - the conversation hook skips appends while a fresh "off" is cached,
//     re-asking once the cache is older than RECORDING_TTL_MS, so the
//     owner turning it back on is picked up;
//   - the SessionStart primer states the truth, from the cache or one
//     `namespace.get`, and its notices read the same answer: whether the
//     session's token owns the namespace (`namespaceStateFrom`).
//
// Pure helpers plus two tiny file reads/writes; every failure reads as
// "unknown", and unknown sends the turns.

import os from "node:os";
import { readJsonFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

export const RECORDING_TTL_MS = 10 * 60 * 1000;

/** The cache file for one (server, org, namespace). */
export function recordingCachePath(serverUrl, org, namespace, tmp = os.tmpdir()) {
  return tmpStatePath("recording", `${serverUrl || ""}|${org || ""}|${namespace || ""}`, { tmp });
}

/** true / false from a cache younger than `ttlMs`; null when unknown. */
export function readRecording(serverUrl, org, namespace, { now = Date.now(), ttlMs = RECORDING_TTL_MS, tmp } = {}) {
  const c = readJsonFile(recordingCachePath(serverUrl, org, namespace, tmp), null);
  if (!c || typeof c.on !== "boolean" || !(now - Number(c.ts) < ttlMs)) return null;
  return c.on;
}

/** Cache the switch, and with it what `namespace.get` said of ownership, of
 *  the switch's history and of document rules (`namespaceStateFrom`). The
 *  flusher knows only the switch, and its entry leaves `own_known` false. */
export function writeRecording(
  serverUrl,
  org,
  namespace,
  on,
  {
    own = false,
    ownKnown = false,
    ownWithPersonalToken = false,
    setAt = 0,
    neverSet = false,
    documentRulesNote = "",
    now = Date.now(),
    tmp,
  } = {},
) {
  if (typeof on !== "boolean") return;
  writeJsonFile(recordingCachePath(serverUrl, org, namespace, tmp), {
    ts: now,
    on,
    own,
    own_known: ownKnown,
    own_with_personal_token: ownWithPersonalToken,
    set_at: setAt,
    never_set: neverSet,
    document_rules_note: documentRulesNote,
  });
}

/** The namespace state of a cache younger than `ttlMs`, or null. Only an
 *  entry written from `namespace.get` answers: one the flusher rewrote with
 *  the switch alone would hide the ownership every notice reads. */
export function readNamespaceState(
  serverUrl,
  org,
  namespace,
  { now = Date.now(), ttlMs = RECORDING_TTL_MS, tmp } = {},
) {
  const c = readJsonFile(recordingCachePath(serverUrl, org, namespace, tmp), null);
  if (!c || c.own_known !== true || typeof c.on !== "boolean" || !(now - Number(c.ts) < ttlMs)) return null;
  return {
    on: c.on,
    own: c.own === true,
    ownKnown: true,
    ownWithPersonalToken: c.own_with_personal_token === true,
    setAt: Number(c.set_at) || 0,
    neverSet: c.never_set === true,
    documentRulesNote: typeof c.document_rules_note === "string" ? c.document_rules_note : "",
  };
}

/** What a batch of `conversation.append` replies says about the switch:
 *  false when the server refused to keep a turn because recording is off,
 *  true when it kept one, null when the replies say neither (failures). */
export function recordingFromAppends(replies) {
  let on = null;
  for (const r of replies || []) {
    if (!r || typeof r !== "object") continue;
    if (r.stored === false && r.reason === "logging_disabled") return false;
    if (r.stored === true) on = true;
  }
  return on;
}

/** The switch from a `namespace.get` reply, or null. */
export function recordingFromNamespace(body) {
  if (!body || body.found !== true) return null;
  const v = body.conversation_logging_enabled;
  return typeof v === "boolean" ? v : null;
}

/** What a `namespace.get` reply says for this session, or null without one:
 *  `on`, the switch (null when unknown); `own`, whether the token's person
 *  owns the namespace; `ownKnown`, whether the server said (an older one
 *  answers no `own`, and no notice that reads it shows);
 *  `ownWithPersonalToken`, whether a personal token would own it where this
 *  token, which writes as itself, does not; `setAt`, when the switch last
 *  changed (epoch ms, 0 when no change was stored); `neverSet`, whether
 *  nobody ever set the switch of this own namespace (false from an older
 *  server). Only `neverSet` lets `record_sessions` turn recording on: a
 *  `setAt` of 0 alone may be a turn-off the previous build made.
 *  `documentRulesNote`: the server's sentence for a token that writes as a
 *  person where documents are protected or held as Agent drafts ("" for
 *  none, and from an older server). */
export function namespaceStateFrom(body) {
  if (!body || body.found !== true) return null;
  return {
    on: recordingFromNamespace(body),
    own: body.own === true,
    ownKnown: typeof body.own === "boolean",
    ownWithPersonalToken: body.own_with_personal_token === true,
    setAt: Number(body.conversation_logging_set_at) || 0,
    neverSet: body.logging_never_set === true,
    documentRulesNote: typeof body.document_rules_note === "string" ? body.document_rules_note : "",
  };
}

/** The session-start notices a namespace state calls for (lib/attention.mjs
 *  `Notice`). Each one reads `own`, so a server that does not answer it
 *  (`ownKnown` false) shows none.
 *
 *  - A shared namespace that records everyone's sessions tells each member
 *    once, and again after each new turn-on (`version` is the change time),
 *    and how to delete their own sessions: only an admin deletes one that
 *    holds turns from before Loom recorded writers.
 *  - A token that writes as itself in its creator's own namespace, with
 *    recording off, finds only the sessions it wrote there: it is told once
 *    how to find all of the person's, and once more when `record_sessions`
 *    is turned on, which needs that token too. With recording on it reads
 *    every session, and the notice would be false.
 *  - `record_sessions` in a shared namespace changes nothing: said once.
 *  - A token that writes as a person where documents are protected or held
 *    as Agent drafts: review does not hold its writes, said once as the
 *    server words it. */
export function namespaceNotices(state, { namespace, recordSessions = false }) {
  const notices = [];
  if (state?.documentRulesNote) {
    notices.push({ priority: 2, key: "document-rules", once: true, text: `Loom: ${state.documentRulesNote}` });
  }
  if (!state?.ownKnown || state.own) return notices;
  if (!state.ownWithPersonalToken && state.on === true) {
    // Recording since before the change time was stored: no "now".
    const since = state.setAt > 0 ? " now" : "";
    notices.push({
      priority: 1,
      key: "x8-delete",
      once: true,
      version: state.setAt,
      text:
        `Loom: ${namespace}${since} records everyone's coding sessions (prompts and text ` +
        "replies, secrets removed), and its members can search them. Delete one of yours: " +
        "Conversations → the session → Delete my session. Older sessions may need an admin " +
        `of ${namespace} to delete them.`,
    });
  }
  if (state.ownWithPersonalToken && state.on === false) {
    notices.push({
      priority: 2,
      key: "personal-token",
      once: true,
      version: recordSessions ? 2 : 1,
      text:
        `Loom: this token writes as itself, so in ${namespace} it finds only the ` +
        'sessions it wrote. Create a "My coding agent" token (Settings → Tokens) ' +
        "and use it here to find all of yours." +
        (recordSessions ? " record_sessions needs it too." : ""),
    });
  }
  if (!state.ownWithPersonalToken && recordSessions) {
    notices.push({
      priority: 2,
      key: "record-sessions-scope",
      once: true,
      text:
        "Loom: record_sessions turns recording on only in a namespace you own; " +
        `${namespace}'s recording is set by its admin.`,
    });
  }
  return notices;
}

// How the agent stops recording in an own namespace when the user asks:
// `conversation.set_logging` is in no toolset. In a shared namespace the call
// would be refused, so nothing says it there.
const STOP_CALL =
  'If the user asks to stop, call loom_op {"op": "conversation.set_logging", "arguments": {"enabled": false}}.';

/** The stop line for a session whose primer prints no recording line (a
 *  toolset that lists no conversation tool): an own namespace that records
 *  still tells the agent how to stop. "" otherwise. */
export function recordingStopLine(state, namespace) {
  return state?.own === true && state?.on === true ? `# Loom: recording is on for ${namespace}. ${STOP_CALL}` : "";
}

/** The primer's conversation line for a known or unknown switch. With
 *  recording off, the turns memory extraction keeps are still searched, and a
 *  prompt about past sessions gets them: the line says so, so the agent does
 *  not tell the user that past sessions cannot be found. In an own namespace
 *  with recording on, it ends with how to stop it when asked. */
export function recordingPrimerLine(on, namespace, { own = false } = {}) {
  const dont = "Do NOT call loom_conversation_create / loom_conversation_append yourself";
  if (on === false) {
    return (
      `# Loom: full transcripts are not recorded for ${namespace}; ` +
      `turns kept for memories are still searched. ${dont}.`
    );
  }
  if (on === true) {
    const stop = own ? ` ${STOP_CALL}` : "";
    return (
      "# Loom: conversation logging is automatic (handled by the Stop hook). " +
      `${dont} — doing so would duplicate every turn.${stop}`
    );
  }
  return (
    `# Loom: the Stop hook records this conversation when recording is on for ${namespace} ` +
    `(the owner's Record conversations switch on the dashboard's Conversations page). ${dont}.`
  );
}
