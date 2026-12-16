import { ApiError } from "./errors";
import { errorLine } from "./errorWords";

// Why the server refused to resolve a problem report, in the dashboard's words: the one map
// for every surface that sends a resolve. The server holds the rules and names the one a
// resolve broke as a code (`RESOLVE_REASONS` and `REFERENCE_REASONS` in
// `server/knowledge/domain/reports.py`); nothing here decides one.

/** The words for each code a resolve sent from the dashboard can be refused with. */
export const REPORT_REASON_WORDS: Readonly<Record<string, string>> = {
  revision_missing: "Name the revision that corrected it.",
  target_gone: "The reported item is gone. Dismiss the report instead.",
  not_a_revision: "That is not a revision.",
  not_newer: "The item has not changed since it was reported.",
  not_served_revision: "Readers are now served another revision. Check it and try again.",
  not_accepted: "The newest revision is not accepted yet.",
  awaits_promotion: "The corrected revision is not promoted yet: the shared copy still holds the older text.",
  reference_missing: "Name the memory or document that now holds the knowledge.",
  reference_incomplete: "Enter the key, and the agent for a memory that is not shared.",
  reference_gone:
    "Nothing at that key is served to this whole namespace. A private memory or a mirrored document cannot be named.",
};

/** The codes no resolve the dashboard builds can cause: each reads as the server's message. */
export const SERVER_WORDED_REASONS: ReadonlySet<string> = new Set(["revision_with_reference", "reference_misplaced"]);

/** Why a report offers no resolve when its item cannot be read. The server gives one answer
 *  for a deleted item and for one the caller may not read, so the sentence is true of both. */
export const TARGET_UNREADABLE =
  "The reported item is gone, or you cannot read it, so no revision of it can be named. Dismiss the report if the item is gone.";

/** Why a memory report offers no resolve in front of a server one release behind, which
 *  does not serve the identity of the row the report is about. */
export const TARGET_ROW_UNSERVED =
  "This deployment is being upgraded and does not say yet which memory this report is about. Try again when the upgrade finishes.";

/** What a refused reference reads as in front of a server one release behind. */
export const REFERENCE_UNSTORED =
  "This deployment is being upgraded and cannot store this yet. Try again when the upgrade finishes.";

/**
 * The line for a resolve that failed. `form` is what was sent: the revision of the reported
 * item, or a reference for a report with no target. A refusal whose code has words reads as
 * those words; any other failure reads as the server's own words (`errorLine`).
 *
 * A reference refused for a missing revision can only come from a server one release
 * behind: it drops the reference's fields and finds no revision, where a server that knows
 * them names the reference.
 */
export function resolveFailureWords(err: unknown, form: "item" | "reference"): string {
  const reason = err instanceof ApiError ? err.detail.reason : undefined;
  if (typeof reason === "string") {
    if (form === "reference" && reason === "revision_missing") return REFERENCE_UNSTORED;
    if (Object.hasOwn(REPORT_REASON_WORDS, reason)) return REPORT_REASON_WORDS[reason];
  }
  return errorLine(err);
}
