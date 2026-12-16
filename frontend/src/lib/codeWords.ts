// The words of a repository's pull requests on the dashboard: the Catch up tab, the review
// brief drawer and the Why panel. `PR_HISTORY_OFF`, `NOT_INDEXED`, the why causes and the
// fallback are those of tests/fixtures/code_words.json, which `loom why` and
// `loom catch-up` print too; codeWords.test.ts holds each to the fixture.
import type { CatchUpRememberCause, CatchUpResponse, CatchUpScope, ReadingStep } from "../api";
import { utcDay } from "./format";

export const PR_HISTORY_OFF =
  "PR history is off on this deployment: an operator sets LOOM_CODE_PR_HISTORY_ENABLED=true.";
export const NOT_INDEXED =
  "This repository is not indexed on this Loom: add it with Add repository on the Repositories page.";

/** What a catch-up's scope kind reads as: "folder server/tasks/". */
export const SCOPE_WORDS: Record<CatchUpScope["kind"], string> = {
  prefix: "folder",
  path: "file",
  symbol: "symbol",
};

/** The Catch up tab's first line: where the list starts and what it read. `commit` is the
 *  commit the reader named, for a list read from one. */
export function sinceHeader(
  resolved: CatchUpResponse["since_resolved"],
  sinceAt: string,
  commit: string,
  scope: CatchUpScope,
  receipts: "on" | "off" | undefined,
): string {
  const at = utcDay(sinceAt);
  const what = `${SCOPE_WORDS[scope.kind]} ${scope.value}`;
  switch (resolved) {
    case "receipt":
      return `Since ${at} (your last catch-up), ${what}`;
    case "commit":
      return `Since commit ${commit.slice(0, 7)} (${at}), ${what}`;
    case "date":
      return `Since ${at}, ${what}`;
    default: {
      const why =
        receipts === "off"
          ? "catch-up positions are not saved on this deployment"
          : "no catch-up of yours here in the last 190 days";
      return `Since ${at}, the last 30 days (${why}), ${what}`;
    }
  }
}

export const nothingSince = (day: string) => `Nothing merged here since ${day}`;

/** A list cut at its page: what Mark as caught up does, before the link to the next page. */
export const truncationLead = (n: number, lastPr: number) =>
  `Showing the oldest ${n} PRs. Mark as caught up to continue after PR #${lastPr}, or`;
export const showNext = (n: number) => `show the next ${n}`;

export const markedCaughtUp = (pr: number) => `Marked as caught up to PR #${pr}`;

export const notInHistory = (n: number) => `PR #${n} is not in this repository's PR history.`;
export const headNotInMirror = (n: number) =>
  `PR #${n}'s latest commit is not in Loom's copy of the repository yet; try again after the next sync.`;

export const REMEMBER_WORDS: Partial<Record<CatchUpRememberCause, string>> = {
  receipts_off: "Your catch-up position can't be saved: read receipts are off on this deployment.",
  replicas_behind: "Your catch-up position wasn't saved yet: try again in a minute.",
  already_past: "Your catch-up position is already past these PRs, so it stays.",
  write_failed: "Your catch-up position couldn't be saved. Try again.",
};

/** Why Mark as caught up kept no position; never empty. */
export function rememberWords(cause: string): string {
  return REMEMBER_WORDS[cause as CatchUpRememberCause] ?? "Your catch-up position wasn't saved.";
}

export const WHY_FALLBACK = "Loom could not tell which change wrote these lines.";

/** Each `code.why` cause a person can act on or should know; any other reads
 *  `WHY_FALLBACK`. */
export const WHY_CAUSE_WORDS: Record<string, string> = {
  pr_history_off: PR_HISTORY_OFF,
  repo_not_indexed: NOT_INDEXED,
  range_past_end: "These lines are past the end of the file at the indexed commit.",
  blame_timed_out: "Reading the history of these lines took too long. Try fewer lines.",
  window_unresolved: "Loom could not tell which merges to read for these lines.",
  line_changed_since_at: "These lines changed after the commit they were read at.",
  no_ledger: "PR history has recorded no merged pull request yet.",
  path_not_at_head: "This file is not at the indexed commit.",
  before_pr_history: "These lines were last changed before Loom's PR history begins.",
};

/** The sentences of an `unknown` verdict: each known cause's, then `WHY_FALLBACK` once for
 *  any number of causes with no words, so the panel is never empty. Causes about parts of
 *  the answer (`links_unread` and the like) say nothing of who wrote the lines. */
export function whyCauseLines(causes: readonly string[]): string[] {
  const lines = causes.flatMap((c) => (WHY_CAUSE_WORDS[c] ? [WHY_CAUSE_WORDS[c]] : []));
  return lines.length < causes.length || lines.length === 0 ? [...lines, WHY_FALLBACK] : lines;
}

export const WHY_OPEN_PR = "Why is shown for merged PRs.";
export const TRY_AFTER_UPGRADE = "Try again after the upgrade.";
export const WHY_NEEDS_NEWER = `Why needs a newer server. ${TRY_AFTER_UPGRADE}`;
/** The title of the Catch up tab on a server without `code.catch_up`, over `TRY_AFTER_UPGRADE`. */
export const CATCH_UP_NEEDS_NEWER = "Catch up needs a newer server";
export const PICK_SCOPE = "Pick a folder, file or symbol to see what merged there.";
export const PICK_DATE = "Pick a date to see what merged since then.";
export const PICK_COMMIT = "Enter a commit of 7 to 40 hex characters to see what merged since then.";

/** "Lines 40–60 at the indexed commit": where the head holds lines it moved. */
export const mappedLines = (start: number, end: number) =>
  `${start === end ? `Line ${start}` : `Lines ${start}–${end}`} at the indexed commit`;

/** "2 checks passed, 1 failed"; "" for none. */
export function checksSummary(c: { passed: number; failed: number }): string {
  const parts = [
    c.passed > 0 ? `${c.passed} ${c.passed === 1 ? "check" : "checks"} passed` : "",
    c.failed > 0 ? `${c.failed} failed` : "",
  ].filter(Boolean);
  if (parts.length === 1 && c.failed > 0) return `${c.failed} ${c.failed === 1 ? "check" : "checks"} failed`;
  return parts.join(", ");
}

/** "called from 12 places" after a changed caller's name. */
export const calledFrom = (n: number) => `called from ${n} ${n === 1 ? "place" : "places"}`;

/** What a step is in the walk: its words, the name of its first caller (drawn in mono) and
 *  what follows that name. A callee with no caller listed reads "Called by an earlier step":
 *  depth first can come back to a sibling, so "the step above" could be false. */
export function stepRoleWords(step: Pick<ReadingStep, "role" | "called_by">): {
  lead: string;
  name: string;
  rest: string;
} {
  if (step.role === "entry") return { lead: "Entry point", name: "", rest: "" };
  if (step.role === "test") return { lead: "Test", name: "", rest: "" };
  const [first, ...more] = step.called_by;
  if (!first) return { lead: "Called by an earlier step", name: "", rest: "" };
  return { lead: "Called from ", name: first, rest: more.length > 0 ? ` and ${more.length} more` : "" };
}

export const STORED_ORDER =
  "Steps are in the order the brief stores them: this server does not order them for reading yet.";

/** The pull request number `text` names (an address's `?pr=`, a typed number), or 0 when it
 *  names none. */
export function prNumberOf(text: string): number {
  const t = text.trim();
  return /^\d+$/.test(t) && Number(t) > 0 && Number.isSafeInteger(Number(t)) ? Number(t) : 0;
}
