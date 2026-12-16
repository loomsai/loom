import type { BadgeState } from "@clickhouse/click-ui/Badge";
import { absoluteTime, displayAgent, fmtInt } from "./format";

// The words every surface that shows what was recorded at another time shares: the
// control, a key read at a time, and what a run was served.

/** The answer without `coverage` is today's row from a server that did not read the time
 *  fields: it is an error, never shown as the value of then. */
export const NOT_ANSWERED =
  "The server did not answer for the time asked: its answer carries no coverage. Nothing is shown; try again.";

/** What a text of then reads as against today, as a badge. The server derives the word. */
export const SINCE: Record<string, { text: string; state: BadgeState }> = {
  current: { text: "unchanged since", state: "success" },
  changed: { text: "changed since", state: "warning" },
  deleted: { text: "deleted since", state: "danger" },
};

/** What stands in for a text a later deletion withholds. */
export const WITHHELD_WORDS = "The text matches a deletion and is not shown.";

// The History section of the memory drawer: its labels, its lines under a version and the
// sentences of its paging, restore, redact and amend.

/** The label of the newest version of a key. */
export const CURRENT_LABEL = "Current";

/** How the History list names a version: the head is the current one, and any other is
 *  named by when it was written (the key's first write where the row carries no own time).
 *  `memory.history` serves no ordinal, so none is shown. */
export function versionLabel(row: { written_at?: string | null; created_at?: string | null }, isHead: boolean): string {
  return isHead ? CURRENT_LABEL : absoluteTime(row.written_at || row.created_at);
}

/** A version inside a sentence, from its label. */
export function versionPhrase(label: string): string {
  return label === CURRENT_LABEL ? "the current version" : `the version of ${label}`;
}

/** The checkbox that ticks a version for the comparison. */
export const compareLabel = (label: string) => `Compare ${label}`;

/** The header's count, shown only when every version is loaded. */
export const versionCount = (n: number) => `${n} versions`;

/** Beside the control that reaches the rest, while older versions are left. */
export const newestShown = (n: number) => (n === 1 ? "Showing the newest version" : `Showing the newest ${n} versions`);

export const SHOW_OLDER = "Show older versions";
export const RETRY_OLDER = "Retry";
export const OLDER_FAILED = "Older versions could not be read.";

/** Where the start of a version's period comes from, as `valid_basis` names it. */
export const BASIS_WORDS: Record<string, string> = {
  stated: "date stated",
  first_write: "counted from its first write",
  anchor: "the event date it carries",
};

/** The period a text holds for, or null when the server answered neither end. A null start
 *  beside an end is a text that held from an unknown time. */
export function holdsLine(row: {
  valid_from?: string | null;
  valid_basis?: string | null;
  valid_to?: string | null;
}): string | null {
  const { valid_from: from, valid_to: to } = row;
  if (!from) return to ? `Holds from an unknown time to ${absoluteTime(to)}` : null;
  const basis = BASIS_WORDS[row.valid_basis ?? ""];
  const start = `Holds from ${absoluteTime(from)}${basis ? ` (${basis})` : ""}`;
  return to ? `${start} to ${absoluteTime(to)}` : start;
}

/** The mark of a version that corrects a past period. */
export const AMENDED_PERIOD = "Amended period";

/** The stored reason of an expiry that anonymized the row; a reason may follow a bar. */
const EXPIRY_MARKER = "expired:anonymize";

/** Why a version was redacted, from the stored text: `<reason>|<actor>` for a redaction a
 *  caller asked for, the expiry marker (with or without `|<reason>`) for one an expiry
 *  made. The actor is not shown; null when no reason is left to show. */
export function redactionLine(reason: string | null | undefined): string | null {
  const stored = reason ?? "";
  if (stored === EXPIRY_MARKER || stored.startsWith(`${EXPIRY_MARKER}|`)) {
    const why = stored.slice(EXPIRY_MARKER.length + 1);
    return `Redacted: removed when the memory expired${why ? ` (${why})` : ""}`;
  }
  const bar = stored.lastIndexOf("|");
  const text = bar < 0 ? stored : stored.slice(0, bar);
  return text ? `Redacted: ${text}` : null;
}

