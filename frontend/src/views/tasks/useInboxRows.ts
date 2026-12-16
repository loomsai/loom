import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";
import { listTasks, QUESTION_LIST_FIELDS, type Caller, type TaskListRow, type TaskRow } from "../../api/tasks";
import { useVisiblePoll } from "../../lib/hooks";
import { QUESTION_KIND, mergeQuestionReads } from "../../lib/questions";
import { setViewParam } from "../../lib/state";
import { isQuestionInbox } from "../../lib/taskBell";
import { CLOSED_STATUSES, OPEN_STATUSES } from "../../lib/tasks";

// A question inbox's two reads: its open questions in the queue order, and its most
// recently asked closed ones. A closed question stays in its inbox, so one read in the
// queue order would push a new open question past the limit once 200 have been asked.
const OPEN_LIMIT = 200;
export const CLOSED_QUESTIONS = 50;

export type QuestionScope = "for_me" | "all";

interface InboxRead {
  tasks: TaskListRow[];
  /** The open read held more than it returned. */
  truncated: boolean;
  /** The closed questions read held more than it returned. */
  closedCut: boolean;
  ignored: string[];
}

/** One inbox's rows: a question inbox's open and closed questions, read apart and merged;
 *  any other inbox's one read in the queue order. */
function readInbox(caller: Caller, inbox: string, forMe: boolean): Promise<InboxRead> {
  if (!isQuestionInbox(inbox))
    return listTasks(caller, { inbox, limit: 200 }).then((r) => ({
      tasks: r.tasks,
      truncated: r.truncated,
      closedCut: false,
      ignored: r.ignoredArgs,
    }));
  const fields = QUESTION_LIST_FIELDS;
  return Promise.all([
    listTasks(caller, { inbox, statuses: [...OPEN_STATUSES], forMe, limit: OPEN_LIMIT, fields }),
    listTasks(caller, {
      inbox,
      statuses: [...CLOSED_STATUSES],
      newestFirst: true,
      forMe,
      limit: CLOSED_QUESTIONS,
      fields,
    }),
  ]).then(([open, closed]) => ({
    tasks: mergeQuestionReads(open.tasks, closed.tasks),
    truncated: open.truncated,
    closedCut: closed.truncated,
    ignored: [...open.ignoredArgs, ...closed.ignoredArgs],
  }));
}

export interface InboxRows {
  /** Null while the picked inbox's first read is out. */
  rows: TaskListRow[] | null;
  setRows: Dispatch<SetStateAction<TaskListRow[] | null>>;
  /** The `picked` value the rows were read for. */
  rowsFor: string | null;
  /** An inbox held more than its first 200 tasks. */
  truncated: boolean;
  /** A question inbox held more closed questions than the 50 read. */
  closedCut: boolean;
  /** The server listed every question, not only the viewer's (a release behind). */
  forMeIgnored: boolean;
  /** The first read failed: the list's error state. */
  rowsError: unknown;
  /** A later read failed: the rows stay, with a line that says so. */
  refreshError: unknown;
  refresh: () => void;
  /** Keeps a question this page closed in the rows until another inbox is picked. */
  keepClosed: (t: TaskRow) => void;
  /** Another inbox was picked: the rows read for it hold only what its reads return. */
  forgetClosed: () => void;
  /** A namespace switch: no rows, and a read in flight lands nowhere. */
  reset: () => void;
}

/**
 * The rows of the picked inbox (`targets`: every inbox under All inboxes), read on a pick,
 * again after a change and every minute while the tab is visible. A new pick shows the
 * skeleton; a merged inbox list or another question scope reads the same inbox again in
 * place. Only the latest read writes the rows: picking B while A's read (or A's poll) is
 * in flight drops A's answer. A failed read after a good one keeps the rows.
 *
 * A question this page answered or dismissed stays, closed, though the closed read (the
 * most recently asked) no longer returns it: Waiting lists the oldest question first, so
 * the one a person answers is often old.
 */
export function useInboxRows({
  caller,
  picked,
  targets,
  questionScope,
}: {
  caller: Caller;
  picked: string | null;
  targets: readonly string[];
  questionScope: QuestionScope;
}): InboxRows {
  const [rows, setRows] = useState<TaskListRow[] | null>(null);
  const [rowsFor, setRowsFor] = useState<string | null>(null);
  const [truncated, setTruncated] = useState(false);
  const [closedCut, setClosedCut] = useState(false);
  const [forMeIgnored, setForMeIgnored] = useState(false);
  const [rowsError, setRowsError] = useState<unknown>(null);
  const [refreshError, setRefreshError] = useState<unknown>(null);
  const rowsNow = useRef(rows);
  rowsNow.current = rows;
  const seq = useRef(0);
  const justClosed = useRef(new Map<string, TaskListRow>());

  const refresh = useCallback(() => {
    if (!picked || targets.length === 0) return;
    const mine = ++seq.current;
    const forMe = questionScope === "for_me";
    Promise.all(targets.map((inbox) => readInbox(caller, inbox, forMe)))
      .then((results) => {
        if (mine !== seq.current) return;
        const fresh = results.flatMap((r) => r.tasks);
        const have = new Set(fresh.map((r) => r.task_id));
        const kept = [...justClosed.current.values()].filter((r) => !have.has(r.task_id) && targets.includes(r.inbox));
        setRows(kept.length > 0 ? [...fresh, ...kept] : fresh);
        setRowsFor(picked);
        setTruncated(results.some((r) => r.truncated));
        setClosedCut(results.some((r) => r.closedCut));
        setForMeIgnored(forMe && results.some((r) => r.ignored.includes("for_me")));
        setRowsError(null);
        setRefreshError(null);
      })
      .catch((e) => {
        if (mine !== seq.current) return;
        if (rowsNow.current !== null) {
          setRefreshError(e);
          return;
        }
        setRowsError(e);
        setRows([]);
        setRowsFor(picked);
      });
  }, [caller, picked, targets, questionScope]);

  const rowsPicked = useRef<string | null>(null);
  useEffect(() => {
    if (!picked) {
      rowsPicked.current = null;
      return;
    }
    if (rowsPicked.current !== picked) {
      rowsPicked.current = picked;
      setRows(null);
      setRowsError(null);
      setRefreshError(null);
    }
    setViewParam("inbox", picked);
    refresh();
  }, [picked, refresh]);
  useVisiblePoll(refresh, 60_000, !!picked);

  const keepClosed = useCallback((t: TaskRow) => {
    if (t.kind !== QUESTION_KIND || !CLOSED_STATUSES.includes(t.status)) return;
    const was = rowsNow.current?.find((r) => r.task_id === t.task_id);
    justClosed.current.set(t.task_id, { ...was, ...t });
  }, []);
  const forgetClosed = useCallback(() => justClosed.current.clear(), []);
  const reset = useCallback(() => {
    seq.current += 1;
    setRows(null);
    setRefreshError(null);
    justClosed.current.clear();
  }, []);

  return {
    rows,
    setRows,
    rowsFor,
    truncated,
    closedCut,
    forMeIgnored,
    rowsError,
    refreshError,
    refresh,
    keepClosed,
    forgetClosed,
    reset,
  };
}
