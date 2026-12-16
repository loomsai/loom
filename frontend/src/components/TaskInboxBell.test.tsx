import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { TaskInboxBell } from "./TaskInboxBell";

// The header bell asks `task.counts` once for the selected namespace and the open questions
// of every namespace the person reads (after paint, then every minute while visible),
// counts the questions for the person, triage and blocked on a person, and opens the Tasks
// view on a question or an inbox. Nothing is read before the membership list is known, or
// for a person who reads no namespace that holds tasks.

const COUNTS = [
  { inbox: "private-bot", status: "triage", blocked_on: "", n: 2, oldest: "2026-09-20T01:00:00" },
  { inbox: "private-bot", status: "todo", blocked_on: "", n: 7, oldest: "2026-09-20T02:00:00" },
  { inbox: "pool", status: "blocked", blocked_on: "human", n: 1, oldest: "2026-09-19T00:00:00" },
  { inbox: "pool", status: "blocked", blocked_on: "sender", n: 5, oldest: "2026-09-18T00:00:00" },
];

vi.mock("../api/taskCounts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/taskCounts")>();
  const taskCounts = vi.fn(
    async (_id: { org: string; namespace: string }, _opts: { questionNamespaces?: readonly string[] } = {}) => ({
      counts: COUNTS as import("../api/tasks").InboxCount[],
      questions: [] as import("../api/tasks").QuestionCountRow[],
      questionNamespacesRead: [] as string[],
      ignoredArgs: [] as string[],
    }),
  );
  // No sharing between tests: each read reaches the mock.
  return {
    ...actual,
    taskCounts,
    sharedTaskCounts: (id: { org: string; namespace: string }, fleet: readonly string[]) =>
      taskCounts(id, { questionNamespaces: fleet }),
  };
});
vi.mock("../api/tasks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/tasks")>();
  return { ...actual, listTasks: vi.fn(async () => ({ tasks: [], truncated: false, ignoredArgs: [] })) };
});
import { taskCounts } from "../api/taskCounts";
import { listTasks, type QuestionCountRow, type TaskListRow } from "../api/tasks";

const viewer: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["team"],
};
const row = (role: MyNamespaceEntry["role"], kind: MyNamespaceEntry["kind"] = "memory"): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind,
});

function seed(whoami: WhoAmI, mine: MyNamespaceEntry[] | null, membershipSettled = true) {
  useStore.setState({
    authed: true,
    whoami,
    myNamespaces: mine,
    membershipSettled,
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    view: "memories",
  });
}

const questionRow = (
  namespace: string,
  inbox: string,
  forMe: boolean,
  n: number,
  oldest: string,
): QuestionCountRow => ({
  namespace,
  inbox,
  for_me: forMe,
  n,
  oldest,
});

function answerWith(questions: QuestionCountRow[], read: string[], ignoredArgs: string[] = []) {
  vi.mocked(taskCounts).mockImplementation(async () => ({
    counts: COUNTS,
    questions,
    questionNamespacesRead: read,
    ignoredArgs,
  }));
}

const question = (id: string, inbox: string, created: string): TaskListRow =>
  ({
    task_id: id,
    inbox,
    title: `Question ${id}`,
    created_at: created,
    deadline: null,
    q_addressed_to: "",
  }) as unknown as TaskListRow;

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