export const retiredLine = (retiredAt: string) => `Retired ${absoluteTime(retiredAt)}`;

export const RESTORE_TITLE = "Restore this version";
export const restoreDescription = (phrase: string, memoryKey: string) =>
  `The text of ${phrase} becomes the current value of ${memoryKey}. A new version is written with it; nothing is deleted.`;
export const restoredToast = (phrase: string) => `Restored ${phrase} as a new version`;
export const restoreUnpinFirst = (phrase: string) =>
  `Nothing was restored. Unpin this memory, then use Edit to save the text of ${phrase}.`;
export const restoreByEdit = (phrase: string) =>
  `Nothing was restored. Use Edit to save the text of ${phrase} instead.`;

export const REDACT_TITLE = "Redact this version";
/** The confirmation's sentence, around the memory key it names. */
export const redactIntro = (phrase: string): [string, string] => [
  `The value of ${phrase} of `,
  " is scrubbed for good; the version and its audit row stay. Decision records and cached answers made from this version are removed with it.",
];
export const REDACT_NO_VERSION = "This version carries no exact version number. Nothing was redacted.";
export const REDACT_LIVE = "This is the live version: edit or delete the memory instead. Nothing was redacted.";
export const REDACT_GONE = "This version is no longer recorded. Nothing was redacted.";

const counted = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** What a redaction did: the version, then what went with it. A count the answer leaves
 *  out is zero, and a zero is not named. */
export function redactedToast(
  phrase: string,
  removed: { records_deleted?: number; cache_rows_deleted?: number; precedent_rows_deleted?: number },
): string {
  const parts = [
    [removed.records_deleted ?? 0, "decision record", "decision records"] as const,
    [removed.cache_rows_deleted ?? 0, "cached answer", "cached answers"] as const,
    [removed.precedent_rows_deleted ?? 0, "precedent", "precedents"] as const,
  ]
    .filter(([n]) => n > 0)
    .map(([n, one, many]) => counted(n, one, many));
  return `Redacted ${phrase}.${parts.length ? ` Also removed: ${parts.join(", ")}.` : ""}`;
}

/** After an amend: where the current text now starts, when it states a start. */
export const amendedToast = (headValidFrom: string | null | undefined) =>
  headValidFrom ? `Amended. The current value now holds from ${absoluteTime(headValidFrom)}.` : "Amended.";
export const AMEND_STALE =
  "This memory changed while you edited. Read the new value, then amend again. Nothing was saved.";
export const AMEND_OP_ABSENT =
  "This server is a release behind and cannot correct a past period yet. Try again after the upgrade. Nothing was saved.";

// The Definitions tab at a record time: the list is of then and takes no edit.

/** Above the list while a record time is chosen; `time` is the text in the address. */
export const definitionsAtLine = (time: string) => `Definitions as recorded at ${time}. Editing is off.`;

/** Why an edit control is off while the page shows the past. */
export const RETURN_TO_TODAY = "Return to today to edit.";

/** Under the heading of the differing names, which are read at no time. */
export const TODAYS_NAMES = "Today's names and definitions, not those of the time asked.";

export const NO_DEFINITIONS_THEN = "No definition was shared in this namespace at that time.";

// The Records table at a time.

/** The column that says when the version of each record was recorded. */
export const RECORDED = "Recorded";

/** The mark of a record that states no date: its period is counted from its first write. */
export const NO_STATED_DATE = "no stated date";

// The change list's filters, its count and its empty sentence.

export const UNTIL = "Until";
export const AGENT = "Agent";
export const EVERY_AGENT = "Every agent";

/** Beside Load more: the rows listed, of the changed keys the read may list. */
export const showingLine = (n: number, total: number) => `Showing ${fmtInt(n)} of ${fmtInt(total)}`;

/** The change list with no row, naming what narrowed the read: one agent, the kinds
 *  pressed, and an end to the period. */
export function noChangeLine({
  agent,
  kinds,
  bounded,
}: {
  agent: string | null;
  kinds: boolean;
  bounded: boolean;
}): string {
  const whose = agent ? ` of ${displayAgent(agent)}` : "";
  const how = kinds ? " in one of the chosen ways" : "";
  return `No key${whose} changed${how} in this namespace${bounded ? " in that period." : " after that time."}`;
}
