import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import type { Inbox, QuestionCountRow, TaskListRow, TaskRow, TaskStatus } from "../api/tasks";
import { CLOSED_STATUSES, OPEN_STATUSES } from "../lib/tasks";
import { openQuestion } from "../lib/questions";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Tasks } from "./Tasks";

// Questions on the Tasks page: a question inbox reads its open questions and its most
// recently asked closed ones apart, for the viewer or for everyone; the questions tile
// counts them across the viewer's namespaces; a link (the bell, a run's page) opens one
// whether or not the page is shown, and whether or not its rows hold it.

const inboxOf = (inbox: string): Inbox => ({
  org: "dev",
  inbox,
  owner_agent: "bot",
  owner_namespace: "team",
  description: "",
  posters: [],
  accept_disclosure: ["internal"],
  default_lease_seconds: 1800,
  max_attempts: 3,
  max_defers: 5,
  triage_escalate_after_seconds: 14400,
  webhook_url: "",
  created_by: "",
  created_at: "2026-09-20T00:00:00",
  updated_at: "2026-09-20T00:00:00",
  version: 1,
});
const QUESTIONS = inboxOf("questions-team");
const DEFAULT = inboxOf("default");

const iso = (minAgo: number) => new Date(Date.now() - minAgo * 60_000).toISOString().replace(/\.\d+Z$/, "");

const question = (id: string, minAgo: number, extra: Partial<TaskListRow> = {}): TaskListRow =>
  ({
    task_id: id,
    inbox: QUESTIONS.inbox,
    kind: "question",
    priority: 2,
    status: "blocked",
    reason: "",
    blocked_on: "human",
    not_before: null,
    resume_at: null,
    deadline: null,
    defer_count: 0,
    title: `Question ${id}`,
    from_agent: "importer",
    from_subject: "sa:importer",
    owner: "",
    lease_until: null,
    parent_task_id: null,
    disclosure: "internal",
    created_at: iso(minAgo),
    updated_at: iso(minAgo),
    version: 1,
    q_addressed_to: "",
    ...extra,
  }) as TaskListRow;

const full = (r: TaskListRow): TaskRow => ({
  ...r,
  org: "dev",
  namespace: "team",
  brief: {
    v: 1,
    question: `Asked: ${r.title}`,
    options: [
      { id: "a", label: "Three tries" },
      { id: "b", label: "Five tries" },
    ],
    recommended: "a",
  },
  outcome: {},
  origin: "",
  attempt: 0,
  fence: 0,
  last_actor: "",
});

// The server's tasks; the list mock applies statuses, newest_first and limit as task.list does.
let DB: TaskListRow[] = [];
let INBOXES: Inbox[] = [QUESTIONS];
let QUESTION_COUNTS: QuestionCountRow[] = [];
let IGNORED: string[] = [];

type ListOpts = { inbox?: string; statuses?: TaskStatus[]; newestFirst?: boolean; limit?: number };
async function listFromDb(_id: unknown, opts: ListOpts = {}) {
  let rows = DB.filter((r) => r.inbox === opts.inbox);
  if (opts.statuses?.length) rows = rows.filter((r) => opts.statuses?.includes(r.status));
  rows = [...rows].sort((a, b) =>
    opts.newestFirst ? b.created_at.localeCompare(a.created_at) : a.created_at.localeCompare(b.created_at),
  );
  const limit = opts.limit ?? 200;
  return { tasks: rows.slice(0, limit), truncated: rows.length > limit, ignoredArgs: IGNORED };
}
async function getFromDb(_id: unknown, taskId: string) {
  const r = DB.find((x) => x.task_id === taskId);
  return r ? full(r) : null;
}

vi.mock("../api/taskCounts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/taskCounts")>();
  const taskCounts = vi.fn(async (_id: unknown, _opts?: unknown) => ({
    counts: [],
    questions: QUESTION_COUNTS,
    questionNamespacesRead: ["team", "factory"],
    ignoredArgs: [],
  }));
  return {
    ...actual,
    taskCounts,
    sharedTaskCounts: (id: { org: string; namespace: string }, fleet: readonly string[]) =>
      taskCounts(id, { questionNamespaces: fleet }),
  };
});
vi.mock("../api/tasks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/tasks")>();
  return {
    ...actual,
    listInboxes: vi.fn(async () => INBOXES),
    listTasks: vi.fn((id: unknown, opts?: ListOpts) => listFromDb(id, opts)),
    getTask: vi.fn((id: unknown, taskId: string) => getFromDb(id, taskId)),
    taskHistory: vi.fn(async () => []),
    listPolicies: vi.fn(async () => []),
    answerQuestion: vi.fn(),
    cancelTask: vi.fn(),
  };
});
vi.mock("../api/decisions", () => ({
  listPrecedents: vi.fn(async () => ({ precedents: [], ignoredArgs: [] })),
  readDecision: vi.fn(async () => null),
}));
vi.mock("../components/Toast", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../components/Toast")>();
  return { ...actual, toast: vi.fn() };
});
import { answerQuestion, getTask, listInboxes, listTasks } from "../api/tasks";
import { taskCounts } from "../api/taskCounts";
import { toast } from "../components/Toast";

