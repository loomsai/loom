import type { ReportKind, ReportRow, ReportState } from "../api/reports";

// The words for a problem report's kind and state, in one module for every surface that
// shows a report.

export const KIND_LABEL: Record<ReportKind, string> = {
  missing: "Missing",
  incorrect: "Incorrect",
  outdated: "Outdated",
};

export const STATE_LABEL: Record<ReportState, string> = {
  open: "Open",
  taken: "Taken",
  needs_evidence: "Needs evidence",
  resolved: "Resolved",
  dismissed: "Dismissed",
};

/** How a state is drawn. A state is about attention, never about truth: what waits on the
 *  reporter warns, what waits on a maintainer is information, and a closed report is
 *  neutral, whichever way it closed. */
const STATE_TONE: Record<ReportState, "neutral" | "info" | "warning"> = {
  open: "info",
  taken: "info",
  needs_evidence: "warning",
  resolved: "neutral",
  dismissed: "neutral",
};

/** The states of a report that still waits on someone. */
export const OPEN_STATES: readonly ReportState[] = ["open", "taken", "needs_evidence"];

/** Why a control of an opened report is unavailable while a write to the report runs. */
export const WRITING = "Wait for the change that is being made.";
/** What an opened report says after an update found it at another version. */
export const CHANGED_ELSEWHERE = "This report changed elsewhere. Check it and try again.";

// The corrections opened on a report, as the opened report lists them.
export const CORRECTIONS_HEADING = "Corrections";
/** The accessible name of a correction's link, whose text is the id alone. */
export const openCorrectionLabel = (id: string) => `Open correction ${id}`;
/** No correction, to a caller who reads the namespace's; and to one who reads only their own. */
export const NO_CORRECTION = "No correction was opened on this report.";
export const NO_CORRECTION_OF_MINE = "You have opened no correction on this report.";
export const CORRECTIONS_UNREAD = "The corrections could not be read.";
/** Beside the link that lists the rest, when the report has more corrections than are shown. */
export const newestShown = (n: number) => `Showing the newest ${n}`;
export const LIST_ALL = "List all";
/** What the dismiss form and the resolve dialog say while a listed correction is open. */
const CORRECTION_OPEN = "A correction is open on this report.";
export const RESOLVE_LEAVES_OPEN = `${CORRECTION_OPEN} Resolving the report does not close it.`;
export const DISMISS_LEAVES_OPEN = `${CORRECTION_OPEN} Dismissing the report does not close it.`;

// The reflection kind of a report's evidence.
export const REFLECTION = "Reflection";
export const REFLECTION_ID = "Reflection id";

// The note a resolve carries.
export const RESOLVE_NOTE = "Note (optional)";
export const RESOLVE_NOTE_HINT = "Shown to the reporter with the resolution.";

// The action of an opened report that starts a regression suite case, and its picker.
export const ADD_SUITE_CASE = "Add a suite case…";
export const SUITE_CASE_TITLE = "Add a suite case";
export const SUITE_CASE_DESCRIPTION =
  "The suite's page opens with a new case that names this report. Nothing is saved until you publish.";
export const SUITE_FIELD = "Suite";
export const OPEN_SUITE = "Open suite";
export const NO_SUITE = "This namespace has no regression suite.";
export const OPEN_SUITES_PAGE = "Open Regression suites";
export const SUITES_UNREAD = "The suites could not be read.";
export const SUITE_CASE_RELEASE_BEHIND =
  "This server is a release behind and cannot add a suite case yet. Try again after the upgrade.";

/** The filter to the reports the caller filed. */
export const FILED_BY_ME = "Filed by me";

/** What the report dialog says when the report it files cites a schema check result. */
export const CITES_CHECK_RESULT = "This report cites the schema check result on screen.";

/** A value this build has no words for is shown as the server sends it. */
export const kindLabel = (kind: string) => (KIND_LABEL as Record<string, string>)[kind] ?? kind;
export const stateLabel = (state: string) => (STATE_LABEL as Record<string, string>)[state] ?? state;
export const stateTone = (state: string) =>
  (STATE_TONE as Record<string, "neutral" | "info" | "warning">)[state] ?? "neutral";

/** What stands where a report shows no item, or null when it shows one: the report has no
 *  target, or it is about a document whose address the server did not serve this caller. */
export function noItemWords(report: Pick<ReportRow, "target_kind" | "target_key">): string | null {
  if (!report.target_kind) return "No target";
  if (report.target_kind === "document" && !report.target_key) return "A document that is not shown to you";
  return null;
}
