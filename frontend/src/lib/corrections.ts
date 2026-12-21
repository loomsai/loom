// The words for a correction's state, result and plan state: the Review queue's
// Corrections tab, the worklist card and the opened report say the same thing in the same
// words.
import type { CorrectionRow } from "../api/corrections";
import { fmtInt } from "./format";

const STATE: Record<string, string> = { open: "Open", closed: "Closed", cancelled: "Cancelled" };
const RESULT: Record<string, string> = {
  no_correction_needed: "No correction needed",
  evidence_unavailable: "Evidence unavailable",
  budget_exhausted: "Budget exhausted",
  awaiting_review: "Plan ready",
};
const PLAN: Record<string, string> = {
  awaiting_review: "Awaiting review",
  partly_applied: "Partly published",
  applied: "Published",
  rejected: "Rejected",
  stale: "Stale",
};

/** An open correction with no write for longer than its idle limit. */
export const INTERRUPTED = "Interrupted";

/** What the list, an open correction and a report's section say on a server that does not
 *  serve corrections. */
export const CORRECTIONS_ABSENT = "Corrections are not available on this deployment yet.";

/** The preset of the corrections that are no longer open. */
export const CLOSED = "Closed";
/** A page that holds no match and still has a next one: the server reads a bounded stretch of
 *  the list a page. */
export const NONE_ON_PAGE = "No correction on this page matches the filter. Load more to read on.";
/** The chip of the report the list is filtered to: the head of its id. */
export const reportChip = (reportId: string) => `Report ${reportId.slice(0, 12)}`;
/** A correction opened on no report, named the same way: the head of its id. */
export const correctionChip = (correctionId: string) => `Correction ${correctionId.slice(0, 12)}`;

/** One name per correction, `names[i]` for `ids[i]`, with the head of its id added where
 *  two would read the same: two rows or links to different corrections never share a name. */
export function distinctNames(names: string[], ids: string[]): string[] {
  return names.map((name, i) =>
    names.indexOf(name) === names.lastIndexOf(name) ? name : `${name} · ${ids[i].slice(0, 12)}`,
  );
}
export const REMOVE_REPORT_FILTER = "Remove the report filter";

// The rows of an opened correction's facts.
export const REASON = "Reason";
export const CANCELLED_BY = "Cancelled by";
export const RUN = "Run";

/** What an accept published, for an item that names more than a content hash: a definition
 *  the shared layer now serves, or the procedure revision that serves the graph. Null for
 *  an item that names neither. */
export function publishedWords(outcome: {
  promoted?: boolean;
  revision?: number;
  under_test?: boolean;
}): string | null {
  if (outcome.promoted) return "Published and promoted to every reader";
  const revision = outcome.revision ?? 0;
  if (revision <= 0) return null;
  return outcome.under_test ? `Published as revision ${revision}, under test` : `Published as revision ${revision}`;
}

/** A code in words; one this build does not know, as the server sent it. */
export const worded = (words: Record<string, string>, code: string) =>
  Object.hasOwn(words, code) ? words[code] : code;

export const stateWords = (code: string) => worded(STATE, code);
export const resultWords = (code: string) => worded(RESULT, code);

/** A plan's state, followed by how many of its changes are published: wherever one is,
 *  a rejected plan included, and with `counted` also where none is. */
export function planWords(
  row: Pick<CorrectionRow, "plan_state" | "plan_items" | "applied_items">,
  counted = false,
): string {
  const state = worded(PLAN, row.plan_state ?? "");
  const applied = row.applied_items ?? 0;
  return applied > 0 || counted ? `${state}, ${fmtInt(applied)} of ${fmtInt(row.plan_items ?? 0)} published` : state;
}

/** A sum in US dollars; a dash for none. */
export const usd = (sum: number | undefined) => (sum && sum > 0 ? `$${sum.toFixed(4)}` : "—");

/** The state of a correction that waits, as the worklist names it: `interrupted`, else its
 *  plan's state. */
export const waitingWords = (state: string) => (state === "interrupted" ? INTERRUPTED : worded(PLAN, state));

/** Where a correction stands, in one phrase: interrupted; for a closed one its result,
 *  then its plan's state when it has a plan; else its state. */
export function outcomeWords(row: Pick<CorrectionRow, "state" | "result" | "plan_state" | "interrupted">): string {
  if (row.interrupted) return INTERRUPTED;
  if (row.state !== "closed" || !row.result) return stateWords(row.state);
  const result = resultWords(row.result);
  return row.plan_state ? `${result}, ${worded(PLAN, row.plan_state)}` : result;
}
