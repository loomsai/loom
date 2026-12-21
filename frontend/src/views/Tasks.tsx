import { Suspense, lazy, useCallback, useDeferredValue, useEffect, useId, useMemo, useRef, useState } from "react";
import * as RadixDialog from "@radix-ui/react-dialog";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { Icon } from "@clickhouse/click-ui/Icon";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { Select } from "@clickhouse/click-ui/Select";
import {
  acceptTask,
  claimTask,
  listInboxes,
  resumeTask,
  taskCountsKey,
  unblockTask,
  wontDoTask,
  type Caller,
  type Inbox,
  type TaskEvent,
  type TaskListRow,
  type TaskRow,
} from "../api/tasks";
import { setViewParam, urlParam, useStore, useIdentity } from "../lib/state";
import { callReason } from "../lib/callReason";
import { useNamespaceRoleRead } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { useFleetTaskCounts } from "../lib/fleetTaskCounts";
import { isQuestionInbox } from "../lib/taskBell";
import {
  TASK_PANEL_FOCUS,
  openQuestionInbox,
  questionBrief,
  questionCounts,
  type QuestionBrief,
} from "../lib/questions";
import { humanizeError } from "../lib/errorWords";
import {
  ACTION_LABEL,
  DIALOG_ACTIONS,
  NO_FILTERS,
  QUESTION_ACTIONS,
  actionDone,
  actionsFor,
  attentionCounts,
  dropAction,
  filterSummary,
  groupTasks,
  kindsOf,
  latestProgressNote,
  menuLabel,
  passesFilters,
  type Attention,
  type Filters,
  type Group,
  type TaskAction,
} from "../lib/tasks";
import { SkeletonCard } from "../components/Skeleton";
import { Alert, LoadingSkeleton, PageHeader, Unavailable } from "../components/ui";
import { GatedItem, menuReasons } from "../components/ui/GatedItem";
import { MenuTrigger } from "../components/ui/Menu";
import { ListState } from "../components/ui/ListState";
import { ListToolbar, ListToolbarSearch } from "../components/ui/ListToolbar";
import type { RowMenuItem } from "../components/ui/RowMenu";
import { IconButton } from "../components/IconButton";
import { EmptyState } from "../components/EmptyState";
import { ScopeBadge } from "../components/ScopeBadge";
import { toast, toastError } from "../components/Toast";
import { PageContainer } from "../layout/PageContainer";
import { AttentionTiles } from "./tasks/AttentionTiles";
import { QuestionsTile, fleetCutWords } from "./tasks/QuestionsTile";
import { ANY, FiltersMenu, POSTED_BY } from "./tasks/FiltersMenu";
import { ALL_INBOXES, InboxRail, InboxSelect, railCounts } from "./tasks/InboxRail";
import { TaskList, type RowContext } from "./tasks/TaskList";
import { TaskBoard } from "./tasks/TaskBoard";
import { TaskPanel } from "./tasks/TaskPanel";
import { copyTaskId } from "./tasks/TaskBits";
import { CLOSED_QUESTIONS, useInboxRows, type QuestionScope } from "./tasks/useInboxRows";
import { useTaskLink } from "./tasks/useTaskLink";
import type { ReasonAction } from "../flows/TaskActionDialog";
import { useMedia } from "../lib/useMedia";

// Dialogs load on the click that opens them.
const TaskEditDialog = lazy(() => import("../flows/TaskEditDialog").then((m) => ({ default: m.TaskEditDialog })));
const TaskActionDialog = lazy(() => import("../flows/TaskActionDialog").then((m) => ({ default: m.TaskActionDialog })));
const QuestionAnswerDialog = lazy(() =>
  import("../flows/QuestionAnswerDialog").then((m) => ({ default: m.QuestionAnswerDialog })),
);
const InboxSettingsDialog = lazy(() =>
  import("../flows/InboxSettingsDialog").then((m) => ({ default: m.InboxSettingsDialog })),
);

/**
 * Tasks — the inbox plane's page (redesigned).
 *
 * Attention first: four tiles count what needs a person (triage, blocked on
 * a person, failed, a lease ending within ten minutes) and filter on a
 * click. Inboxes are folders in a left rail with their open tasks by group (a
 * Select on a narrow page); the picked one is the page's scope (`?inbox=`). The
 * toolbar searches the loaded rows and filters them by kind and poster. Rows
 * group by what happens next — Triage, To do, In progress, Waiting, Closed
 * (folded) — as a list or a board; each row carries the one line that matters
 * for its state, its menu of moves and, in Triage, an inline Accept. A row opens
 * the document-shaped panel beside the list (under 1280 px, a modal sheet over
 * it); the action bar under its header holds the status's moves. After a move
 * made from the list, the focus goes on to the next row.
 *
 * Questions agents ask a person live in `questions-` inboxes: a fifth tile counts the ones
 * for the viewer across the namespaces they read and opens the inbox of the oldest; there
 * the list shows the viewer's questions or every one ("Which questions"), and the panel
 * answers or dismisses one.
 *
 * Reads on load: `inbox.list` once, `task.counts` once (the rail and the questions tile,
 * shared with the header's bell), and `task.list` once for the picked inbox (the list's
 * projection); a question inbox reads its open and its closed questions apart
 * (`useInboxRows`). A 60 s poll while visible. "All inboxes" reads one `task.list` per
 * inbox (the op needs an inbox), on that click only. The panel reads `task.get` +
 * `task.history` when it opens; a link to a task opens it (`useTaskLink`).
 *
 * Keys: the list is a grid (the arrows move, Enter opens), a board card opens on Enter or
 * Space, Esc closes the panel; every move on a task is a button or a menu item.
 */
