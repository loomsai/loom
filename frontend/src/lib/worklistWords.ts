// The words of the worklist card's notes and cut list, and of the audit card's Over time window.
import type { WorklistKind } from "../api";
import { fmtInt } from "./format";

export const LIST_ALL = "List all";
export const RETRY = "Retry";

/** The buttons' accessible names: a card can hold one for each kind. */
export const listAllName = (label: string) => `${LIST_ALL}: ${label}`;
export const retryName = (label: string) => `${RETRY}: ${label}`;

/** How many of a kind wait, as the server counted them: a capped kind's total is a floor. */
export const totalWords = (kind: Pick<WorklistKind, "total" | "capped">) =>
  kind.capped ? `at least ${fmtInt(kind.total)}` : fmtInt(kind.total);

/** `n` is the rows on screen; `total` is `totalWords`. */
export const showing = (n: number, total: string) => `Showing ${fmtInt(n)} of ${total}`;

/** A kind listed at the op's largest limit with more waiting: no read reaches the rest. */
export const showingFirst = (n: number, total: string) =>
  `Showing the first ${fmtInt(n)} of ${total}. Settle these to list the rest.`;

export const REST_UNREAD = "The rest could not be read.";

/** The card's status line for an answer that lists nothing and carries a note. */
export const NOTHING_IN_WHAT_WAS_READ = "Nothing waits in what was read.";

/** The end of the card's live line for an answer that carries a note. */
export const PART_MISSING = "part of the answer is missing";

/** The state of a draft an admin has not decided: a drafted answer, a suite's draft cases. */
export const WAITING_FOR_REVIEW = "Waiting for review";

/** The kind of the regression suites whose draft cases wait: its heading, and the
 *  accessible name of a row's link to its suite. */
export const SUITE_DRAFTS = "Draft suite cases";
export const openSuiteName = (suite: string) => `Open the suite ${suite} on Regression suites`;

/** The audit card's second select: its label, its accessible name and an option. */
export const OVER_TIME = "Over time";
export const OVER_TIME_WINDOW = "Over time window";
export const daysLabel = (n: number) => `${fmtInt(n)} days`;
