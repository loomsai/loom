// The words of the Regression suites page for a past revision, the draft details, the
// dismissal of drafts, the shared collection it reads and the group of the case form that
// names where a new case came from. The kinds' words are apart, in `suiteCaseWords.ts`,
// which a review loads without this page.
import { fmtInt } from "./format";

const drafts = (n: number) => `${fmtInt(n)} ${n === 1 ? "draft" : "drafts"}`;

/** Whose suites the page shows when it reads a shared collection: the collection's title,
 *  or its address until the title is read. */
export const suitesOf = (name: string) => `Regression suites of ${name}.`;

export const REVISION = "Revision";
/** The suite's newest revision among the select's items. */
export const currentRevision = (n: number) => `${fmtInt(n)} (current)`;
export const showingNewest = (listed: number) => `Showing the newest ${fmtInt(listed)} revisions.`;
export const SHOW_OLDER = "Show older";
export const readOnlyRevision = (n: number, current: number) =>
  `Revision ${fmtInt(n)} of ${fmtInt(current)}. Read-only.`;
export const BACK_TO_CURRENT = "Back to the current revision";
export const noRevision = (n: number) => `This suite has no revision ${fmtInt(n)}.`;
export const revisionUnread = (n: number) => `Revision ${fmtInt(n)} could not be read.`;

export const DETAILS = "Details";
export const detailsOf = (caseId: string) => `Details: ${caseId}`;
export const selectDraft = (caseId: string) => `Select ${caseId}`;
export const SELECT_ALL = "Select all";
export const selectedCount = (n: number) => `${fmtInt(n)} selected`;
export const DISMISS_SELECTED = "Dismiss selected…";
export const dismissTitle = (n: number) => `Dismiss ${drafts(n)}?`;
export const DISMISS_WARNING = "A dismissed draft cannot be brought back.";

/** The most drafts one dismissal names: the bound of `case_ids` on the op. */
export const MAX_DISMISSED = 200;
export const TOO_MANY_SELECTED = `Select at most ${fmtInt(MAX_DISMISSED)} drafts.`;

export const draftsDismissed = (n: number) => `${drafts(n)} dismissed.`;
/** The server found fewer pending drafts than the dismissal named. */
export const draftsPartlyDismissed = (dismissed: number, sent: number) =>
  `${fmtInt(dismissed)} of ${drafts(sent)} dismissed. ${fmtInt(sent - dismissed)} had already been added or dismissed.`;
export const NOTHING_DISMISSED = "Nothing was dismissed.";

// Where a new case came from: the group of the case form, one row a run or a report.
export const CAME_FROM = "Came from (optional)";
export const CAME_FROM_HINT = "Recorded when the case is first published. It cannot be added later.";
export const ORIGIN_KINDS = [
  { value: "run", label: "Run" },
  { value: "report", label: "Report" },
] as const;
export const ORIGIN_ID_LABEL = { run: "Run id", report: "Report id" } as const;
export const entryLabel = (n: number) => `Entry ${fmtInt(n)}`;
export const removeEntry = (n: number) => `Remove entry ${fmtInt(n)}`;
export const ADD_ANOTHER = "Add another";
export const tooManyOrigins = (max: number) => `A case names at most ${fmtInt(max)} runs and reports.`;
/** What a row says of an id the server would refuse. */
export const RUN_ID_NAMES_REPORT = "A run id cannot start with report:. Choose Report for a report.";
export const REPORT_ID_SHAPE = "Enter the report's id: 32 characters, 0 to 9 and a to f.";