const admin: WhoAmI = {
  authenticated: true,
  subject: "maya@example.com",
  org: "dev",
  roles: ["ADMIN"],
  namespaces: ["team"],
};
const member = (namespace: string): MyNamespaceEntry => ({
  namespace,
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
});

function seed(namespaces = [member("team")]) {
  useStore.setState({
    authed: true,
    whoami: admin,
    myNamespaces: namespaces,
    membershipSettled: true,
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    view: "tasks",
  });
}

const taskRows = (el: HTMLElement = document.body) =>
  within(el)
    .queryAllByRole("row")
    .filter((r) => r.hasAttribute("data-task-id"))
    .map((r) => r.getAttribute("aria-label"));
const group = (name: RegExp) => screen.getByRole("rowgroup", { name });
const listCalls = () => vi.mocked(listTasks).mock.calls.map(([, opts]) => opts ?? {});
const panelTitle = () => document.querySelector(".tq-panel [data-panel-title]")?.textContent ?? null;
const closePanel = () =>
  userEvent
    .setup()
    .click(within(screen.getByRole("complementary", { name: "Task detail" })).getByRole("button", { name: "Close" }));
/** Lets the reads a render started land. */
const settle = () =>
  act(async () => {
    await new Promise((r) => setTimeout(r, 30));
  });
/** One minute of the page's polls. */
const nextMinute = () =>
  act(async () => {
    vi.advanceTimersByTime(60_000);
  });

