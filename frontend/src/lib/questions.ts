// A question an agent asked a person: its brief as the Tasks page draws it, whom it is for,
// what an answer to it does, and the way to it from the bell, the run detail and the board.
// Apart from lib/tasks.ts, so the Runs chunk links a question without the board's vocabulary.
import type { QuestionStatus } from "../api";
import type { QuestionCountRow, TaskListRow, TaskRow } from "../api/tasks";
import { parseChTime } from "./chTime";
import { actorName } from "./grantSubject";
import { isRecord } from "./guards";
import { questionFor } from "./runWords";
import { savePick, useStore } from "./state";
import { questionsForMe } from "./taskBell";

/** A question's task kind (`server/tasks/domain/questions.py`). */
export const QUESTION_KIND = "question";

/** The prefix of the `data-focus-key` on an open task's title: the arrival after a link to a
 *  question focuses that question's panel. */
export const TASK_PANEL_FOCUS = "task-panel:";

export interface QuestionOption {
  id: string;
  label: string;
  why: string;
}

/** A question's brief (`brief.v === 1`, written by `question.ask`). */
export interface QuestionBrief {
  question: string;
  context: string;
  options: QuestionOption[];
  recommended: string;
  recommendedReason: string;
  links: { files: string[]; prNumber: number; urls: string[] };
  runId: string;
  runNamespace: string;
  addressedTo: string;
  askedVia: string;
}

const text = (v: unknown) => (typeof v === "string" ? v : "");
const texts = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);

function option(v: unknown): QuestionOption | null {
  if (!isRecord(v) || typeof v.id !== "string" || !v.id || typeof v.label !== "string") return null;
  return { id: v.id, label: v.label, why: text(v.why) };
}

/** The brief, or null unless it is version 1 with at least two options whose ids are
 *  distinct strings: a panel then says it cannot read the question, and offers no answer. */
export function questionBrief(brief: Record<string, unknown> | null | undefined): QuestionBrief | null {
  if (!isRecord(brief) || brief.v !== 1 || !Array.isArray(brief.options)) return null;
  const options = brief.options.map(option);
  if (options.length < 2 || options.some((o) => o === null)) return null;
  const valid = options as QuestionOption[];
  if (new Set(valid.map((o) => o.id)).size !== valid.length) return null;
  const links = isRecord(brief.links) ? brief.links : {};
  return {
    question: text(brief.question),
    context: text(brief.context),
    options: valid,
    recommended: text(brief.recommended),
    recommendedReason: text(brief.recommended_reason),
    links: {
      files: texts(links.files),
      prNumber: typeof links.pr_number === "number" ? links.pr_number : 0,
      urls: texts(links.urls),
    },
    runId: text(brief.run_id),
    runNamespace: text(brief.run_namespace),
    addressedTo: text(brief.addressed_to),
    askedVia: text(brief.asked_via),
  };
}

// The answer notes of tests/fixtures/run_words.json, which the CLI prints too.
const FINAL = "An answer can't be changed once it is sent.";
const REUSED_FOR_ANYONE = "Later questions like this one will be answered with your choice, without asking anyone.";
const REUSED_FOR_YOU = "Later questions to you like this one will be answered with your choice, without asking you.";

/** The dialog's line for a teammate's question: the answer settles no later question. */
export function notReusedNote(addressedTo: string): string {
  return `Your answer unblocks ${actorName(addressedTo)}'s agent. It is not reused for later questions. ${FINAL}`;
}

/** The dialog's line when the answer becomes a precedent: a person's answer to a question for
 *  anyone, or to one for that person, settles later similar questions without asking. Null
 *  for a question for someone else (the dialog shows `notReusedNote`). The addressee is
 *  compared in one spelling, as the server's settle rule does. */
export function reuseNote(addressedTo: string, subject: string): string | null {
  const whom = questionFor(addressedTo, subject);
  if (whom === "For anyone") return `${REUSED_FOR_ANYONE} ${FINAL}`;
  if (whom === "For you") return `${REUSED_FOR_YOU} ${FINAL}`;
  return null;
}

