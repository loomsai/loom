// The header bell's one read of the task inbox plane. Apart from `api/tasks.ts`, which
// re-exports it: a module rides in one chunk, and the bell loads at boot, so the bell
// importing the board's client would put all of it in the boot chunk.
import { post } from "../api";
import { shared } from "../lib/sharedReads";
import type { Caller, InboxCount, QuestionCountRow } from "./tasks";

const UI_AGENT = "loom-ui";

/** A task call's body: the caller's own `(org, namespace)` and the dashboard as the agent. */
export function body(id: Caller, extra: object): Record<string, unknown> {
  return { org: id.org, namespace: id.namespace, agent: UI_AGENT, ...extra };
}

/** What `task.counts` answers: the namespace's counts per inbox × status (numbers, never rows),
 *  and the open questions of the named namespaces. */
export interface TaskCounts {
  counts: InboxCount[];
  questions: QuestionCountRow[];
  /** The question namespaces the server read; one the caller cannot read is missing. */
  questionNamespacesRead: string[];
  ignoredArgs: string[];
}

/** Counts every inbox owned by `namespace`; with `questionNamespaces`, also the open
 *  questions of those namespaces, in the same call. */
export async function taskCounts(
  id: Caller,
  opts: { questionNamespaces?: readonly string[] } = {},
): Promise<TaskCounts> {
  const names = opts.questionNamespaces ?? [];
  const out = await post<{
    counts?: InboxCount[];
    questions?: QuestionCountRow[];
    question_namespaces_read?: string[];
    ignored_args?: string[];
  }>(
    "/v1/task.counts",
    // Sent only when non-empty: a server a release behind names a sent field in ignored_args.
    body(id, names.length > 0 ? { question_namespaces: names } : {}),
  );
  return {
    counts: out.counts ?? [],
    questions: out.questions ?? [],
    questionNamespacesRead: out.question_namespaces_read ?? [],
    ignoredArgs: out.ignored_args ?? [],
  };
}

/** The shared read's key; without `fleet`, the prefix of every fleet's key for `id`. */
export function taskCountsKey(id: Caller, fleet?: readonly string[]): string {
  const prefix = `task_counts:${id.org}/${id.namespace}|`;
  return fleet ? prefix + fleet.join(",") : prefix;
}

/** One `task.counts` per caller and fleet for every asker within 55 s: the bell, the Tasks
 *  page's rail and its questions tile read the same answer. */
export function sharedTaskCounts(id: Caller, fleet: readonly string[]): Promise<TaskCounts> {
  return shared(taskCountsKey(id, fleet), 55_000, () => taskCounts(id, { questionNamespaces: fleet }));
}
