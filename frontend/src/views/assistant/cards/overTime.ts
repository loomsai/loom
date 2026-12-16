// The audit card's "Over time" table as the card keeps it: one row per stored finding code
// with its count on the newest and the first stored day of the window, built from
// `namespace.findings_history`. The card stores this and not the op's answer, which holds
// every code's count on every day: the model stays inside the stored card's bound
// (`CARD_SNAPSHOT_MAX`), so a card restored from History draws its table without a read.
import type { NamespaceFindingsHistory, StoredFindingDay } from "../../../api";

export interface OverTimeRow {
  /** `<source>.<code>`. */
  key: string;
  /** `audit`, `validate` or `worklist`, or a source this build does not know. */
  source: string;
  code: string;
  /** The count on the newest stored day; null when the code did not run that day. */
  newest: number | null;
  /** The count on the first stored day of the window; null when the code did not run that
   *  day, or when the rule changed after it. */
  first: number | null;
  /** `newest - first`; null when either is null, one day is stored, or the rule changed. */
  change: number | null;
  /** The newest day the count rose against the stored day before it. */
  lastRose: string | null;
  /** The newest day, after the first stored day, the code was counted under another rule
   *  version than the stored day before it: the window's counts before it do not compare
   *  with those from it on. */
  ruleChanged: string | null;
  /** The check's sentence, kept for a validation row only: its label shows it. */
  meaning?: string;
}

export interface OverTime {
  scheduled: boolean;
  cadenceSeconds: number;
  windowDays: number;
  /** The stored days in the window. */
  stored: number;
  newestDay: string | null;
  firstDay: string | null;
  /** The days a report did not finish, newest first. */
  incomplete: string[];
  /** The worklist kinds whose stored count the caller is not shown: names, with no count. */
  notShown: string[];
  rows: OverTimeRow[];
}

/** What the audit card's data holds beside the audit's answer: the table, or why the
 *  stored counts were not read. Neither, in front of a server that does not serve them. */
export interface OverTimeRead {
  over_time?: OverTime;
  over_time_unread?: "failed" | "narrowed";
}

const SOURCE_ORDER = ["audit", "validate", "worklist"];

const sourceRank = (source: string) => {
  const at = SOURCE_ORDER.indexOf(source);
  return at < 0 ? SOURCE_ORDER.length : at;
};

/** A key's count on a stored day: the answer leaves a zero out of `counts`, and names the
 *  keys whose rule did not run. */
function countOn(day: StoredFindingDay, key: string): number | null {
  if (Object.hasOwn(day.counts, key)) return day.counts[key];
  return day.not_run.includes(key) ? null : 0;
}

export function overTime(history: NamespaceFindingsHistory): OverTime {
  // The op answers the days newest first.
  const days = history.days;
  const newest = days.at(0) ?? null;
  const first = days.at(-1) ?? null;
  const rows: OverTimeRow[] = [];
  if (newest && first)
    for (const c of history.codes) {
      // Above zero on a stored day of the window.
      if (!days.some((d) => Object.hasOwn(d.counts, c.key))) continue;
      // The first stored day is compared with a day before the window: a change named
      // there precedes every count of the window, which all compare.
      const ruleChanged = days.find((d) => d !== first && d.rule_changed.includes(c.key))?.day ?? null;
      const rose = days.find((d) => d.rose.includes(c.key))?.day ?? null;
      const newestCount = countOn(newest, c.key);
      // A count before a rule change is not compared with one after it.
      const firstCount = ruleChanged === null ? countOn(first, c.key) : null;
      rows.push({
        key: c.key,
        source: c.source,
        code: c.code,
        newest: newestCount,
        first: firstCount,
        change: days.length > 1 && newestCount !== null && firstCount !== null ? newestCount - firstCount : null,
        lastRose: rose !== null && (ruleChanged === null || rose > ruleChanged) ? rose : null,
        ruleChanged,
        ...(c.source === "validate" && c.meaning ? { meaning: c.meaning } : {}),
      });
    }
  rows.sort(
    (a, b) =>
      sourceRank(a.source) - sourceRank(b.source) ||
      // Newest count descending, a code that did not run last.
      (b.newest ?? -1) - (a.newest ?? -1) ||
      (a.code < b.code ? -1 : a.code > b.code ? 1 : 0),
  );
  return {
    scheduled: history.scheduled,
    cadenceSeconds: history.cadence_seconds,
    windowDays: history.window_days,
    stored: days.length,
    newestDay: newest?.day ?? null,
    firstDay: first?.day ?? null,
    incomplete: days.filter((d) => !d.complete).map((d) => d.day),
    notShown: history.not_shown.map((key) => key.replace(/^worklist\./, "")),
    rows,
  };
}
