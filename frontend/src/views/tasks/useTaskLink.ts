import { useCallback, useEffect, useRef, useState } from "react";
import { getTask, type Caller, type Inbox, type TaskListRow } from "../../api/tasks";
import { toast } from "../../components/Toast";
import { TASK_PANEL_FOCUS } from "../../lib/questions";
import { urlParam, useStore } from "../../lib/state";
import { ALL_INBOXES } from "./InboxRail";

export interface TaskLink {
  /** The task whose panel the shell's arrival waits for (`data-focus-pending`), or null. */
  pendingPanel: string | null;
  /** The person chose something else (a pick, a close, a namespace switch): a request still
   *  out opens nothing. */
  cancel: () => void;
}

/**
 * Opens the task a link names in the URL (`?inbox=` and `?task=`): the bell's question, a
 * run's "Answer in Tasks", a reload. At mount the page's own reads take `?inbox=`; on each
 * navigation to the page while it is shown, the link switches to its inbox, reading the
 * inbox list again first when the page lacks that inbox (a namespace's first question),
 * and closes a panel that shows another task. Each navigation is a new request, so a task
 * whose panel was closed opens again.
 *
 * A request opens from the rows once the picked inbox's read is in, else from one
 * `task.get` (a teammate's question under For you, or a row past the limit). One that
 * opens nothing says why.
 */
export function useTaskLink({
  caller,
  inboxes,
  readInboxesAgain,
  picked,
  targets,
  rows,
  rowsFor,
  openRow,
  openTask,
  switchTo,
  closePanel,
}: {
  caller: Caller;
  inboxes: Inbox[] | null;
  /** The inbox list read again and merged into the page's; null when the read failed. */
  readInboxesAgain: () => Promise<Inbox[] | null>;
  picked: string | null;
  targets: readonly string[];
  rows: TaskListRow[] | null;
  rowsFor: string | null;
  openRow: TaskListRow | null;
  openTask: (r: TaskListRow) => void;
  /** Switches to the link's inbox: a pick's resets, with `?task=` kept. */
  switchTo: (inbox: string) => void;
  /** Closes the open panel and its selection, with `?task=` kept. */
  closePanel: () => void;
}): TaskLink {
  /** The task a link asked to open: `?task=` at mount, then once per navigation. A new
   *  object each time, so asking again for a task whose panel was closed is a new request. */
  const [asked, setAsked] = useState<{ id: string } | null>(() => {
    const id = urlParam("task");
    return id ? { id } : null;
  });
  /** The `?task=` id a navigation is still deciding on while the inbox list is read again. */
  const [deciding, setDeciding] = useState<string | null>(null);
  // Bumped by each navigation and each later choice: a read a later choice overtook opens nothing.
  const choiceSeq = useRef(0);
  const pickedNow = useRef(picked);
  pickedNow.current = picked;
  const openNow = useRef(openRow);
  openNow.current = openRow;

  // The mount's own `?inbox=` and `?task=` are already read.
  const navSeq = useStore((s) => s.navSeq);
  const arriveFocus = useStore((s) => s.arriveFocus);
  const navSeen = useRef(navSeq);
  useEffect(() => {
    if (!inboxes || navSeq === navSeen.current) return;
    navSeen.current = navSeq;
    const want = urlParam("inbox");
    const id = urlParam("task");
    const turn = ++choiceSeq.current;
    const known = (list: Inbox[]) => want === ALL_INBOXES || list.some((i) => i.inbox === want);
    const apply = (list: Inbox[]) => {
      if (want && known(list) && want !== pickedNow.current) switchTo(want);
      if (id) {
        // A panel from the old inbox never stays open over the new one.
        if (openNow.current?.task_id !== id) closePanel();
        setAsked({ id });
      }
    };
    if (!want || known(inboxes)) {
      apply(inboxes);
      return;
    }
    // An inbox the page has not read (a namespace's first question): read the list first.
    // The open panel stays meanwhile, so a failed read costs nothing.
    setDeciding(id);
    void readInboxesAgain().then((answer) => {
      if (turn !== choiceSeq.current) return;
      setDeciding(null);
      if (!answer) {
        toast(id ? "Couldn't open that task. Try again." : "Couldn't open that inbox. Try again.", "error");
        return;
      }
      if (!known(answer) && !id) {
        toast(`Couldn't find the inbox ${want} in ${caller.namespace}.`, "info");
        return;
      }
      apply(answer);
    });
  }, [navSeq, inboxes, readInboxesAgain, switchTo, closePanel, caller]);

  // A poll that replaces the rows while task.get is out sends no second read: the request
  // already sent is held.
  const askedSent = useRef<{ id: string } | null>(null);
  const askedNow = useRef(asked);
  askedNow.current = asked;
  useEffect(() => {
    if (!asked || !rows || !picked || rowsFor !== picked) return;
    if (openRow?.task_id === asked.id) {
      setAsked(null);
      return;
    }
    const r = rows.find((x) => x.task_id === asked.id);
    if (r) {
      openTask(r);
      setAsked(null);
      return;
    }
    if (askedSent.current === asked) return;
    askedSent.current = asked;
    const req = asked;
    const shown = (inbox: string) => (picked === ALL_INBOXES ? targets.includes(inbox) : inbox === picked);
    getTask(caller, req.id)
      .then((t) => {
        if (askedNow.current !== req) return;
        setAsked(null);
        // Not found and refused read alike, so nothing confirms an id exists.
        if (!t) toast("No task you can read has this id.", "info");
        else if (t.namespace && t.namespace !== caller.namespace)
          toast(`That task is in the inbox ${t.inbox} of ${t.namespace}.`, "info");
        else if (!shown(t.inbox)) toast(`That task is in the inbox ${t.inbox}.`, "info");
        else openTask(t);
      })
      .catch(() => {
        if (askedNow.current !== req) return;
        setAsked(null);
        toast("Couldn't open that task. Try again.", "error");
      });
  }, [asked, rows, rowsFor, picked, targets, openRow, openTask, caller]);

  const cancel = useCallback(() => {
    setAsked(null);
    setDeciding(null);
    choiceSeq.current += 1;
  }, []);

  // The panel a link asked for, while the page still decides whether it opens: the request,
  // the inbox list read again, or, after a namespace switch, the new namespace's inboxes
  // and the navigation that names it.
  const arriving = arriveFocus?.startsWith(TASK_PANEL_FOCUS) ? arriveFocus.slice(TASK_PANEL_FOCUS.length) : null;
  const pendingPanel =
    asked?.id ?? deciding ?? (arriving && (inboxes === null || navSeen.current !== navSeq) ? arriving : null);
  return { pendingPanel, cancel };
}