type Mode = "list" | "board";

function ViewLabel({ icon, text }: { icon: "list-bulleted" | "services"; text: string }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <Icon name={icon} size="xs" aria-hidden="true" />
      {text}
    </span>
  );
}

// Below Click UI's xl breakpoint the panel is a modal sheet over the list, not a column
// beside it. The breakpoint lives here (the query and PANEL_ROOM): styles.css keys on what
// this decides.
const SHEET_MIN = 1280;
const SHEET_QUERY = `(max-width: ${SHEET_MIN - 1}px)`;
// <main>'s width at that breakpoint with the 244 px sidebar open: a page made narrower (the
// assistant docked beside it) leaves no room for the column either.
const PANEL_ROOM = SHEET_MIN - 244;

/** Whether <main> is narrower than PANEL_ROOM, kept current; false until measured, or where
 *  it cannot be. A yes/no, so a resize re-renders the page only when the answer changes. */
function useNarrowMain(): boolean {
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    const main = document.getElementById("main");
    if (!main || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => setNarrow(main.offsetWidth < PANEL_ROOM));
    ro.observe(main);
    return () => ro.disconnect();
  }, []);
  return narrow;
}
// Below md the inbox rail is a Select, the toolbar's filters sit on a row under it and the
// page draws the list only. Wider than lib/useMedia's PHONE_QUERY.
const RAIL_QUERY = "(max-width: 767px)";

// A row's menu, in this order: the move forward (a reminder's is Dismiss), the other ways
// out, then the hand-offs.
// Accept is the triage row's inline button; Edit brief needs the full task (the panel).
const ROW_MENU: readonly TaskAction[] = [
  "start",
  "complete",
  "unblock",
  "dismiss",
  "resume",
  "fail",
  "defer",
  "block",
  "wont_do",
  "reopen",
  "reassign",
  "cancel",
];

/** The reason Dismiss records on a reminder: the move asks for none. */
const DISMISSED = "dismissed";

/** The page's inbox list with a fresh read, or a saved inbox, merged in: an entry the read
 *  has replaces the page's, a new one is appended, one it lacks stays (an inbox just
 *  registered, on a replica behind). The same array when nothing changed. */
function mergeInboxes(cur: Inbox[], read: Inbox[]): Inbox[] {
  const fresh = new Map(read.map((i) => [i.inbox, i]));
  let changed = false;
  const next = cur.map((i) => {
    const r = fresh.get(i.inbox);
    fresh.delete(i.inbox);
    if (!r || JSON.stringify(r) === JSON.stringify(i)) return i;
    changed = true;
    return r;
  });
  if (fresh.size > 0) changed = true;
  return changed ? [...next, ...fresh.values()] : cur;
}

/** The task rows the list or the board shows, in their order on screen. */
function shownTaskIds(): string[] {
  return [...document.querySelectorAll<HTMLElement>(".tq-main [data-task-id]")].map((el) => el.dataset.taskId ?? "");
}

/** The row after this one on screen, else the one before: where the focus goes once it moves on. */
function neighbourOf(taskId: string): string | null {
  const ids = shownTaskIds();
  const i = ids.indexOf(taskId);
  return i < 0 ? null : (ids[i + 1] ?? ids[i - 1] ?? null);
}

/** Where a move was made: a row (its button or its menu) or the open panel. */
type Origin = "list" | "panel";

function inEditable(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  const tag = el.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
}

/** A `task.get` answer rather than a list row: every field the list's projection leaves
 *  out is present. Only a full task can be edited (the edit keeps the brief's other keys). */
function isFullTask(t: TaskListRow | TaskRow): t is TaskRow {
  return (
    t.brief !== undefined &&
    t.outcome !== undefined &&
    t.origin !== undefined &&
    t.attempt !== undefined &&
    t.fence !== undefined &&
    t.last_actor !== undefined &&
    t.org !== undefined &&
    t.namespace !== undefined
  );
}

