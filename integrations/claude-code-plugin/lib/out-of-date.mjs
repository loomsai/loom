// Slot 1 of the "Loom: needs attention" section: the user's own memories of the
// checkout's repository that a merged or closed PR or issue made out of date,
// from the startup pack's `out_of_date` (the pack sends `attention_slot`,
// lib/session-start.mjs). The server renders every line and leaves the listed
// memories out of the pack's own sections; this module only hands them to the
// composer (lib/attention.mjs). With nothing listed, the server may send why
// out-of-date checks are off or partial: an operator gap for slot 6, weekly per
// repository and cause, or once per namespace and cause where no memory could
// be checked yet.
//
// A printed slot-1 item is the session's one question (`markQuestionAsked`):
// the trailer asks the user about these memories once, before relying on one
// or at the end of the task.

import fs from "node:fs";
import { durableStateDir, gapLine, markQuestionAsked, partialLine, writeDurableJson } from "./attention.mjs";
import { tmpStatePath } from "./tmp-state.mjs";

const ITEM = "out-of-date:"; // a printed one asks; the rest and gap keys ask nothing
const NOUN = ["out-of-date memory", "out-of-date memories"];
const GAP_NOUN = ["operator gap", "operator gaps"];
const ONCE = "out-of-date-gap-once:"; // + the cause

/** The marker of a once-gap shown in this namespace for `cause`: the cause is
 *  hashed into the name with the scope key, so it never reaches the file system,
 *  and a later cause in the same namespace is a gap of its own. */
const onceMarker = (scopeKey, cause) =>
  tmpStatePath("out-of-date-gap-once", `${scopeKey}|${cause}`, { tmp: durableStateDir() });

/** The attention items of the startup pack's `out_of_date`: each listed memory
 *  as a slot-1 item with the server's line and its instruction as the slot's
 *  trailer, and the marked memories it does not list as one line-less item
 *  that only counts them in "Also waiting" (they stay in the primer with their
 *  label). With none listed, the gap as one slot-6 item. Nothing from a server
 *  that sends no `out_of_date`. */
export function outOfDateItems(pack, { scopeKey }) {
  const slot = pack?.out_of_date;
  if (!slot) return [];
  const repo = slot.coverage?.repo_tag || "";
  const listed = Array.isArray(slot.items) ? slot.items : [];
  if (listed.length) {
    const items = listed.map((item) => ({
      slot: 1,
      key: `${ITEM}${item.memory_id}`,
      line: item.line,
      noun: NOUN,
      trailer: slot.instruction,
    }));
    const rest = (Number(slot.total) || 0) - items.length;
    if (rest > 0) items.push({ slot: 1, key: `out-of-date-rest:${repo}`, line: "", noun: NOUN, count: rest });
    return items;
  }
  const gap = slot.gap;
  const cause = slot.coverage?.cause || "";
  if (!gap || (gap.once && fs.existsSync(onceMarker(scopeKey, cause)))) return [];
  const line = (gap.state === "off" ? gapLine : partialLine)(gap.feature, gap.cause, gap.fix);
  // The cause is in the key: a changed cause is a new line, never held by the old marker.
  if (gap.once) return [{ slot: 6, key: `${ONCE}${cause}`, line, noun: GAP_NOUN }];
  return [{ slot: 6, key: `out-of-date-gap:${repo}:${cause}`, line, noun: GAP_NOUN, weekly: true }];
}

/** After compose, for the keys it printed: a slot-1 item claims the session's
 *  one question, and a once-gap writes its marker. A gap that lost slot 6 to
 *  another operator gap writes none, so it shows at a later start. */
export function outOfDateShown(printed, { sessionId, scopeKey }) {
  const keys = printed || [];
  if (keys.some((key) => key.startsWith(ITEM))) markQuestionAsked(sessionId);
  for (const key of keys.filter((k) => k.startsWith(ONCE))) {
    writeDurableJson(onceMarker(scopeKey, key.slice(ONCE.length)), { at: Date.now() }, durableStateDir());
  }
}

/** The client status check of out-of-date checks for the checkout, from the
 *  repository lookup the hooks cached (`lastLookup`): not indexed, or indexed
 *  with the coverage `code.index_status` answered. null where the lookup did not
 *  answer, outside a checkout, or from a server that answers no coverage. */
export function outOfDateCheck(lookup, repo) {
  if (!lookup || lookup.unresolved) return null;
  if (!lookup.indexed) {
    if (!repo) return null;
    return {
      grade: "WARN",
      detail:
        `unavailable: out-of-date checks for ${repo} — this repository is not indexed on this Loom; ` +
        "tell the user, and index it only at their request (code.repo.add)",
    };
  }
  const coverage = lookup.eventCoverage;
  if (!coverage) return null;
  return { grade: coverage.state === "on" ? "PASS" : "WARN", detail: coverage.line || "on" };
}
