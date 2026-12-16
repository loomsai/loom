// User corrections at the session start and in the capture
// (docs/features/memory/user-corrections.md).
//
// A capture declares `count_user_corrections` only when the person has not
// turned the feature off and was told once, in this scope, that Loom counts
// them (the "user-corrections-counted" notice). The session start asks for the
// person's open offers: a correction they gave in two or more sessions. Each is
// a slot-6 line asking the agent to ask the person first, and words for the
// person naming the sessions it was given in. An offer reopened with
// `memory.user_corrections.undecline` is a new item.

import { durableStateDir, noticeShown } from "./attention.mjs";
import { envSwitch, loomConfig, postBounded, requestTimeoutMs } from "./loom-client.mjs";

export const COUNTED_NOTICE_KEY = "user-corrections-counted";
export const COUNTED_NOTICE_VERSION = 1;
const LIST_TIMEOUT_MS = 1500;
const MAX_SESSIONS_NAMED = 3;
const TRAILER =
  "Offers: loom_op memory.user_corrections.accept {offer_id} on yes, " +
  'memory.user_corrections.decline {offer_id} on no. apply_to "team" pins it for everyone in ';

/** LOOM_USER_CORRECTIONS, else the `user_corrections` plugin option, else
 *  `user_corrections` in ~/.loom/config.json; on unless one says off. */
export function userCorrectionsOn(env = process.env, config = loomConfig()) {
  const fromFile = config.user_corrections !== false;
  return envSwitch("LOOM_USER_CORRECTIONS", envSwitch("CLAUDE_PLUGIN_OPTION_USER_CORRECTIONS", fromFile, env), env);
}

/** The person's open offers in the scope (`memory.user_corrections.list
 *  {offers_only}`); null with the feature off, without a namespace, or when
 *  the server did not answer (an older server answers 404). */
export async function userCorrectionsReply({ scope, token, serverUrl, env = process.env, config } = {}) {
  if (!scope || !scope.org || !scope.namespace) return null;
  if (!userCorrectionsOn(env, config ?? loomConfig())) return null;
  return postBounded(
    "memory.user_corrections.list",
    { org: scope.org, namespace: scope.namespace, offers_only: true },
    { token, serverUrl, timeoutMs: Math.min(LIST_TIMEOUT_MS, requestTimeoutMs()) },
  );
}

/** One line of model text: whitespace runs folded to one space. */
const oneLine = (text) =>
  String(text || "")
    .replace(/\s+/g, " ")
    .trim();

/** The Memories page of the namespace, at the stated memory when there is one;
 *  "" for a URL that does not parse. */
function memoriesUrl(serverUrl, namespace, statedKey) {
  try {
    const url = new URL("/memories", serverUrl);
    url.searchParams.set("namespace", namespace);
    if (statedKey) url.searchParams.set("memory", statedKey);
    return url.toString();
  } catch {
    return "";
  }
}

/** "2026-03-02 fix the importer; 2026-03-05" for the newest sessions named. */
function sessionsNamed(sessions) {
  return (Array.isArray(sessions) ? sessions : [])
    .slice(0, MAX_SESSIONS_NAMED)
    .map((s) => oneLine(`${String(s?.at || "").slice(0, 10)} ${oneLine(s?.goal)}`))
    .filter(Boolean)
    .join("; ");
}

function offerItem(offer, { serverUrl, namespace }) {
  const instruction = oneLine(offer.instruction);
  const n = Number(offer.n);
  const sessions = sessionsNamed(offer.sessions);
  const link = memoriesUrl(serverUrl, namespace, oneLine(offer.stated_key));
  // An undecline reopens the offer as a new item, shown at the next start.
  const reopened = oneLine(offer.reopened_at);
  return {
    slot: 6,
    key: `user-correction:${offer.offer_id}${reopened ? `:${reopened}` : ""}`,
    line: `Ask the user whether to pin ${offer.offer_id} (corrected in ${n} sessions); accept only on yes, decline on no: ${instruction}`,
    noun: ["repeated correction", "repeated corrections"],
    // Counted once in "Also waiting"; shown again when its sessions rose.
    onRise: true,
    rise: n,
    person:
      `Loom: you corrected the agent on "${instruction}" in ${n} sessions${sessions ? ` (${sessions})` : ""}. ` +
      `Your agent will ask whether to pin it.${link ? ` ${link}` : ""}`,
    trailer: `${TRAILER}${namespace}; ask first.`,
  };
}

/** The slot-6 items of the open offers, and the notice telling the person
 *  once that Loom counts their corrections here. Nothing for no reply, or
 *  where the namespace does not count them. */
export function userCorrectionsAttention(reply, { serverUrl, namespace }) {
  if (!reply || reply.counting !== true || !namespace) return { items: [], notices: [] };
  const offers = (Array.isArray(reply.offers) ? reply.offers : []).filter(
    (o) => o && /^uc_[0-9a-f]{16}$/.test(String(o.offer_id)) && Number(o.n) >= 2 && oneLine(o.instruction),
  );
  return {
    items: offers.map((offer) => offerItem(offer, { serverUrl, namespace })),
    notices: [
      {
        priority: 3,
        key: COUNTED_NOTICE_KEY,
        once: true,
        version: COUNTED_NOTICE_VERSION,
        text:
          `Loom counts user corrections in ${namespace}: it notes each turn where you correct the agent and ` +
          "offers to pin one you repeat. Teammates see totals only; the notes are visible to you and " +
          `${namespace}'s admins. To stop it on this machine: LOOM_USER_CORRECTIONS=off, or in Claude Code ` +
          'the plugin option "Count user corrections".',
      },
    ],
  };
}

/** The capture's declaration: `count_user_corrections` once the person was
 *  told in this scope (`scopeKey`, server|org|namespace) and has not turned it
 *  off. The namespace's own switch is the server's to read. */
export function captureDeclaration({ scopeKey, env = process.env, config } = {}) {
  if (!userCorrectionsOn(env, config ?? loomConfig())) return {};
  const told = noticeShown(COUNTED_NOTICE_KEY, COUNTED_NOTICE_VERSION, { scopeKey, durable: durableStateDir(env) });
  return told ? { count_user_corrections: true } : {};
}