describe("TaskInboxBell", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    answerWith([], []);
    vi.mocked(listTasks).mockResolvedValue({ tasks: [], truncated: false, ignoredArgs: [] });
    resetNamespaceRoleCache();
    sessionStorage.clear();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    useStore.setState({
      whoami: null,
      myNamespaces: null,
      membershipSettled: false,
      identity: null,
      view: "memories",
    });
  });

  it("reads the counts once and badges triage + blocked on a person (not the five blocked on the sender)", async () => {
    seed(viewer, [row("viewer")]);
    render(<TaskInboxBell />);
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(1));
    expect(vi.mocked(taskCounts).mock.calls[0][0]).toEqual({ org: "dev", namespace: "team" });
    await screen.findByText("3");
    await settle();
    expect(taskCounts).toHaveBeenCalledTimes(1);
  });

  it("reads nothing before the membership list is known, then once", async () => {
    seed(viewer, null, false);
    render(<TaskInboxBell />);
    await settle();
    expect(taskCounts).not.toHaveBeenCalled();
    // The boot's membership read failed: the selected memory namespace alone is the fleet.
    act(() => useStore.setState({ membershipSettled: true }));
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(1));
    expect(vi.mocked(taskCounts).mock.calls[0][1]).toEqual({ questionNamespaces: ["team"] });
    await settle();
    expect(taskCounts).toHaveBeenCalledTimes(1);
  });

  it("reads task.counts once for the whole fleet, and counts the questions for the person", async () => {
    answerWith(
      [
        questionRow("team", "questions-team", true, 1, "2026-09-20T01:00:00"),
        questionRow("team", "questions-team", false, 4, "2026-09-19T01:00:00"),
        questionRow("factory", "questions-factory", true, 1, "2026-09-18T01:00:00"),
      ],
      ["team", "factory"],
    );
    seed(viewer, [row("viewer"), { ...row("writer"), namespace: "factory" }, { ...row("viewer"), namespace: "bench" }]);
    render(<TaskInboxBell />);
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(1));
    expect(vi.mocked(taskCounts).mock.calls[0]).toEqual([
      { org: "dev", namespace: "team" },
      { questionNamespaces: ["team", "bench", "factory"] },
    ]);
    // 2 questions for the person + 2 in triage + 1 blocked on a person.
    await screen.findByText("5");
    expect(
      screen.getByRole("button", { name: "2 questions for you, 2 tasks in triage, 1 task blocked on a person" }),
    ).toBeInTheDocument();
  });

  it("a namespace missing from question_namespaces_read counts nothing", async () => {
    answerWith(
      [
        questionRow("team", "questions-team", true, 1, "2026-09-20T01:00:00"),
        questionRow("factory", "questions-factory", true, 4, "2026-09-18T01:00:00"),
      ],
      ["team"],
    );
    seed(viewer, [row("viewer"), { ...row("viewer"), namespace: "factory" }]);
    render(<TaskInboxBell />);
    expect(
      await screen.findByRole("button", { name: "1 question for you, 2 tasks in triage, 1 task blocked on a person" }),
    ).toBeInTheDocument();
  });

  it("a server that ignores question_namespaces shows no question part", async () => {
    answerWith([questionRow("team", "questions-team", true, 3, "2026-09-20T01:00:00")], [], ["question_namespaces"]);
    seed(viewer, [row("viewer")]);
    render(<TaskInboxBell />);
    expect(
      await screen.findByRole("button", { name: "2 tasks in triage, 1 task blocked on a person" }),
    ).toBeInTheDocument();
  });

  it("reads again every minute while visible", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    seed(viewer, [row("viewer")]);
    render(<TaskInboxBell />);
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(1));
    await act(async () => {
      vi.advanceTimersByTime(60_000);
    });
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(2));
  });

  it("a question in another namespace switches to it and opens it on the Tasks page", async () => {
    answerWith([questionRow("factory", "questions-factory", true, 1, "2026-09-18T01:00:00")], ["team", "factory"]);
    vi.mocked(listTasks).mockResolvedValue({
      tasks: [question("q-1", "questions-factory", "2026-09-18T01:00:00")],
      truncated: false,
      ignoredArgs: [],
    });
    seed(viewer, [row("viewer"), { ...row("writer"), namespace: "factory" }]);
    const user = userEvent.setup();
    render(<TaskInboxBell />);
    const trigger = await screen.findByRole("button", {
      name: "1 question for you, 2 tasks in triage, 1 task blocked on a person",
    });
    await user.click(trigger);
    expect(await screen.findByText("Questions for you · 1")).toBeInTheDocument();
    expect(vi.mocked(listTasks).mock.calls[0]).toEqual([
      { org: "dev", namespace: "factory" },
      expect.objectContaining({
        inbox: "questions-factory",
        kinds: ["question"],
        statuses: ["blocked"],
        forMe: true,
        limit: 5,
      }),
    ]);
    await user.click(await screen.findByText("Question q-1"));
    const st = useStore.getState();
    expect(st.identity?.namespace).toBe("factory");
    expect(st.view).toBe("tasks");
    const q = new URLSearchParams(window.location.search);
    expect(q.get("inbox")).toBe("questions-factory");
    expect(q.get("task")).toBe("q-1");
    expect(st.arriveFocus).toBe("task-panel:q-1");
    await settle();
    // The arrival owns the focus: Radix does not hand it back to the trigger.
    expect(document.activeElement).not.toBe(trigger);
  });

  it("reads the questions again on each open", async () => {
    answerWith([questionRow("team", "questions-team", true, 2, "2026-09-18T01:00:00")], ["team"]);
    vi.mocked(listTasks)
      .mockResolvedValueOnce({
        tasks: [
          question("q-1", "questions-team", "2026-09-18T01:00:00"),
          question("q-2", "questions-team", "2026-09-19T01:00:00"),
        ],
        truncated: false,
        ignoredArgs: [],
      })
      .mockResolvedValueOnce({
        tasks: [question("q-2", "questions-team", "2026-09-19T01:00:00")],
        truncated: false,
        ignoredArgs: [],
      });
    seed(viewer, [row("viewer")]);
    const user = userEvent.setup();
    render(<TaskInboxBell />);
    const trigger = await screen.findByRole("button", { name: /^2 questions for you/ });
    await user.click(trigger);
    expect(await screen.findByText("Question q-1")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByText("Question q-1")).not.toBeInTheDocument());
    await user.click(trigger);
    expect(await screen.findByText("Question q-2")).toBeInTheDocument();
    expect(listTasks).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("Question q-1")).not.toBeInTheDocument();
  });

  it("questions answered since the count leave a line that says none waits", async () => {
    answerWith([questionRow("team", "questions-team", true, 2, "2026-09-18T01:00:00")], ["team"]);
    seed(viewer, [row("viewer")]);
    const user = userEvent.setup();
    render(<TaskInboxBell />);
    await user.click(await screen.findByRole("button", { name: /^2 questions for you/ }));
    expect(await screen.findByText("No question waits for you now.")).toBeInTheDocument();
    expect(screen.getByText("Questions for you · 2")).toBeInTheDocument();
  });

  it("an unknown role, or a code namespace, sends nothing and renders no bell", async () => {
    seed(viewer, []);
    const { container } = render(<TaskInboxBell />);
    await settle();
    expect(taskCounts).not.toHaveBeenCalled();
    expect(container).toBeEmptyDOMElement();
    cleanup();
    seed(viewer, [row("admin", "code")]);
    render(<TaskInboxBell />);
    await settle();
    expect(taskCounts).not.toHaveBeenCalled();
  });

  it("the dropdown lists inboxes with something waiting and opens the Tasks view on one", async () => {
    seed(viewer, [row("viewer")]);
    const user = userEvent.setup();
    render(<TaskInboxBell />);
    await screen.findByText("3");
    await user.click(screen.getByRole("button", { name: "2 tasks in triage, 1 task blocked on a person" }));
    // The list loads on the first open.
    expect(await screen.findByText("private-bot")).toBeInTheDocument();
    expect(screen.getByText("2 in triage", { exact: false })).toBeInTheDocument();
    expect(
      screen.getByText("1 blocked on a person · 5 blocked on a sender or external event", { exact: false }),
    ).toBeInTheDocument();
    // The arrow is drawn, not spoken.
    expect(screen.getByRole("button", { name: /^private-bot.* Open$/ })).toBeInTheDocument();
    await user.click(screen.getByText("pool"));
    expect(useStore.getState().view).toBe("tasks");
    expect(new URLSearchParams(window.location.search).get("inbox")).toBe("pool");
  });

  it("opens an inbox as a new entry, leaving the page it left as it was", async () => {
    seed(viewer, [row("viewer")]);
    window.history.replaceState({ loomInspect: { key: "a/b", agent: "*" } }, "", "/memories?memory=a%2Fb");
    const user = userEvent.setup();
    render(<TaskInboxBell />);
    await screen.findByText("3");
    await user.click(screen.getByRole("button", { name: "2 tasks in triage, 1 task blocked on a person" }));
    await user.click(await screen.findByText("pool"));
    expect(window.location.pathname).toBe("/tasks");
    expect(window.location.search).toBe("?namespace=team&inbox=pool");
    // Back: the page left keeps its URL and the state the app keeps in it.
    await act(async () => {
      window.history.back();
      await new Promise((r) => window.addEventListener("popstate", r, { once: true }));
    });
    expect(window.location.pathname + window.location.search).toBe("/memories?memory=a%2Fb");
    expect((window.history.state as Record<string, unknown>).loomInspect).toEqual({ key: "a/b", agent: "*" });
  });

  it("a count read that a newer one overtook never replaces it", async () => {
    // The minute's read is still out when a task change reads again, and it answers last.
    const triage = (n: number) => [
      { inbox: "pool", status: "triage", blocked_on: "", n, oldest: "2026-09-20T01:00:00" },
    ];
    const answer = (counts: ReturnType<typeof triage>) => ({
      counts,
      questions: [],
      questionNamespacesRead: [],
      ignoredArgs: [],
    });
    let resolveFirst: (v: ReturnType<typeof answer>) => void = () => {};
    vi.mocked(taskCounts)
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveFirst = r;
          }),
      )
      .mockImplementationOnce(async () => answer(triage(1)));
    seed(viewer, [row("viewer")]);
    render(<TaskInboxBell />);
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(1));
    act(() => useStore.setState((st) => ({ taskCountsSeq: st.taskCountsSeq + 1 })));
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(2));
    await screen.findByText("1");
    await act(async () => resolveFirst(answer(triage(5))));
    await settle();
    expect(screen.getByText("1")).toBeInTheDocument();
    expect(screen.queryByText("5")).not.toBeInTheDocument();
    expect(sessionStorage.getItem("loom_badge_v1:taskbell:dev/team|team")).toContain('"n":1');
  });

  it("a count read for the namespace it moved off never badges the new one", async () => {
    // team has 5 in triage, other has none; team's task.counts resolves after the switch.
    const triage = [{ inbox: "pool", status: "triage", blocked_on: "", n: 5, oldest: "2026-09-20T01:00:00" }];
    const answer = (counts: typeof triage) => ({ counts, questions: [], questionNamespacesRead: [], ignoredArgs: [] });
    let resolveTeam: (v: ReturnType<typeof answer>) => void = () => {};
    vi.mocked(taskCounts)
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveTeam = r;
          }),
      )
      .mockImplementationOnce(async () => answer([]));
    seed(viewer, [row("viewer"), { ...row("viewer"), namespace: "other" }]);
    render(<TaskInboxBell />);
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(1));
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    await waitFor(() => expect(taskCounts).toHaveBeenCalledTimes(2));
    expect(vi.mocked(taskCounts).mock.calls[1][0]).toEqual({ org: "dev", namespace: "other" });
    await act(async () => resolveTeam(answer(triage)));
    await settle();
    expect(screen.queryByText("5")).not.toBeInTheDocument();
    // team's answer is still remembered for team's fleet.
    expect(sessionStorage.getItem("loom_badge_v1:taskbell:dev/team|team,other")).toContain('"n":5');
  });
});