export function Tasks() {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  const caller = useMemo(
    () => ({ org: identity.org, namespace: identity.namespace }),
    [identity.org, identity.namespace],
  );
  // Each action stays in view for a role that cannot take it, with the role it needs.
  const writeReason = callReason("task.create", roleRead, whoami, identity.namespace);
  const adminReason = callReason("inbox.register", roleRead, whoami, identity.namespace);
  const answerReason = callReason("question.answer", roleRead, whoami, identity.namespace);
  const mayWrite = writeReason === null;
  const optionsId = useId();
  const subject = whoami?.subject ?? "";

  const [inboxes, setInboxes] = useState<Inbox[] | null>(null);
  const [inboxError, setInboxError] = useState<unknown>(null);
  const [inboxReads, setInboxReads] = useState(0);
  // The rail's counts and the questions tile: the one task.counts the header's bell reads.
  const fleetCounts = useFleetTaskCounts({ selectedAlone: true });
  const counts = fleetCounts.settled ? fleetCounts.selected : null;
  const questions = useMemo(() => questionCounts(fleetCounts.questions), [fleetCounts.questions]);
  const fleetNames = fleetCounts.fleet.namespaces;
  const [picked, setPicked] = useState<string | null>(null);
  const pickedRef = useRef(picked);
  pickedRef.current = picked;
  const [questionScope, setQuestionScope] = useState<QuestionScope>("for_me");
  // The question inboxes of this namespace a fleet count named and the list lacked: each
  // read the list again once.
  const inboxesAsked = useRef(new Set<string>());
  const [mode, setMode] = useState<Mode>(() => {
    try {
      return localStorage.getItem("loom_tasks_mode") === "board" ? "board" : "list";
    } catch {
      return "list";
    }
  });
  const [filters, setFilters] = useState<Filters>(NO_FILTERS);
  const [collapsed, setCollapsed] = useState<Record<Group, boolean>>({
    triage: false,
    todo: false,
    in_progress: false,
    waiting: false,
    closed: true,
  });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [openRow, setOpenRow] = useState<TaskListRow | null>(null);
  const openRowRef = useRef(openRow);
  openRowRef.current = openRow;
  const [reloadKey, setReloadKey] = useState(0);
  const [progressNotes, setProgressNotes] = useState<ReadonlyMap<string, string>>(new Map());
  const [creating, setCreating] = useState(false);
  const [settings, setSettings] = useState<"register" | "edit" | null>(null);
  const [dialog, setDialog] = useState<{
    action: ReasonAction;
    task: TaskListRow | TaskRow;
    origin: Origin;
    /** The row the focus goes on to once the move is made. */
    next: string | null;
  } | null>(null);
  const dialogDone = useRef(false);
  const [editing, setEditing] = useState<TaskRow | null>(null);
  const [answering, setAnswering] = useState<{ task: TaskRow; brief: QuestionBrief } | null>(null);
  const answerDone = useRef(false);
  // A reason that appears while a dialog is open closes it, so nothing is sent below the gate.
  useEffect(() => {
    if (writeReason) {
      setCreating(false);
      setDialog(null);
      setEditing(null);
    }
    if (adminReason) setSettings(null);
    if (answerReason) setAnswering(null);
  }, [writeReason, adminReason, answerReason]);
  const [now, setNow] = useState(() => Date.now());
  const narrowMain = useNarrowMain();
  const sheetLayout = useMedia(SHEET_QUERY) || narrowMain;
  const narrow = useMedia(RAIL_QUERY);

  // After a change the shared counts are stale: drop them and have every reader read again.
  const refreshCounts = useCallback(() => {
    invalidateShared(taskCountsKey(caller));
    useStore.setState((st) => ({ taskCountsSeq: st.taskCountsSeq + 1 }));
  }, [caller]);

  // The caller as of the latest render, for an answer that lands after a switch.
  const callerNow = useRef(caller);
  callerNow.current = caller;
  const inboxesNow = useRef(inboxes);
  inboxesNow.current = inboxes;

  // One read of the inbox list at a time, per namespace.
  const inboxesRead = useRef<{ caller: Caller; p: Promise<Inbox[] | null> } | null>(null);
  /** Reads `task.inboxes` again and merges the answer into the page's list (`mergeInboxes`):
   *  an inbox registered after the page read it, such as a namespace's first question inbox.
   *  The merged list, or null on a failed read or one a namespace switch overtook. */
  const readInboxesAgain = useCallback((): Promise<Inbox[] | null> => {
    if (inboxesRead.current?.caller === caller) return inboxesRead.current.p;
    const p = listInboxes(caller)
      .then(
        (read) => {
          if (callerNow.current !== caller) return null;
          const cur = inboxesNow.current ?? [];
          const merged = mergeInboxes(cur, read);
          if (merged !== cur) {
            inboxesNow.current = merged;
            setInboxes(merged);
            // A namespace that had no inbox shows its first one.
            if (pickedRef.current === null && merged[0]) setPicked(merged[0].inbox);
          }
          return merged;
        },
        () => null,
      )
      .finally(() => {
        if (inboxesRead.current?.p === p) inboxesRead.current = null;
      });
    inboxesRead.current = { caller, p };
    return p;
  }, [caller]);

  useEffect(() => {
    // A namespace switch restores only its own inboxes. `inboxReads` is the error state's Retry.
    void inboxReads;
    let live = true;
    setInboxes(null);
    setInboxError(null);
    setPicked(null);
    const want = urlParam("inbox");
    listInboxes(caller)
      .then((list) => {
        if (!live) return;
        setInboxes(list);
        const known =
          want && list.some((i) => i.inbox === want)
            ? want
            : want === ALL_INBOXES && list.length > 1
              ? ALL_INBOXES
              : (list[0]?.inbox ?? null);
        setPicked(known);
      })
      .catch((e) => {
        if (!live) return;
        setInboxError(e);
        setInboxes([]);
      });
    return () => {
      live = false;
    };
  }, [caller, inboxReads]);

  useEffect(() => {
    if (!inboxes || inboxError !== null) return;
    const missing = questions.inboxes
      .filter((q) => q.namespace === caller.namespace && !inboxesAsked.current.has(q.inbox))
      .map((q) => q.inbox)
      .filter((name) => !inboxes.some((i) => i.inbox === name));
    if (missing.length === 0) return;
    for (const name of missing) inboxesAsked.current.add(name);
    void readInboxesAgain().then((answer) => {
      // A failed read tries again on the next count.
      if (answer === null) for (const name of missing) inboxesAsked.current.delete(name);
    });
  }, [questions, inboxes, inboxError, caller, readInboxesAgain]);

  // The inboxes the rows are read from: the picked one, or every one under All inboxes.
  // Keyed by the names, so a merged inbox list re-reads a single picked inbox only when it must.
  const targetNames =
    !picked || !inboxes ? "" : picked === ALL_INBOXES ? inboxes.map((i) => i.inbox).join("\n") : picked;
  const targets = useMemo(() => (targetNames ? targetNames.split("\n") : []), [targetNames]);
  const questionTargets = targets.filter(isQuestionInbox).length;

  const {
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
    reset: resetRows,
  } = useInboxRows({ caller, picked, targets, questionScope });

  // The ages and deadlines read the clock of the latest rows and counts, set during render
  // as they land: a question asked after the page loaded never reads "oldest in 12m", and a
  // deadline passed meanwhile reads as expired.
  const [clockFor, setClockFor] = useState({ rows, questions: fleetCounts.questions });
  if (clockFor.rows !== rows || clockFor.questions !== fleetCounts.questions) {
    setClockFor({ rows, questions: fleetCounts.questions });
    setNow(Date.now());
  }
  // Between reads, the lease bars and ages tick while something runs.
  const anyRunning = !!rows?.some((r) => r.status === "in_progress");
  useEffect(() => {
    if (!anyRunning) return;
    const id = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, [anyRunning]);

  const openTask = useCallback((r: TaskListRow) => {
    setSelectedId(r.task_id);
    setOpenRow(r);
    setReloadKey(0);
    setViewParam("task", r.task_id);
  }, []);
  // What a new inbox resets: the panel, the selection, the filters and the question scope.
  const resetForPick = useCallback(() => {
    setFilters(NO_FILTERS);
    setSelectedId(null);
    setOpenRow(null);
    setQuestionScope("for_me");
    forgetClosed();
  }, [forgetClosed]);
  const switchTo = useCallback(
    (i: string) => {
      resetForPick();
      setPicked(i);
    },
    [resetForPick],
  );
  const closePanel = useCallback(() => {
    setOpenRow(null);
    setSelectedId(null);
  }, []);
  const link = useTaskLink({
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
  });
  const cancelLink = link.cancel;

  // Another namespace's task is not this one's: a switch closes it and clears the filters,
  // during render, so the open panel never reads the old task under the new namespace.
  const [openFor, setOpenFor] = useState(caller);
  if (openFor !== caller) {
    setOpenFor(caller);
    setOpenRow(null);
    setSelectedId(null);
    setFilters(NO_FILTERS);
    // The old inbox is read again only once the new namespace says it has one; its rows
    // never draw under the new namespace's inbox.
    setPicked(null);
    resetRows();
    // No effect checks the old namespace's inboxes, or opens what it asked for.
    setInboxes(null);
    setQuestionScope("for_me");
    cancelLink();
    inboxesAsked.current.clear();
  }

  // The open row follows the list: a refresh after an action carries the
  // new status into the panel's header before task.get answers.
  useEffect(() => {
    if (!rows || !openRow) return;
    const r = rows.find((x) => x.task_id === openRow.task_id);
    if (r && r !== openRow) setOpenRow(r);
  }, [rows, openRow]);

  const byInbox = useMemo(() => new Map((inboxes ?? []).map((i) => [i.inbox, i])), [inboxes]);
  const ownerAgentOf = useCallback((inbox: string) => byInbox.get(inbox)?.owner_agent, [byInbox]);
  const leaseSecondsOf = useCallback((inbox: string) => byInbox.get(inbox)?.default_lease_seconds || 1800, [byInbox]);
  const inbox = picked && picked !== ALL_INBOXES ? (byInbox.get(picked) ?? null) : null;

  const loaded = rows !== null && !rowsError;
  const attention = useMemo(() => (loaded ? attentionCounts(rows ?? [], now) : null), [loaded, rows, now]);
  const kinds = useMemo(() => kindsOf(rows ?? []), [rows]);
  // The lanes filter a render behind the toolbar, so a keystroke in the search paints the
  // box before the memoised lanes render again.
  const listFilters = useDeferredValue(filters);
  const visible = useMemo(
    () => (rows ?? []).filter((r) => passesFilters(r, listFilters, ownerAgentOf, now)),
    [rows, listFilters, ownerAgentOf, now],
  );
  const groups = useMemo(() => groupTasks(visible), [visible]);
  const filtering = !!(listFilters.attention || listFilters.kind || listFilters.poster || listFilters.q.trim());

  const setModeAndRemember = (m: Mode) => {
    setMode(m);
    try {
      localStorage.setItem("loom_tasks_mode", m);
    } catch {
      /* fine */
    }
  };
  const pick = (i: string) => {
    switchTo(i);
    setViewParam("task", null);
    cancelLink();
  };
  const toggleTile = (k: Attention) => setFilters((f) => ({ ...f, attention: f.attention === k ? null : k }));
  const toggleLane = useCallback((g: Group) => setCollapsed((c) => ({ ...c, [g]: !c[g] })), []);

  const closeTask = useCallback(() => {
    // Closing the side panel from inside it hands the focus back to its row (the sheet's
    // dialog does the same on its own close).
    const open = openRowRef.current;
    const from = document.activeElement;
    if (open && from instanceof Element && from.closest(".tq-panel"))
      document.querySelector<HTMLElement>(`[data-task-id="${open.task_id}"]`)?.focus({ preventScroll: true });
    setOpenRow(null);
    setViewParam("task", null);
    cancelLink();
  }, [cancelLink]);

  // Moving the selection (the arrow keys in the list) follows with the open
  // panel and takes the focus to the row.
  const selectRow = useCallback(
    (r: TaskListRow) => {
      setSelectedId(r.task_id);
      if (openRowRef.current) openTask(r);
      const el = document.querySelector<HTMLElement>(`[data-task-id="${r.task_id}"]`);
      el?.scrollIntoView?.({ block: "nearest" });
      el?.focus({ preventScroll: true });
    },
    [openTask],
  );

  // Where the focus goes once a move went through: on to the next row after a move made
  // from the list (the row itself is leaving its lane), to the panel's title after one
  // made in the panel (the button pressed may now be another move).
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
  const focusAfter = useCallback(
    (origin: Origin, next: string | null) => {
      if (origin === "panel") {
        document.querySelector<HTMLElement>(".tq-panel [data-panel-title]")?.focus({ preventScroll: true });
        return;
      }
      const r = next ? rowsRef.current?.find((x) => x.task_id === next) : undefined;
      if (r) selectRow(r);
    },
    [selectRow],
  );

  const afterChange = useCallback(
    (t: TaskRow, replacement?: TaskRow) => {
      keepClosed(t);
      setRows((cur) => {
        if (!cur) return cur;
        let next = cur.map((r) => (r.task_id === t.task_id ? { ...r, ...t } : r));
        if (replacement && (picked === ALL_INBOXES || replacement.inbox === picked)) next = [replacement, ...next];
        return next;
      });
      setReloadKey((k) => k + 1);
      refresh();
      refreshCounts();
    },
    [picked, refresh, refreshCounts, keepClosed, setRows],
  );

  const onAction = useCallback(
    async (action: TaskAction, task: TaskListRow | TaskRow, origin: Origin) => {
      const reason = QUESTION_ACTIONS.has(action) ? answerReason : writeReason;
      if (reason !== null || !actionsFor(task.status, task.kind).includes(action)) return;
      if (action === "edit") {
        if (isFullTask(task)) setEditing(task);
        return;
      }
      if (action === "answer") {
        if (!isFullTask(task)) return;
        const brief = questionBrief(task.brief);
        if (brief) {
          answerDone.current = false;
          setAnswering({ task, brief });
        }
        return;
      }
      const next = origin === "list" ? neighbourOf(task.task_id) : null;
      // Resume, start and dismiss never open the dialog; ruling them out narrows the action to a ReasonAction.
      if (action !== "resume" && action !== "start" && action !== "dismiss" && DIALOG_ACTIONS.has(action)) {
        dialogDone.current = false;
        setDialog({ action, task, origin, next });
        return;
      }
      try {
        const r =
          action === "accept"
            ? await acceptTask(caller, task.task_id)
            : action === "start"
              ? await claimTask(caller, task.task_id)
              : action === "unblock"
                ? await unblockTask(caller, task.task_id)
                : action === "dismiss"
                  ? await wontDoTask(caller, task.task_id, DISMISSED)
                  : await resumeTask(caller, task.task_id);
        toast(actionDone(action, task.title), "ok");
        // A switch while the move was out: the list on screen is another namespace's.
        if (callerNow.current !== caller) return;
        afterChange(r.task);
        focusAfter(origin, next);
      } catch (e) {
        toastError(ACTION_LABEL[action], e);
      }
    },
    [writeReason, answerReason, caller, afterChange, focusAfter],
  );

  // The action dialog closes: on to the next row once the move is made from the list, back
  // to the row when it is not; a move made in the panel ends on the panel's title.
  const dialogCloseFocus = (e: Event) => {
    const d = dialog;
    if (!d) return;
    if (d.origin === "panel") {
      if (!dialogDone.current) return; // back to the button that opened it
      e.preventDefault();
      focusAfter("panel", null);
      return;
    }
    e.preventDefault();
    if (dialogDone.current) focusAfter("list", d.next);
    else document.querySelector<HTMLElement>(`[data-task-id="${d.task.task_id}"]`)?.focus({ preventScroll: true });
  };

  const onHistory = useCallback((taskId: string, events: TaskEvent[]) => {
    const note = latestProgressNote(events);
    setProgressNotes((m) => (m.get(taskId) === note ? m : new Map(m).set(taskId, note)));
  }, []);

  // Esc closes the panel; the list's own keys are the grid's. Ignored while typing or while
  // a dialog or a menu is open.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || inEditable(e.target)) return;
      if (document.querySelector('[role="dialog"], [role="menu"]')) return;
      if (e.key === "Escape" && openRowRef.current) {
        e.preventDefault();
        closeTask();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [closeTask]);

  const menuFor = useCallback(
    (r: TaskListRow): RowMenuItem[] => {
      const offered = actionsFor(r.status, r.kind);
      const items: RowMenuItem[] = ROW_MENU.filter((a) => offered.includes(a)).map((a) => ({
        label: menuLabel(a),
        onSelect: () => void onAction(a, r, "list"),
        danger: a === "cancel",
        reason: writeReason,
      }));
      items.push({ label: "Copy id", onSelect: () => copyTaskId(r.task_id) });
      return items;
    },
    [writeReason, onAction],
  );

  const ctx: RowContext = useMemo(
    () => ({
      now,
      ownerAgentOf,
      leaseSecondsOf,
      progressNotes,
      selectedId,
      writeReason,
      subject,
      onOpen: openTask,
      onSelect: selectRow,
      onAccept: (r) => {
        void onAction("accept", r, "list");
      },
      menuFor,
      onDrop: (r: TaskListRow, to: Group) => {
        const a = dropAction(r.status, to, r.kind);
        if (a) void onAction(a, r, "list");
      },
    }),
    [
      now,
      ownerAgentOf,
      leaseSecondsOf,
      progressNotes,
      selectedId,
      writeReason,
      subject,
      openTask,
      selectRow,
      onAction,
      menuFor,
    ],
  );

  const createInbox = inbox?.inbox ?? inboxes?.[0]?.inbox ?? null;
  const newTask = createInbox ? () => setCreating(true) : null;
  // New task, unavailable with the role it needs for whoever cannot post.
  const newTaskButton = () =>
    newTask && (
      <Unavailable reason={writeReason}>
        <Button type="primary" htmlType="button" iconLeft="plus" onClick={newTask}>
          New task
        </Button>
      </Unavailable>
    );
  const options = menuReasons([adminReason], optionsId);
  // The empty inbox's own New task is the page's one primary while it shows.
  const emptyInbox = loaded && rows?.length === 0;
  const openCount = visible.length - groups.closed.length;
  // A narrow page always draws the list, whatever mode is saved.
  const listed = mode === "list" || narrow;
  const onlyClosed = listed && !filtering && openCount === 0 && visible.length > 0 && collapsed.closed;
  // An inbox reads its first 200 tasks: when one held more, the count and a search say they
  // cover those, not every task the inbox holds.
  const cut = truncated ? " in the first 200 per inbox" : "";
  const count =
    loaded && !emptyInbox
      ? filtering
        ? `${visible.length} ${visible.length === 1 ? "match" : "matches"}${cut}`
        : `${visible.length} ${visible.length === 1 ? "task" : "tasks"}${cut}`
      : undefined;
  const clearFilters = () => setFilters(NO_FILTERS);
  // A question inbox's closed questions are its most recently asked ones.
  const closedNote = closedCut
    ? questionTargets > 1
      ? `Showing the ${CLOSED_QUESTIONS} most recently asked closed questions of each question inbox.`
      : `Showing the ${CLOSED_QUESTIONS} most recently asked closed questions.`
    : undefined;
  const questionPicked = !!inbox && isQuestionInbox(inbox.inbox);

  // The questions tile: the inbox that holds the oldest question for the viewer, in this
  // namespace first; one in another namespace switches to it.
  const pressQuestions = () => {
    const target =
      questions.inboxes.find((q) => q.forMe > 0 && q.namespace === caller.namespace) ??
      questions.inboxes.find((q) => q.forMe > 0) ??
      questions.inboxes[0];
    if (!target) return;
    if (target.namespace !== caller.namespace) {
      openQuestionInbox(target.namespace, target.inbox);
      return;
    }
    void (async () => {
      // An inbox created after the page read the list.
      if (!(inboxes ?? []).some((i) => i.inbox === target.inbox) && (await readInboxesAgain()) === null) {
        toast("Couldn't open that inbox. Try again.", "error");
        return;
      }
      pick(target.inbox);
    })();
  };
  const fleetShown = fleetNames.length > 0;
  const fleetCut = fleetShown ? fleetCutWords(fleetCounts.fleet) : null;

  // The open task beside the list, or (below xl) as the content of a modal sheet.
  const panelFor = (task: TaskListRow, sheet: boolean) => (
    <TaskPanel
      identity={caller}
      row={task}
      inboxes={inboxes ?? []}
      writeReason={writeReason}
      answerReason={answerReason}
      subject={subject}
      fleet={fleetNames}
      sheet={sheet}
      now={now}
      reloadKey={reloadKey}
      onClose={closeTask}
      onAction={(a, t) => {
        void onAction(a, t, "panel");
      }}
      onHistory={onHistory}
      onChanged={(closed) => {
        toast(actionDone("dismiss_question", closed.title), "ok");
        afterChange(closed);
        focusAfter("panel", null);
      }}
      onOpenTask={(id) => {
        const r = rows?.find((x) => x.task_id === id);
        if (r) openTask(r);
      }}
    />
  );

  // A narrow page, or the list beside the open panel: the toolbar holds the search, the filters a row under it.
  const compact = narrow || (!!openRow && !sheetLayout);
  const filterSelects = (
    <>
      {/* Wherever a question inbox is read, the For-you filter is in view and can be changed. */}
      {questionTargets > 0 && (
        <ButtonGroup
          aria-label="Which questions"
          selected={questionScope}
          onClick={(v) => setQuestionScope(v === "all" ? "all" : "for_me")}
          options={[
            { value: "for_me", label: "For you" },
            { value: "all", label: picked === ALL_INBOXES ? "All questions" : "All questions in this inbox" },
          ]}
        />
      )}
      {(kinds.length > 1 || filters.kind) && (
        <Select
          value={filters.kind ?? ANY}
          onSelect={(v) => setFilters((f) => ({ ...f, kind: v === ANY ? null : v }))}
          triggerProps={{ "aria-label": "Kind" }}
          className={compact ? "min-w-0 flex-1" : "w-40 shrink-0"}
        >
          <Select.Item value={ANY}>Every kind</Select.Item>
          {kinds.map((k) => (
            <Select.Item key={k} value={k}>
              {k}
            </Select.Item>
          ))}
        </Select>
      )}
      {(!!rows?.length || filters.poster) && (
        <Select
          value={filters.poster ?? ANY}
          onSelect={(v) => setFilters((f) => ({ ...f, poster: v === "me" || v === "others" ? v : null }))}
          triggerProps={{ "aria-label": "Posted by" }}
          className={compact ? "min-w-0 flex-1" : "w-40 shrink-0"}
        >
          {POSTED_BY.map(([v, label]) => (
            <Select.Item key={v} value={v}>
              {label}
            </Select.Item>
          ))}
        </Select>
      )}
    </>
  );

  return (
    <PageContainer>
      <PageHeader
        title="Tasks"
        description="Triage work handed off by agents and see what needs a person."
        actions={
          <>
            {/* A narrow page shows the list: a board's columns do not fit it. */}
            {!narrow && (
              <ButtonGroup
                aria-label="View"
                selected={mode}
                onClick={(v) => setModeAndRemember(v === "board" ? "board" : "list")}
                options={[
                  { value: "list", label: <ViewLabel icon="list-bulleted" text="List" /> },
                  { value: "board", label: <ViewLabel icon="services" text="Board" /> },
                ]}
              />
            )}
            {/* The page's rarer controls; the keys are in the help dialog and each action's tooltip. */}
            <Dropdown modal={false}>
              <MenuTrigger>
                <IconButton icon="dots-horizontal" label="Page options" />
              </MenuTrigger>
              <Dropdown.Content align="end" aria-label="Page options" aria-labelledby={undefined}>
                {inbox && (
                  <GatedItem
                    reason={adminReason}
                    describedBy={adminReason ? options.idOf(adminReason) : undefined}
                    onSelect={() => setSettings("edit")}
                  >
                    Inbox settings…
                  </GatedItem>
                )}
                <GatedItem
                  reason={adminReason}
                  describedBy={adminReason ? options.idOf(adminReason) : undefined}
                  onSelect={() => setSettings("register")}
                >
                  Register inbox…
                </GatedItem>
                {options.lines}
              </Dropdown.Content>
            </Dropdown>
            {!emptyInbox && newTaskButton()}
          </>
        }
      >
        {/* A narrow page's top bar names the namespace; the title row keeps its actions beside it. */}
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>

      {/* The arrival waits for the panel a link asked for (lib/place.ts arriveAt). */}
      {link.pendingPanel && <span hidden data-focus-pending={TASK_PANEL_FOCUS + link.pendingPanel} />}
      {inboxes === null && (
        <LoadingSkeleton label="Loading the inboxes">
          <div className="space-y-3">
            <SkeletonCard />
            <SkeletonCard />
          </div>
        </LoadingSkeleton>
      )}
      {inboxes && inboxError !== null && (
        <ListState kind="error" things="inboxes" error={inboxError} onRetry={() => setInboxReads((n) => n + 1)} />
      )}
      {inboxes && inboxError === null && inboxes.length === 0 && (
        <EmptyState
          icon="email"
          title="No inbox here yet"
          description={`An inbox is one agent's queue, owned by ${identity.namespace}. An admin of this namespace registers it; writers then pull from it and the trust table says who else may post.`}
          actions={
            <Unavailable reason={adminReason}>
              <Button type="primary" htmlType="button" onClick={() => setSettings("register")}>
                Register inbox
              </Button>
            </Unavailable>
          }
          details={
            <>
              Registering an inbox names its owner agent, the agents allowed to post into it without reading it and the
              disclosure levels it accepts. Agents then take its tasks one at a time, each on a lease; people work the
              board here.
            </>
          }
        />
      )}

      {inboxes && inboxes.length > 0 && picked && (
        <>
          {narrow && (
            // The tiles and the filters are one menu on the inbox's row, so the tasks start
            // within the chrome budget.
            <div className="mb-3 flex items-center gap-2">
              <div className="min-w-0 flex-1">
                <InboxSelect
                  inboxes={inboxes}
                  counts={counts ? railCounts(counts) : null}
                  picked={picked}
                  onPick={pick}
                />
              </div>
              <FiltersMenu
                filters={filters}
                counts={attention}
                kinds={kinds}
                onChange={(next) => setFilters((f) => ({ ...f, ...next }))}
                questions={
                  fleetShown && fleetCounts.settled
                    ? { forMe: questions.forMe, none: questions.inboxes.length === 0, onPress: pressQuestions }
                    : undefined
                }
              />
            </div>
          )}
          {!narrow && (
            <AttentionTiles
              counts={attention}
              active={filters.attention}
              onToggle={toggleTile}
              questions={
                fleetShown && (
                  <QuestionsTile
                    questions={questions}
                    settled={fleetCounts.settled}
                    now={now}
                    onPress={pressQuestions}
                  />
                )
              }
            />
          )}
          {!narrow && fleetCut && <p className="-mt-2 mb-3 text-xs text-text-muted">{fleetCut}</p>}
          <div className="tq-body" data-panel={!!openRow && !sheetLayout}>
            {!narrow && (
              <InboxRail inboxes={inboxes} counts={counts ? railCounts(counts) : null} picked={picked} onPick={pick} />
            )}
            <div className="tq-main min-w-0">
              <ListToolbar label="Search and filters" count={count}>
                <ListToolbarSearch>
                  <SearchField
                    value={filters.q}
                    onChange={(q) => setFilters((f) => ({ ...f, q }))}
                    placeholder="Search tasks"
                    aria-label="Search tasks"
                  />
                </ListToolbarSearch>
                {!compact && filterSelects}
              </ListToolbar>
              {compact && !narrow && <div className="-mt-1 mb-3 flex items-center gap-2">{filterSelects}</div>}

              {rows === null && (
                <LoadingSkeleton label="Loading tasks">
                  <div className="space-y-3">
                    <SkeletonCard />
                    <SkeletonCard />
                    <SkeletonCard />
                  </div>
                </LoadingSkeleton>
              )}
              {rows !== null && rowsError !== null && (
                <ListState kind="error" things="tasks" error={rowsError} onRetry={refresh} />
              )}
              {forMeIgnored && questionScope === "for_me" && (
                <Alert
                  state="info"
                  size="small"
                  className="mb-2"
                  text="This server lists every question in the inbox, not only yours."
                />
              )}
              {refreshError !== null && rowsError === null && (
                <div className="mb-2 text-xs text-text-muted" role="status">
                  {`Showing the last read; couldn't refresh the tasks: ${humanizeError(refreshError, { bare: true, read: true })}`}
                </div>
              )}
              {emptyInbox && (
                <ListState
                  kind="empty"
                  icon="email"
                  title={
                    questionPicked
                      ? questionScope === "for_me"
                        ? "No questions wait for you"
                        : "No open questions in this inbox"
                      : inbox
                        ? `No tasks in ${inbox.inbox} yet`
                        : "No tasks in these inboxes yet"
                  }
                  description={
                    questionPicked
                      ? "Questions an agent asks a person appear here."
                      : newTask && mayWrite
                        ? "Agents post tasks here; people use New task."
                        : "Agents and people post tasks here."
                  }
                  actions={questionPicked ? undefined : newTaskButton() || undefined}
                />
              )}
              {loaded && !emptyInbox && visible.length === 0 && (
                <ListState
                  kind="filtered"
                  things="tasks"
                  filter={filterSummary(filters)}
                  among={truncated ? "the first 200 per inbox" : undefined}
                  onClear={clearFilters}
                />
              )}
              {onlyClosed && (
                <ListState
                  kind="empty"
                  icon="check-in-circle"
                  title="No open tasks"
                  description={
                    closedCut
                      ? `The ${CLOSED_QUESTIONS} most recently asked closed questions are shown.`
                      : `${visible.length} closed ${visible.length === 1 ? "task" : "tasks"} in this inbox.`
                  }
                  action={{ label: "Show closed", onClick: () => toggleLane("closed") }}
                />
              )}
              {loaded &&
                visible.length > 0 &&
                !onlyClosed &&
                (listed ? (
                  <TaskList
                    groups={groups}
                    ctx={ctx}
                    collapsed={collapsed}
                    onToggle={toggleLane}
                    forceOpen={filtering}
                    closedNote={closedNote}
                  />
                ) : (
                  <TaskBoard groups={groups} ctx={ctx} filtering={filtering} closedNote={closedNote} />
                ))}
            </div>
            {openRow && !sheetLayout && panelFor(openRow, false)}
          </div>
        </>
      )}

      {sheetLayout && (
        <RadixDialog.Root
          open={!!openRow}
          onOpenChange={(v) => {
            if (!v) closeTask();
          }}
        >
          <RadixDialog.Portal>
            <RadixDialog.Overlay className="fixed inset-0 z-40 bg-overlay" />
            {openRow && panelFor(openRow, true)}
          </RadixDialog.Portal>
        </RadixDialog.Root>
      )}

      {creating && createInbox && (
        <Suspense fallback={null}>
          <TaskEditDialog
            open
            onOpenChange={(v) => {
              if (!v) setCreating(false);
            }}
            identity={caller}
            mode={{ kind: "create", inbox: createInbox, inboxes: inboxes ?? [] }}
            onSaved={(t) => {
              if (picked === ALL_INBOXES || t.inbox === picked) {
                refresh();
                refreshCounts();
              } else pick(t.inbox);
            }}
          />
        </Suspense>
      )}
      {editing && (
        <Suspense fallback={null}>
          <TaskEditDialog
            open
            onOpenChange={(v) => {
              if (!v) setEditing(null);
            }}
            identity={caller}
            mode={{ kind: "edit", task: editing }}
            onSaved={(t) => afterChange(t)}
          />
        </Suspense>
      )}
      {dialog && (
        <Suspense fallback={null}>
          <TaskActionDialog
            open
            onOpenChange={(v) => {
              if (!v) setDialog(null);
            }}
            identity={caller}
            action={dialog.action}
            task={dialog.task}
            inboxes={inboxes ?? []}
            onDone={(t, replacement) => {
              dialogDone.current = true;
              afterChange(t, replacement);
            }}
            onCloseAutoFocus={dialogCloseFocus}
          />
        </Suspense>
      )}
      {answering && (
        <Suspense fallback={null}>
          <QuestionAnswerDialog
            open
            onOpenChange={(v) => {
              if (!v) setAnswering(null);
            }}
            identity={caller}
            task={answering.task}
            brief={answering.brief}
            subject={subject}
            reason={answerReason}
            onAnswered={() => {
              answerDone.current = true;
              afterChange({ ...answering.task, status: "done" });
            }}
            // The Answer button goes with the move: the panel's title takes the focus.
            onCloseAutoFocus={(e) => {
              if (!answerDone.current) return;
              e.preventDefault();
              focusAfter("panel", null);
            }}
            onStale={() => {
              setReloadKey((k) => k + 1);
              refresh();
              refreshCounts();
            }}
          />
        </Suspense>
      )}
      {settings && (
        <Suspense fallback={null}>
          <InboxSettingsDialog
            open
            onOpenChange={(v) => {
              if (!v) setSettings(null);
            }}
            identity={caller}
            inbox={settings === "edit" ? inbox : null}
            onSaved={(i) => {
              setInboxes((cur) => mergeInboxes(cur ?? [], [i]));
              if (settings === "register") pick(i.inbox);
            }}
          />
        </Suspense>
      )}
    </PageContainer>
  );
}