describe("Tasks page: questions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    localStorage.clear();
    sessionStorage.clear();
    // The counts wait for a frame (afterPaint); jsdom's own frames run on a timer.
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => setTimeout(() => cb(Date.now()), 0));
    window.history.replaceState(null, "", "/tasks");
    DB = [question("q-old", 30), question("q-new", 5)];
    INBOXES = [QUESTIONS];
    QUESTION_COUNTS = [];
    IGNORED = [];
    // A test's own answers never leak into the next one.
    vi.mocked(listTasks).mockImplementation(listFromDb);
    vi.mocked(getTask).mockImplementation(getFromDb);
    vi.mocked(listInboxes).mockImplementation(async () => INBOXES);
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, membershipSettled: false });
  });

  it("a question inbox reads its open questions and its most recently asked closed ones, for the viewer", async () => {
    seed();
    render(<Tasks />);
    await screen.findByRole("row", { name: "Question q-old" });
    expect(listCalls()).toEqual([
      expect.objectContaining({ inbox: "questions-team", statuses: [...OPEN_STATUSES], forMe: true, limit: 200 }),
      expect.objectContaining({
        inbox: "questions-team",
        statuses: [...CLOSED_STATUSES],
        newestFirst: true,
        forMe: true,
        limit: 50,
      }),
    ]);
    expect(listCalls()[0].newestFirst).toBeUndefined();
    expect(listCalls()[0].fields).toEqual(expect.arrayContaining(["q_addressed_to", "q_run_id", "q_run_namespace"]));
    // A question waits on a person in Waiting; the Blocked tile does not count it twice.
    expect(taskRows(group(/^Waiting/))).toEqual(["Question q-old", "Question q-new"]);
    const tiles = screen.getByRole("group", { name: "Needs you" });
    expect(within(tiles).getByRole("button", { name: "Blocked on a person: 0" })).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: "Question q-old" })).getByText("For anyone")).toBeInTheDocument();
  });

  it("another inbox reads once, with no for_me", async () => {
    INBOXES = [DEFAULT];
    DB = [question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" })];
    seed();
    render(<Tasks />);
    await screen.findByRole("row", { name: "Question t-1" });
    expect(listCalls()).toEqual([expect.objectContaining({ inbox: "default", limit: 200 })]);
    expect(listCalls()[0].forMe).toBeUndefined();
    expect(screen.queryByRole("group", { name: "Which questions" })).toBeNull();
  });

  it("All questions in this inbox reads without for_me; a server that ignores it says so", async () => {
    seed();
    const user = userEvent.setup();
    render(<Tasks />);
    await screen.findByRole("row", { name: "Question q-old" });
    const scope = screen.getByRole("group", { name: "Which questions" });
    await user.click(within(scope).getByRole("button", { name: "All questions in this inbox" }));
    await waitFor(() => expect(listTasks).toHaveBeenCalledTimes(4));
    expect(listCalls()[2].forMe).toBe(false);
    expect(listCalls()[3].forMe).toBe(false);
    cleanup();
    vi.clearAllMocks();
    IGNORED = ["for_me"];
    render(<Tasks />);
    expect(
      await screen.findByText("This server lists every question in the inbox, not only yours."),
    ).toBeInTheDocument();
    // The rows are drawn all the same.
    expect(screen.getByRole("row", { name: "Question q-old" })).toBeInTheDocument();
  });

  it("with 250 closed questions the open one still shows and opens, and the Closed group says what it holds", async () => {
    DB = [
      question("q-open", 600),
      ...Array.from({ length: 250 }, (_, i) => question(`c-${i}`, i + 1, { status: "done" as const })),
    ];
    window.history.replaceState(null, "", "/tasks?inbox=questions-team&task=q-open");
    seed();
    const user = userEvent.setup();
    render(<Tasks />);
    await screen.findByRole("row", { name: "Question q-open" });
    expect(taskRows(group(/^Waiting/))).toEqual(["Question q-open"]);
    await waitFor(() => expect(panelTitle()).toBe("Question q-open"));
    expect(getTask).toHaveBeenCalledTimes(1); // the panel's own read, none to find it
    await user.click(within(group(/^Closed/)).getByRole("button", { name: /^Closed/ }));
    expect(screen.getByText("Showing the 50 most recently asked closed questions.")).toBeInTheDocument();
    expect(within(group(/^Closed/)).getByRole("button", { name: /^Closed/ })).toHaveTextContent("50");
  });

  it("with no open question the empty state says which closed questions are shown", async () => {
    DB = Array.from({ length: 60 }, (_, i) => question(`c-${i}`, i + 1, { status: "done" as const }));
    seed();
    render(<Tasks />);
    expect(await screen.findByText("The 50 most recently asked closed questions are shown.")).toBeInTheDocument();
  });

  it("a question both reads return is one row, the closed one", async () => {
    const answered = question("q-both", 10, { status: "done" as const });
    vi.mocked(listTasks).mockImplementation(async (_id, opts) => ({
      tasks: opts?.newestFirst ? [answered] : [question("q-both", 10)],
      truncated: false,
      ignoredArgs: [],
    }));
    seed();
    render(<Tasks />);
    await waitFor(() => expect(listTasks).toHaveBeenCalledTimes(2));
    // Only closed rows: one, under the state that says nothing is open.
    expect(await screen.findByText("1 closed task in this inbox.")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Show closed" }));
    expect(document.querySelectorAll('[data-task-id="q-both"]')).toHaveLength(1);
  });

  it("an answered question keeps its row, as Answered under Closed, though the closed read no longer returns it", async () => {
    DB = [
      question("q-ask", 600),
      ...Array.from({ length: 60 }, (_, i) => question(`c-${i}`, i + 1, { status: "done" as const })),
    ];
    vi.mocked(answerQuestion).mockImplementation(async () => {
      DB = DB.map((r) => (r.task_id === "q-ask" ? { ...r, status: "done" as const } : r));
      return {
        question_id: "q-ask",
        status: "answered",
        answer: {
          choice: "a",
          label: "Three tries",
          text: "",
          note: "",
          answered_by: "human:maya@example.com",
          answered_via: "dashboard",
          answered_at: null,
          decision_key: "d",
          decision_namespace: "team",
          decision_record_id: "r",
        },
        next: "",
      };
    });
    window.history.replaceState(null, "", "/tasks?inbox=questions-team&task=q-ask");
    seed();
    const user = userEvent.setup();
    render(<Tasks />);
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    await within(panel).findByText("Asked: Question q-ask");
    await user.click(within(panel).getByRole("button", { name: "Answer" }));
    const dialog = await screen.findByRole("dialog", { name: "Answer a question" });
    await user.click(within(dialog).getByRole("button", { name: "Accept recommendation" }));
    await waitFor(() => expect(answerQuestion).toHaveBeenCalledTimes(1));
    // The Answer button goes with the move: the focus lands on the panel's title.
    await waitFor(() => expect(within(panel).getByRole("heading", { name: "Question q-ask" })).toHaveFocus());
    await waitFor(() => expect(listTasks).toHaveBeenCalledTimes(4));
    // Nothing is open now: the closed questions are one press away.
    await user.click(await screen.findByRole("button", { name: "Show closed" }));
    const row = await within(group(/^Closed/)).findByRole("row", { name: "Question q-ask" });
    expect(within(row).getByText(/Answered/)).toBeInTheDocument();
  });

  it("a ?task= no row holds opens from one task.get, and a poll sends no second", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      DB = [question("q-old", 30), question("q-teammate", 20, { q_addressed_to: "human:sam@example.com" })];
      vi.mocked(listTasks).mockImplementation(async (_id, opts) => ({
        // For you leaves the teammate's question out.
        tasks: opts?.newestFirst ? [] : [question("q-old", 30)],
        truncated: false,
        ignoredArgs: [],
      }));
      window.history.replaceState(null, "", "/tasks?inbox=questions-team&task=q-teammate");
      seed();
      render(<Tasks />);
      await waitFor(() => expect(panelTitle()).toBe("Question q-teammate"));
      const reads = vi.mocked(getTask).mock.calls.length;
      await act(async () => {
        vi.advanceTimersByTime(60_000);
      });
      await waitFor(() => expect(listTasks).toHaveBeenCalledTimes(4));
      expect(getTask).toHaveBeenCalledTimes(reads);
    } finally {
      vi.useRealTimers();
    }
  });

  it("a navigation opens another question of the inbox in place, with no read", async () => {
    window.history.replaceState(null, "", "/tasks?inbox=questions-team&task=q-old");
    seed();
    render(<Tasks />);
    await waitFor(() => expect(panelTitle()).toBe("Question q-old"));
    const lists = vi.mocked(listTasks).mock.calls.length;
    const gets = vi.mocked(getTask).mock.calls.length;
    act(() => openQuestion("team", "questions-team", "q-new"));
    await waitFor(() => expect(panelTitle()).toBe("Question q-new"));
    expect(listTasks).toHaveBeenCalledTimes(lists);
    // Only the new panel's own read.
    expect(getTask).toHaveBeenCalledTimes(gets + 1);
    // The panel's own question again: it stays, and nothing is read.
    act(() => openQuestion("team", "questions-team", "q-new"));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
    expect(panelTitle()).toBe("Question q-new");
    expect(getTask).toHaveBeenCalledTimes(gets + 1);
  });

  it("a task.get that opens nothing says why", async () => {
    seed();
    render(<Tasks />);
    await screen.findByRole("row", { name: "Question q-old" });
    act(() => openQuestion("team", "questions-team", "q-gone"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("No task you can read has this id.", "info"));
    DB = [...DB, question("q-elsewhere", 3, { inbox: "questions-other" })];
    act(() => openQuestion("team", "questions-team", "q-elsewhere"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("That task is in the inbox questions-other.", "info"));
    vi.mocked(getTask).mockRejectedValueOnce(new Error("down"));
    act(() => openQuestion("team", "questions-team", "q-down"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Couldn't open that task. Try again.", "error"));
  });

  it("a question in an inbox registered after the page read the list opens after one re-read", async () => {
    INBOXES = [DEFAULT];
    DB = [question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" })];
    window.history.replaceState(null, "", "/tasks?inbox=default&task=t-1");
    seed();
    render(<Tasks />);
    await waitFor(() => expect(panelTitle()).toBe("Question t-1"));
    expect(listInboxes).toHaveBeenCalledTimes(1);
    INBOXES = [DEFAULT, inboxOf("questions-acme")];
    DB = [...DB, question("q-acme", 1, { inbox: "questions-acme" })];
    act(() => openQuestion("team", "questions-acme", "q-acme"));
    await waitFor(() => expect(panelTitle()).toBe("Question q-acme"));
    expect(listInboxes).toHaveBeenCalledTimes(2);
    expect(new URLSearchParams(window.location.search).get("inbox")).toBe("questions-acme");
  });

  it("a question whose panel was closed opens again on the next navigation; an id no row holds is read again", async () => {
    DB = [
      question("q-old", 30),
      question("q-new", 5),
      question("q-mate", 20, { q_addressed_to: "human:sam@example.com" }),
    ];
    // For you leaves the teammate's question out.
    vi.mocked(listTasks).mockImplementation(async (id, opts) => {
      const out = await listFromDb(id, opts);
      return { ...out, tasks: out.tasks.filter((r) => r.task_id !== "q-mate") };
    });
    seed();
    render(<Tasks />);
    await screen.findByRole("row", { name: "Question q-old" });
    act(() => openQuestion("team", "questions-team", "q-new"));
    await waitFor(() => expect(panelTitle()).toBe("Question q-new"));
    await closePanel();
    expect(panelTitle()).toBeNull();
    act(() => openQuestion("team", "questions-team", "q-new"));
    await waitFor(() => expect(panelTitle()).toBe("Question q-new"));
    await closePanel();
    const reads = () => vi.mocked(getTask).mock.calls.filter(([, id]) => id === "q-mate").length;
    act(() => openQuestion("team", "questions-team", "q-mate"));
    await waitFor(() => expect(panelTitle()).toBe("Question q-mate"));
    // The read that finds it, then the panel's own.
    expect(reads()).toBe(2);
    await closePanel();
    act(() => openQuestion("team", "questions-team", "q-mate"));
    await waitFor(() => expect(panelTitle()).toBe("Question q-mate"));
    expect(reads()).toBe(4);
  });

  it("a failed re-read of the inbox list says so and keeps the open panel", async () => {
    INBOXES = [DEFAULT];
    DB = [question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" })];
    window.history.replaceState(null, "", "/tasks?inbox=default&task=t-1");
    seed();
    render(<Tasks />);
    await waitFor(() => expect(panelTitle()).toBe("Question t-1"));
    vi.mocked(listInboxes).mockRejectedValueOnce(new Error("down"));
    act(() => openQuestion("team", "questions-acme", "q-acme"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Couldn't open that task. Try again.", "error"));
    expect(panelTitle()).toBe("Question t-1");
  });

  it("the questions tile counts the viewer's questions and opens the namespace that holds the oldest", async () => {
    INBOXES = [DEFAULT];
    DB = [question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" })];
    QUESTION_COUNTS = [
      { namespace: "factory", inbox: "questions-factory", for_me: true, n: 2, oldest: iso(4) },
      { namespace: "factory", inbox: "questions-factory", for_me: false, n: 1, oldest: iso(9) },
    ];
    vi.mocked(listInboxes).mockImplementation(async (id) =>
      id.namespace === "factory" ? [inboxOf("questions-factory")] : INBOXES,
    );
    seed([member("team"), member("factory")]);
    const user = userEvent.setup();
    render(<Tasks />);
    const tile = await screen.findByRole("button", { name: "Questions for you: 2, oldest 4m ago, 3 in all" });
    await user.click(tile);
    expect(useStore.getState().identity?.namespace).toBe("factory");
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("inbox")).toBe("questions-factory"));
  });

  it("a question asked after the page loaded reads its age at the count, and a deadline passed meanwhile reads Expired", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      DB = [question("q-old", 30), question("q-due", 20, { deadline: iso(-5) })];
      seed();
      render(<Tasks />);
      await screen.findByRole("button", { name: "Questions for you: 0" });
      const due = () => within(screen.getByRole("row", { name: "Question q-due" }));
      expect(due().queryByText(/Expired/)).toBeNull();
      // A quarter of an hour on an open page with nothing running, so nothing ticks its clock.
      vi.setSystemTime(Date.now() + 15 * 60_000);
      QUESTION_COUNTS = [{ namespace: "team", inbox: "questions-team", for_me: true, n: 1, oldest: iso(0) }];
      await nextMinute();
      expect(await screen.findByRole("button", { name: "Questions for you: 1, oldest 1m ago" })).toBeInTheDocument();
      expect(due().getByText(/Expired/)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a fleet count naming a question inbox the page lacks adds it with one re-read, and the next minute reads none", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      INBOXES = [DEFAULT];
      DB = [question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" })];
      seed();
      render(<Tasks />);
      await screen.findByRole("row", { name: "Question t-1" });
      expect(listInboxes).toHaveBeenCalledTimes(1);
      // An agent asks the namespace's first question: the server registers its inbox.
      INBOXES = [DEFAULT, inboxOf("questions-acme")];
      QUESTION_COUNTS = [{ namespace: "team", inbox: "questions-acme", for_me: true, n: 1, oldest: iso(1) }];
      await nextMinute();
      const rail = screen.getByRole("navigation", { name: "Inboxes" });
      expect(await within(rail).findByRole("button", { name: /^questions-acme/ })).toBeInTheDocument();
      expect(listInboxes).toHaveBeenCalledTimes(2);
      await nextMinute();
      await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(3));
      await settle();
      expect(listInboxes).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("a failed re-read tries again on the next count; one that still lacks the inbox is not repeated", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      INBOXES = [DEFAULT];
      DB = [question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" })];
      QUESTION_COUNTS = [{ namespace: "team", inbox: "questions-acme", for_me: true, n: 1, oldest: iso(1) }];
      vi.mocked(listInboxes).mockResolvedValueOnce([DEFAULT]).mockRejectedValueOnce(new Error("down"));
      seed();
      render(<Tasks />);
      await waitFor(() => expect(listInboxes).toHaveBeenCalledTimes(2));
      // A replica behind answers the next one without the inbox.
      await nextMinute();
      await waitFor(() => expect(listInboxes).toHaveBeenCalledTimes(3));
      await nextMinute();
      await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(3));
      await settle();
      expect(listInboxes).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("the tile whose inbox the page lacks reads the inbox list once, then picks it", async () => {
    INBOXES = [DEFAULT];
    DB = [
      question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" }),
      question("q-acme", 4, { inbox: "questions-acme" }),
    ];
    QUESTION_COUNTS = [{ namespace: "team", inbox: "questions-acme", for_me: true, n: 1, oldest: iso(4) }];
    // The count's own re-read meets a replica behind: the inbox is not listed yet.
    vi.mocked(listInboxes).mockResolvedValueOnce([DEFAULT]).mockResolvedValueOnce([DEFAULT]);
    seed();
    const user = userEvent.setup();
    render(<Tasks />);
    const tile = await screen.findByRole("button", { name: /^Questions for you: 1,/ });
    await waitFor(() => expect(listInboxes).toHaveBeenCalledTimes(2));
    await settle();
    INBOXES = [DEFAULT, inboxOf("questions-acme")];
    await user.click(tile);
    expect(await screen.findByRole("row", { name: "Question q-acme" })).toBeInTheDocument();
    expect(listInboxes).toHaveBeenCalledTimes(3);
    expect(new URLSearchParams(window.location.search).get("inbox")).toBe("questions-acme");
  });

  it("with no open question the tile says so and goes nowhere", async () => {
    seed();
    render(<Tasks />);
    const tile = await screen.findByRole("button", { name: "Questions for you: 0" });
    await waitFor(() => expect(tile).toHaveAttribute("aria-disabled", "true"));
  });

  it("on a phone the menu's questions item with no open question stays listed, unavailable, with the tile's reason", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: /max-width: (639|767|1279)px/.test(query),
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    seed();
    const user = userEvent.setup();
    render(<Tasks />);
    await screen.findByRole("row", { name: "Question q-old" });
    await user.click(screen.getByRole("button", { name: "Filters" }));
    const menu = await screen.findByRole("menu", { name: "Filters" });
    const item = await within(menu).findByRole("menuitem", { name: "Questions for you · 0" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription("No open questions in your namespaces");
    await user.click(item);
    expect(within(menu).getByRole("menuitem", { name: "Questions for you · 0" })).toBeInTheDocument();
    expect(listInboxes).toHaveBeenCalledTimes(1);
  });

  it("under All inboxes with a question inbox, the toggle reads All questions without for_me", async () => {
    INBOXES = [DEFAULT, QUESTIONS];
    DB = [question("t-1", 5, { inbox: "default", kind: "bug_report", status: "todo" }), question("q-old", 30)];
    window.history.replaceState(null, "", "/tasks?inbox=*");
    seed();
    const user = userEvent.setup();
    render(<Tasks />);
    await waitFor(() => expect(listTasks).toHaveBeenCalledTimes(3));
    await user.click(
      within(screen.getByRole("group", { name: "Which questions" })).getByRole("button", { name: "All questions" }),
    );
    await waitFor(() => expect(listTasks).toHaveBeenCalledTimes(6));
    const again = listCalls().slice(3);
    expect(again.filter((o) => o.inbox === "questions-team").every((o) => o.forMe === false)).toBe(true);
    expect(again.find((o) => o.inbox === "default")?.forMe).toBeUndefined();
  });
});
