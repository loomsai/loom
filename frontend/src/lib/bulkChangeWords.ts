// The words of the Memories page's reviewed bulk change (a label, a lock or a lowered
// confidence of the ticked rows) and of what both expiry forms do at expiry.
import { fmtInt } from "./format";

/** The selection bar's action, and why a narrowed token cannot use it. */
export const CHANGE = "Change…";
export const NARROWED_CHANGE =
  "This token is narrowed to one user or session, and Change here needs one that reads the whole namespace. Open the memory to change its tags or lock it.";

/** The three changes, in the order the dialog offers them. */
export const CHANGE_LABEL = "Change";
export const CHANGES = [
  { value: "label", label: "Label" },
  { value: "lock", label: "Lock" },
  { value: "demote", label: "Lower confidence" },
] as const;
export type ChangeAction = (typeof CHANGES)[number]["value"];

/** Each change's words; `what` is the count with its noun ("4 memories"). */
export const CHANGE_WORDS: Record<
  ChangeAction,
  {
    title: (what: string) => string;
    /** In the preview's totals, after the count of rows that would change. */
    will: string;
    /** In the result line, after the counts. */
    did: string;
    outcome: { would_apply: string; applied: string; noop: string };
  }
> = {
  label: {
    title: (what) => `Label ${what}`,
    will: "will be labelled",
    did: "labelled",
    outcome: { would_apply: "Will label", applied: "Labelled", noop: "No change" },
  },
  lock: {
    title: (what) => `Lock ${what}`,
    will: "will be locked",
    did: "locked",
    outcome: { would_apply: "Will lock", applied: "Locked", noop: "No change" },
  },
  demote: {
    title: (what) => `Lower the confidence of ${what}`,
    will: "will be lowered",
    did: "lowered",
    outcome: { would_apply: "Will lower", applied: "Lowered", noop: "No change" },
  },
};

/** What a write did so far: `not` counts the rows refused, failed or not found, `same` the
 *  ones that needed no change. A count of zero gets no sentence. */
export const changeSummary = (did: string, n: { applied: number; of: number; not: number; same: number }) =>
  `${fmtInt(n.applied)} of ${fmtInt(n.of)} ${did}.` +
  (n.not > 0 ? ` ${fmtInt(n.not)} not ${did}.` : "") +
  (n.same > 0 ? ` ${fmtInt(n.same)} needed no change.` : "");

/** The write button; `what` is the count with its noun. */
export const applyTo = (what: string) => `Apply to ${what}`;
/** Why the write is not offered when no previewed row would change. */
export const APPLY_NOTHING = "No selected memory can be changed.";

export const TAGS_LABEL = "Tags (comma-separated)";
export const MODE_LABEL = "Mode";
export const LABEL_MODES = [
  { value: "add", label: "Add" },
  { value: "replace", label: "Replace all", hint: "Every tag on each memory is replaced." },
  { value: "remove", label: "Remove" },
] as const;

export const LOCK_MODES = [
  { value: "read_only", label: "Read-only", hint: "No change and no delete." },
  { value: "no_delete", label: "No delete" },
] as const;
export const LASTS_LABEL = "Lasts";
export const LOCK_LASTS = [
  { value: "unlocked", label: "Until unlocked" },
  { value: "for", label: "For" },
] as const;
/** The duration select's accessible name: it has no visible label beside "For". */
export const LOCK_FOR = "Lock for";
export const LOCK_NOTE = "Only a namespace admin can unlock a memory.";
export const LOCK_REASON_HINT = "A reason is needed. It is stored as each memory's lock reason.";

export const CONFIDENCE_LABEL = "Confidence";
export const DEMOTE_BY = [
  { value: "factor", label: "Multiply by" },
  { value: "delta", label: "Subtract" },
] as const;
export const AMOUNT_LABEL = "Amount";
export const AMOUNT_HINT = "A number from 0.01 to 1.";
export const FLOOR_LABEL = "Not below";
export const FLOOR_HINT = "A number from 0 to 1. No memory ends below it.";
export const DEMOTE_NOTE = "A memory with lower confidence ranks lower in search. It is not deleted.";

/** What Preview still needs of a change. */
export const NO_TAG = "Enter at least one tag.";
export const tooManyTags = (most: number) => `Enter at most ${fmtInt(most)} tags.`;
export const BAD_AMOUNT = "Enter an amount from 0.01 to 1.";
export const BAD_FLOOR = "Enter a number from 0 to 1 for Not below.";

/** The rows' column of a lowering, and a cell: both numbers are the server's. */
export const CONFIDENCE_COLUMN = "Confidence";
export const confidenceMove = (before: number, after: number) => `${before.toFixed(2)} to ${after.toFixed(2)}`;

/** What happens to a memory when it expires: the select's items, each with the line shown
 *  under the select while it is chosen. The first names no action of its own. */
export const AT_EXPIRY = "At expiry";
export const AS_SET = "as_set";
export const AT_EXPIRY_ITEMS = [
  {
    value: AS_SET,
    label: "As set on each memory",
    line: "Each memory does what it is already set to do when it expires. One with nothing set is removed, with the usual restore window.",
  },
  { value: "tombstone", label: "Remove", line: "The memory is removed, with the usual restore window." },
  {
    value: "demote",
    label: "Lower its confidence",
    line: "The memory stays and its confidence is lowered, so it ranks lower in search.",
  },
  {
    value: "anonymize",
    label: "Remove its text",
    line: "The memory's text is replaced by a marker and it leaves search. Its key, tags and dates stay.",
  },
] as const;
/** Under "Expire in" in Expire by filter. */
export const EXPIRE_IN_HINT = "An expired memory is hidden from reads. Until it expires, the expiry can be cleared.";
