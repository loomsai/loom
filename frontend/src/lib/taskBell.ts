// What the header bell computes from `task.counts`. Its own module so the shell (index
// chunk) carries these functions and not the board's whole vocabulary in `lib/tasks.ts`.
// What only the bell's list or the Tasks page reads loads with them: `lib/taskBellList.ts`
// and `questionCounts` (`lib/questions.ts`).
// A count row is summed, never keyed: `for_me` splits one inbox × status group into two rows.
import type { InboxCount, QuestionCountRow } from "../api/tasks";

/** A question inbox's name starts with this (`server/tasks/domain/questions.py`). */
export const QUESTION_INBOX_PREFIX = "questions-";

export const isQuestionInbox = (inbox: string) => inbox.startsWith(QUESTION_INBOX_PREFIX);

/** A task that waits on a person: a review item in triage, or one blocked on a human. A
 *  question is counted as a question, never twice. */
export function waitsOnPerson(c: InboxCount): boolean {
  if (isQuestionInbox(c.inbox)) return false;
  return c.status === "triage" || (c.status === "blocked" && c.blocked_on === "human");
}

/** The bell's two task parts over the namespace's inboxes: review items in triage, and
 *  tasks blocked on a person. A task blocked on its sender or an external event waits on
 *  someone else and is not counted. */
export function bellParts(counts: readonly InboxCount[]): { triage: number; blocked: number } {
  let triage = 0;
  let blocked = 0;
  for (const c of counts) {
    if (!waitsOnPerson(c)) continue;
    if (c.status === "triage") triage += c.n;
    else blocked += c.n;
  }
  return { triage, blocked };
}

/** The open questions for the caller among `task.counts`' `questions` rows: the bell's
 *  third part. */
export function questionsForMe(rows: readonly QuestionCountRow[]): number {
  return rows.reduce((n, r) => n + (r.for_me ? r.n : 0), 0);
}

const counted = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** The bell's accessible name: "2 questions for you, 1 task in triage, 1 task blocked on a
 *  person", each part only when there is one; "Tasks waiting for a person" with none. */
export function bellLabel(p: { triage: number; blocked: number }, questionsForMe: number): string {
  const parts = [
    questionsForMe > 0 ? counted(questionsForMe, "question for you", "questions for you") : "",
    p.triage > 0 ? counted(p.triage, "task in triage", "tasks in triage") : "",
    p.blocked > 0 ? counted(p.blocked, "task blocked on a person", "tasks blocked on a person") : "",
  ].filter(Boolean);
  return parts.length > 0 ? parts.join(", ") : "Tasks waiting for a person";
}