/** The question's status as `question.ask` answers it, from its task. A question past its
 *  deadline stays open, and reads expired. */
export function questionState(
  t: Pick<TaskRow, "status" | "deadline"> & { outcome?: Record<string, unknown> },
  now: number,
): QuestionStatus {
  switch (t.status) {
    case "done":
      return t.outcome?.settled_by_precedent === true ? "settled_by_precedent" : "answered";
    case "cancelled":
    case "wont_do":
    case "failed":
      return "dismissed";
    default: {
      const deadline = parseChTime(t.deadline);
      return deadline && deadline.getTime() <= now ? "expired" : "open";
    }
  }
}

/** Switches the dashboard to `namespace` as the namespace picker does; true when it did. */
function switchNamespace(namespace: string): boolean {
  const { identity, setIdentity } = useStore.getState();
  if (!identity || !namespace || namespace === identity.namespace) return false;
  setIdentity({ ...identity, namespace });
  savePick(namespace);
  return true;
}

/** Opens a question on the Tasks page, in its inbox's namespace: a switch first when that is
 *  not the page's. The arrival focuses the question's panel. `back` offers the way back,
 *  kept only when no switch happened. */
export function openQuestion(namespace: string, inbox: string, taskId: string, back?: string): void {
  const elsewhere = switchNamespace(namespace);
  useStore.getState().navigate("tasks", {
    query: { inbox, task: taskId },
    arriveFocus: TASK_PANEL_FOCUS + taskId,
    ...(back && !elsewhere ? { back } : {}),
  });
}

/** Opens a question inbox of another namespace on the Tasks page (the questions tile). */
export function openQuestionInbox(namespace: string, inbox: string): void {
  switchNamespace(namespace);
  useStore.getState().navigate("tasks", { query: { inbox } });
}

/** A question inbox's two reads as one list: the open and the closed versions of a question
 *  answered between the reads are one row, the closed one (a question only closes). */
export function mergeQuestionReads(open: readonly TaskListRow[], closed: readonly TaskListRow[]): TaskListRow[] {
  const closedIds = new Set(closed.map((r) => r.task_id));
  return [...open.filter((r) => !closedIds.has(r.task_id)), ...closed];
}

export interface QuestionInboxCount {
  namespace: string;
  inbox: string;
  forMe: number;
  all: number;
  oldestForMe: string | null;
}

export interface QuestionCounts {
  forMe: number;
  all: number;
  oldestForMe: string | null;
  /** Inboxes with a question for the caller first, then the oldest question first. */
  inboxes: QuestionInboxCount[];
}

const older = (a: string | null, b: string | null) => (a && (!b || a < b) ? a : b);
/** The older time first, none last. */
const byAge = (a: string | null, b: string | null) => (a === b ? 0 : a === null ? 1 : b === null ? -1 : a < b ? -1 : 1);

/** The open questions of `task.counts`' `questions` rows, per namespace and inbox: the page's
 *  tile and the bell's list. `for_me` splits an inbox into two rows, which are summed. */
export function questionCounts(rows: readonly QuestionCountRow[]): QuestionCounts {
  const by = new Map<string, QuestionInboxCount>();
  for (const r of rows) {
    const key = `${r.namespace}\u0000${r.inbox}`;
    let q = by.get(key);
    if (!q) {
      q = { namespace: r.namespace, inbox: r.inbox, forMe: 0, all: 0, oldestForMe: null };
      by.set(key, q);
    }
    q.all += r.n;
    if (r.for_me) {
      q.forMe += r.n;
      q.oldestForMe = older(r.oldest, q.oldestForMe);
    }
  }
  const inboxes = [...by.values()].sort(
    (a, b) => Number(b.forMe > 0) - Number(a.forMe > 0) || byAge(a.oldestForMe, b.oldestForMe),
  );
  return {
    forMe: questionsForMe(rows),
    all: inboxes.reduce((n, q) => n + q.all, 0),
    oldestForMe: inboxes.reduce<string | null>((o, q) => older(q.oldestForMe, o), null),
    inboxes,
  };
}
