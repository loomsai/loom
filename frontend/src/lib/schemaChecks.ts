import type { BadgeState } from "@clickhouse/click-ui/Badge";
import { readSession, writeSession } from "./afterPaint";

// The words of a schema check, one place for the section of a document's preview and of the
// memory drawer and for the Review queue's Schema checks tab. Nothing here is derived: each
// value is the server's, worded.

/** One label per state the server sends (`flows/SchemaCheckPanel.test.tsx` checks these three
 *  tables against the generated SDK's values). */
export const STATE_LABEL: Record<string, string> = {
  passed: "Passed",
  drift: "Drift",
  unable: "Could not check",
  never_run: "Never run",
  out_of_date: "Attached to earlier content",
  missing: "Target missing",
};

/** One label per reason a run could not judge. */
export const REASON_LABEL: Record<string, string> = {
  source_unavailable: "source unavailable",
  access_refused: "access refused",
  grants_unreadable: "the source's grants could not be read",
  timeout: "the source did not answer in time",
  source_removed: "the source's registration was removed",
};

/** One label per finding about a declared object; `type_changed` is followed by the two types. */
export const FINDING_LABEL: Record<string, string> = {
  not_granted: "the source's credential may not read it",
  table_missing: "the table is missing",
  column_missing: "the column is missing",
  type_changed: "the type changed",
};

const STATE_TONE: Record<string, BadgeState> = {
  passed: "success",
  drift: "danger",
  unable: "warning",
  never_run: "neutral",
  out_of_date: "warning",
  missing: "neutral",
};
export const stateTone = (state: string): BadgeState => STATE_TONE[state] ?? "neutral";

/** A state or an outcome in words, with why a run could not judge. A value this build has no
 *  words for is shown as the server sends it. */
export function stateWords(state: string, reason?: string | null): string {
  const label = STATE_LABEL[state] ?? state;
  return state === "unable" && reason ? `${label}: ${REASON_LABEL[reason] ?? reason}` : label;
}

/** What a state without a judgement of the current content means, under its badge. */
export const STATE_NOTE: Record<string, string> = {
  out_of_date:
    "The content changed since this check was attached. It does not run until a namespace admin attaches it to the current content.",
  missing: "The item this check was attached to is no longer content the namespace shares.",
  never_run: "This check has not run on the current content.",
};

/** The states whose judgement is the newest result's, shown with the state. */
export const judged = (state: string) => state === "passed" || state === "drift" || state === "unable";

/** How many declared objects were as declared, after the findings; null when none were. */
export function okLine(okCount: number, findings: number): string | null {
  if (okCount <= 0) return null;
  if (findings === 0)
    return okCount === 1 ? "The one object is as declared." : `All ${okCount} objects are as declared.`;
  return okCount === 1 ? "1 other object is as declared." : `${okCount} other objects are as declared.`;
}

// What the check declares and who attached it, under the section's controls.
export const DECLARES = "Declares";
export const declaredCount = (n: number) => (n === 1 ? "1 column" : `${n} columns`);
export const DECLARED_COLUMNS = "Declared columns";
export const ATTACHED_BY = "Attached by";
export const ATTACHED = "Attached";
/** The control that reports the item with a drift's newest result as evidence. */
export const REPORT_RESULT = "Report this result…";

export const ABSENT = "This server does not serve schema checks.";
export const NO_CHECK = "No schema check is attached.";
export const RUN_OUT_OF_DATE =
  "Attached to earlier content. A namespace admin attaches it to the current content first.";

/** Why Run check waits after the server asked for a pause. */
export const runAgainIn = (seconds: number) => `Run again in ${seconds} ${seconds === 1 ? "second" : "seconds"}.`;

/** Why no check is attached to content the server sent no hash with: a check binds the hash
 *  of the content its admin read. */
export const NO_HASH = "This content takes no check here: the server sent no content hash with it.";

// A 409 on a save: the hash on screen is not the content's any more. The dialog's line says
// to close it first; Keep's is shown in the section, where no dialog is open.
const NOT_SAVED = "This content changed after you opened it, so nothing was saved.";
export const CONTENT_CHANGED = `${NOT_SAVED} Close this dialog, reload the item and attach the check to what it says now.`;
export const KEEP_REFUSED = `${NOT_SAVED} Reload the item and attach the check to what it says now.`;

/** The zero-based row a refused save names, or null when it names none. The server words a
 *  row's refusal `objects[1].column: …`. */
export function rowOfRefusal(message: string): number | null {
  const named = /^objects\[(\d+)\]/.exec(message);
  return named ? Number(named[1]) : null;
}

/** What Detach asks before it sends, in every place that offers it. */
export const detachConfirm = (name: string) => ({
  title: `Detach the schema check of ${name}?`,
  message: "This item will have no schema check. Results already recorded are kept.",
  confirmLabel: "Detach",
  danger: true,
});

// Whether a person keeps the Schema check section open, for a document's preview and the
// memory drawer alike: the next item shows its check without a click. Seven days, as the
// drawer's sections.
const OPEN_KEY = "loom_schema_check_open_v1";
const OPEN_TTL_MS = 7 * 24 * 3600_000;

export const checkSectionOpen = (): boolean => readSession<boolean>(OPEN_KEY, OPEN_TTL_MS) === true;
export const keepCheckSectionOpen = (open: boolean): void => writeSession(OPEN_KEY, open);
