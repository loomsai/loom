import * as RadixDialog from "@radix-ui/react-dialog";
import { useState } from "react";
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Inbox, TaskEvent, TaskListRow, TaskRow, TaskStatus } from "../../api/tasks";
import { TaskPanel } from "./TaskPanel";
import { listTime } from "../../lib/format";
import { useStore, viewHref } from "../../lib/state";
import { must } from "../../test/must";

// The panel is a document, the footer is the verb. Sections come from the brief; the
// timeline reads newest first with heartbeats folded; each status offers its own actions,
// primary first.

const INBOX: Inbox = {
  org: "dev",
  inbox: "private-bot",
  owner_agent: "reporter",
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
};
const NOW = Date.now();
const iso = (minAgo: number) => new Date(NOW - minAgo * 60_000).toISOString().replace(/\.\d+Z$/, "");

const listRow = (status: TaskStatus, extra: Partial<TaskListRow> = {}): TaskListRow => ({
  task_id: "0123456789abcdef",
  inbox: "private-bot",
  kind: "security_finding",
  priority: 1,
  status,
  reason: "",
  blocked_on: "",
  not_before: null,
  resume_at: null,
  deadline: null,
  defer_count: 0,
  title: "UB in JSONObjectReader on truncated input",
  from_agent: "reporter-public",
  from_subject: "sa:reporter-public-1a2b3c",
  owner: "",
  lease_until: null,
  parent_task_id: null,
  disclosure: "confidential",
  created_at: iso(42),
  updated_at: iso(2),
  version: 3,
  ...extra,
});
const fullRow = (status: TaskStatus, extra: Partial<TaskRow> = {}): TaskRow => ({
  ...listRow(status),
  org: "dev",
  namespace: "team",
  origin: "",
  attempt: 0,
  fence: 0,
  last_actor: "",
  brief: {
    objective: "Confirm and file in example-private; do not disclose publicly.",
    acceptance_criteria: ["Private issue filed with the reproducer", "Verdict recorded"],
    inputs: {
      pr: "ClickHouse/ClickHouse#120507",
      span: "src/Parsers/ASTJSONReadHelpers.cpp:87",
      test: "03011_json_read_expr_child_ub.sql",
      asan_log: "https://s3.example/asan-1.txt",
      expected: "exception 36",
    },
    constraints: "Confidential. The reproducer must not appear in any public artifact.",
  },
  outcome: {},
  ...extra,
});
const ev = (seq: number, event: string, actor: string, minAgo: number, extra: Partial<TaskEvent> = {}): TaskEvent => ({
  seq,
  task_id: "0123456789abcdef",
  inbox: "private-bot",
  event,
  from_status: "",
  to_status: "",
  actor,
  agent: "",
  fence: 0,
  version: seq,
  reason: "",
  patch: {},
  note: "",
  ts: iso(minAgo),
  ...extra,
});

vi.mock("../../api/tasks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/tasks")>();
  return {
    ...actual,
    getTask: vi.fn(async () => fullRow("todo")),
    taskHistory: vi.fn(async () => [
      ev(1, "created", "process:reporter-public", 42),
      ev(2, "accepted", "human:alice@example.com", 30),
      ev(3, "claimed", "process:reporter", 20, { note: "lease 1,800 s" }),
      ev(4, "heartbeat", "process:reporter", 15),
      ev(5, "heartbeat", "process:reporter", 10),
      ev(6, "heartbeat", "process:reporter", 5),
      ev(7, "lease_expired", "process:task_lease_sweep", 1, { reason: "lease of 'reporter' expired" }),
    ]),
    listPolicies: vi.fn(async () => []),
    listTasks: vi.fn(async () => ({ tasks: [], truncated: false, ignoredArgs: [] })),
  };
});
import { getTask, listPolicies, listTasks, taskHistory } from "../../api/tasks";
// A question's panel reads its precedents and its decision.
vi.mock("../../api/decisions", () => ({
  listPrecedents: vi.fn(async () => ({ precedents: [], ignoredArgs: [] })),
  readDecision: vi.fn(async () => null),
}));

const identity = { org: "dev", namespace: "team" };
const noop = () => undefined;

function mount(status: TaskStatus, extra: Partial<TaskRow> = {}, props: Partial<Parameters<typeof TaskPanel>[0]> = {}) {
  vi.mocked(getTask).mockResolvedValueOnce(fullRow(status, extra));
  const onAction = vi.fn();
  render(
    <TaskPanel
      identity={identity}
      row={listRow(status, extra)}
      inboxes={[INBOX]}
      now={NOW}
      reloadKey={0}
      onClose={noop}
      onAction={onAction}
      onOpenTask={noop}
      writeReason={null}
      answerReason={null}
      {...props}
    />,
  );
  return onAction;
}

describe("TaskPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });
  afterEach(cleanup);

  it("an http(s) origin is a link that opens in a new tab; another origin is text", async () => {
    mount("todo", { origin: "https://github.com/ClickHouse/loom/issues/12" });
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    const link = await within(panel).findByRole("link", {
      name: "https://github.com/ClickHouse/loom/issues/12 (opens in a new tab)",
    });
    expect(link).toHaveAttribute("href", "https://github.com/ClickHouse/loom/issues/12");
    expect(link).toHaveAttribute("target", "_blank");
    cleanup();
    mount("todo", { origin: "jira:ABC-1" });
    const again = await screen.findByRole("complementary", { name: "Task detail" });
    expect(await within(again).findByText(/jira:ABC-1/)).toBeInTheDocument();
    expect(within(again).queryByRole("link", { name: /jira:ABC-1/ })).toBeNull();
  });

  it("a question's bar answers and dismisses, gated by question.answer's role, and its title is the arrival's", async () => {
    const question = {
      kind: "question",
      status: "blocked" as const,
      brief: {
        v: 1,
        question: "Which retry policy?",
        options: [
          { id: "a", label: "Three tries" },
          { id: "b", label: "Five tries" },
        ],
        recommended: "a",
      },
    };
    const onAction = mount("blocked", question, { answerReason: "Needs the writer role in team." });
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    await within(panel).findByText("Which retry policy?");
    expect(within(panel).getByRole("heading", { name: /UB in JSONObjectReader/ })).toHaveAttribute(
      "data-focus-key",
      "task-panel:0123456789abcdef",
    );
    // No Objective: the question is the body.
    expect(within(panel).queryByRole("heading", { name: "Objective" })).toBeNull();
    const answer = within(panel).getByRole("button", { name: "Answer" });
    const dismiss = within(panel).getByRole("button", { name: "Dismiss…" });
    expect(answer).toHaveAttribute("aria-disabled", "true");
    expect(dismiss).toHaveAttribute("aria-disabled", "true");
    await userEvent.setup().click(answer);
    expect(onAction).not.toHaveBeenCalled();
  });

  it("a question offers Answer only once its brief reads; Dismiss… is there from the start", async () => {
    let answer!: (t: TaskRow) => void;
    vi.mocked(getTask).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const question = { kind: "question", status: "blocked" as const };
    render(
      <TaskPanel
        identity={identity}
        row={listRow("blocked", question)}
        inboxes={[INBOX]}
        now={NOW}
        reloadKey={0}
        onClose={noop}
        onAction={vi.fn()}
        onOpenTask={noop}
        writeReason={null}
        answerReason={null}
      />,
    );
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    // The options come with task.get.
    expect(within(panel).queryByRole("button", { name: "Answer" })).toBeNull();
    expect(within(panel).getByRole("button", { name: "Dismiss…" })).toBeInTheDocument();
    await act(async () => answer(fullRow("blocked", { ...question, brief: { v: 2 } })));
    await within(panel).findByText("This question's details can't be read.");
    expect(within(panel).queryByRole("button", { name: "Answer" })).toBeNull();
    expect(within(panel).getByRole("button", { name: "Dismiss…" })).toBeInTheDocument();
  });

  it("renders the brief as sections with links and mono where the value asks for it, and the header names the handoff", async () => {
    mount("todo");
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    await within(panel).findByText("Confirm and file in example-private; do not disclose publicly.");
    expect(within(panel).getByRole("heading", { name: "Objective" })).toBeInTheDocument();
    expect(
      must(
        within(panel).getByRole("heading", { name: "Acceptance criteria" }).parentElement,
        "Acceptance criteria section",
      ).querySelectorAll("li"),
    ).toHaveLength(2);
    expect(
      within(panel).getByRole("link", { name: "ClickHouse/ClickHouse#120507 (opens in a new tab)" }),
    ).toHaveAttribute("href", "https://github.com/ClickHouse/ClickHouse/issues/120507");
    expect(within(panel).getByText("src/Parsers/ASTJSONReadHelpers.cpp:87")).toHaveClass("font-mono");
    expect(within(panel).getByText("03011_json_read_expr_child_ub.sql")).toHaveClass("font-mono");
    expect(within(panel).getByRole("link", { name: /s3.example\/asan-1.txt/ })).toHaveAttribute(
      "href",
      "https://s3.example/asan-1.txt",
    );
    expect(within(panel).getByText("exception 36")).not.toHaveClass("font-mono");
    expect(within(panel).getByText(/The reproducer must not appear/)).toHaveClass("tq-constraint");
    expect(within(panel).getByText("from reporter-public")).toBeInTheDocument();
    // The hand-off arrow is an icon; its text says "to".
    const handed = within(panel).getByText((_, el) => el?.tagName === "SPAN" && el.textContent === "to private-bot");
    expect(handed.querySelector("svg")).not.toBeNull();
    // The id is in the More menu (Copy id), not a truncated string in the header.
    expect(within(panel).queryByText("01234567…")).toBeNull();
    expect(
      within(panel)
        .getByText(/· posted/)
        .querySelector("time"),
    ).toHaveTextContent("42m ago");
    expect(getTask).toHaveBeenCalledTimes(1);
    expect(taskHistory).toHaveBeenCalledTimes(1);
    expect(listPolicies).not.toHaveBeenCalled(); // only a triage task reads the rule
    expect(listTasks).not.toHaveBeenCalled();
  });

  it("the timeline reads newest first, folds heartbeats, and tells a person, an agent and the sweeper apart", async () => {
    mount("todo");
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    await within(panel).findByText("lease expired");
    const items = must(
      within(panel).getByRole("heading", { name: "Timeline" }).parentElement,
      "Timeline section",
    ).querySelectorAll("li");
    const events = [...items].map((li) => must(li.querySelector("b"), "event label").textContent);
    expect(events).toEqual(["lease expired", "3 heartbeats", "claimed", "accepted", "posted"]);
    const kinds = [...items].map((li) => must(li.querySelector(".ic"), "event icon").getAttribute("data-kind"));
    expect(kinds).toEqual(["sweeper", "bot", "bot", "human", "bot"]);
    // Click UI icons, not letters standing in for them.
    for (const li of items) expect(must(li.querySelector(".ic"), "event icon").querySelector("svg")).not.toBeNull();
    expect(within(panel).getByText("lease of 'reporter' expired")).toBeInTheDocument();
  });

  it("a triage task shows the poster's record and the rule with its evidence check", async () => {
    vi.mocked(listPolicies).mockResolvedValueOnce([
      {
        org: "dev",
        inbox: "private-bot",
        poster: "sa:reporter-public-1a2b3c",
        kind: "*",
        mode: "review",
        require_evidence: ["inputs.pr", "repro"],
        set_by: "",
        set_at: "",
        version: 1,
      },
    ]);
    vi.mocked(listTasks).mockResolvedValueOnce({
      tasks: [listRow("done"), listRow("done"), listRow("wont_do"), listRow("triage")],
      truncated: false,
      ignoredArgs: [],
    });
    mount("triage");
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    const record = await within(panel).findByLabelText(
      "4 tasks from this poster: 2 done, 1 won't do, 0 failed, 1 open",
    );
    // Each count is the dashboard's one stat tile (ui/Stat, Click UI's BigStat).
    expect(record.querySelectorAll("[class*='big-stat__title']")).toHaveLength(4);
    await within(panel).findByText(/Rule:/);
    expect(within(panel).getByText("review")).toBeInTheDocument();
    expect(within(panel).getByText("inputs.pr")).toBeInTheDocument();
    expect(within(panel).getByText(/missing/)).toBeInTheDocument();
    expect(vi.mocked(listTasks).mock.calls[0][1]).toMatchObject({
      inbox: "private-bot",
      postedBy: "sa:reporter-public-1a2b3c",
      fields: ["status", "kind", "created_at"],
    });
  });

  const footerOf = async () =>
    within(await screen.findByRole("complementary", { name: "Task detail" })).getByLabelText("Actions");
  const buttons = (el: HTMLElement) =>
    within(el)
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? b.textContent);

  // The action bar sits under the header, in view at any height: one primary, at most one
  // secondary, every other move under More.
  it("actions per status: triage accepts, todo starts or defers, in progress finishes or fails; the rest under More", async () => {
    const onAction = mount("triage");
    let f = await footerOf();
    expect(buttons(f)).toEqual(["More actions", "Won't do…", "Accept"]);
    await userEvent.setup().click(within(f).getByRole("button", { name: "Accept" }));
    expect(onAction).toHaveBeenCalledWith("accept", expect.objectContaining({ task_id: "0123456789abcdef" }));
    cleanup();

    mount("todo");
    f = await footerOf();
    expect(buttons(f)).toEqual(["More actions", "Defer…", "Start"]);
    let user = userEvent.setup();
    await user.click(within(f).getByRole("button", { name: "More actions" }));
    expect(screen.getAllByRole("menuitem").map((m) => m.textContent)).toEqual([
      "Block…",
      "Won't do…",
      "Edit brief",
      "Reassign…",
      "Cancel task…",
      "Copy id",
    ]);
    cleanup();

    mount("in_progress", { owner: "reporter", lease_until: iso(-22) });
    f = await footerOf();
    expect(buttons(f)).toEqual(["More actions", "Fail…", "Mark done…"]);
    const panel = screen.getByRole("complementary", { name: "Task detail" });
    expect(panel).toHaveTextContent("claimed by reporter · lease ends in 22m");
    user = userEvent.setup();
    await user.click(within(f).getByRole("button", { name: "More actions" }));
    expect(screen.getAllByRole("menuitem").map((m) => m.textContent)).toEqual([
      "Block…",
      "Defer…",
      "Won't do…",
      "Cancel task…",
      "Copy id",
    ]);
  });

  it("footer per status: blocked unblocks, deferred resumes now (task.resume) and says when the sweeper would, closed short of done reopens, done only copies", async () => {
    mount("blocked", { blocked_on: "sender", reason: "need the exact server flags" });
    let f = await footerOf();
    expect(buttons(f)).toEqual(["More actions", "Won't do…", "Unblock"]);
    expect(screen.getByRole("heading", { name: "Blocked on sender" })).toBeInTheDocument();
    // Why it waits comes first, then the brief; the actions sit above them both.
    await screen.findByText(/Confirm and file/);
    const order = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
    expect(order.slice(0, 2)).toEqual(["Blocked on sender", "Objective"]);
    expect(
      f.compareDocumentPosition(screen.getByRole("heading", { name: "Blocked on sender" })) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.getByText("need the exact server flags")).toBeInTheDocument();
    cleanup();

    const onAction = mount("deferred", { reason: "binary for merge SHA not built yet", resume_at: iso(-120) });
    f = await footerOf();
    expect(buttons(f)).toEqual(["More actions", "Won't do…", "Resume now"]);
    expect(screen.getByRole("complementary", { name: "Task detail" })).toHaveTextContent("resumes in 2h");
    expect(screen.getByRole("heading", { name: "Deferred · resumes in 2h" })).toBeInTheDocument();
    await userEvent.setup().click(within(f).getByRole("button", { name: "Resume now" }));
    expect(onAction).toHaveBeenCalledWith("resume", expect.anything());
    cleanup();

    mount("failed", { reason: "bisect: no good build" });
    f = await footerOf();
    expect(buttons(f)).toEqual(["More actions", "Reopen…"]);
    expect(screen.getByRole("heading", { name: "Reason" })).toBeInTheDocument();
    cleanup();

    mount("done", {
      outcome: { issue_url: "https://github.com/ClickHouse/example-private/issues/4121", verdict: "confirmed" },
    });
    f = await footerOf();
    expect(buttons(f)).toEqual(["More actions"]);
    await screen.findByRole("heading", { name: "Outcome" });
    expect(
      screen.getByRole("link", {
        name: "https://github.com/ClickHouse/example-private/issues/4121 (opens in a new tab)",
      }),
    ).toBeInTheDocument();
  });

  it("without write access the footer holds the moves, unavailable with the reason, and a click sends nothing", async () => {
    const reason = "Needs writer on team. An admin of it can grant that.";
    const onAction = mount("triage", {}, { writeReason: reason });
    const f = await footerOf();
    const accept = within(f).getByRole("button", { name: "Accept" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription(reason);
    await userEvent.setup().click(accept);
    expect(onAction).not.toHaveBeenCalled();
  });

  it("a task the read does not find shows only that, with no brief to wait on and no actions", async () => {
    vi.mocked(getTask).mockResolvedValueOnce(null);
    render(
      <TaskPanel
        identity={identity}
        row={listRow("triage")}
        inboxes={[INBOX]}
        now={NOW}
        reloadKey={0}
        writeReason={null}
        answerReason={null}
        onClose={noop}
        onAction={noop}
        onOpenTask={noop}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("This task is not visible to you, or no longer exists.");
    expect(screen.queryByRole("heading", { name: "Objective" })).toBeNull();
    // Past the loader's 300 ms delay, so a brief loader would be showing by now.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 350));
    });
    expect(screen.queryByText("Loading the brief")).toBeNull();
    expect(screen.queryByRole("group", { name: "Actions" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();
  });

  it("reads again when the page bumps reloadKey after an action", async () => {
    vi.mocked(getTask).mockResolvedValue(fullRow("todo"));
    const { rerender } = render(
      <TaskPanel
        identity={identity}
        row={listRow("todo")}
        inboxes={[INBOX]}
        now={NOW}
        reloadKey={0}
        writeReason={null}
        answerReason={null}
        onClose={noop}
        onAction={noop}
        onOpenTask={noop}
      />,
    );
    await waitFor(() => expect(getTask).toHaveBeenCalledTimes(1));
    rerender(
      <TaskPanel
        identity={identity}
        row={listRow("todo")}
        inboxes={[INBOX]}
        now={NOW}
        reloadKey={1}
        writeReason={null}
        answerReason={null}
        onClose={noop}
        onAction={noop}
        onOpenTask={noop}
      />,
    );
    await waitFor(() => expect(getTask).toHaveBeenCalledTimes(2));
    expect(taskHistory).toHaveBeenCalledTimes(2);
  });

  // The weekly reminder Loom posts: blocked on a person, with the brief the server wrote.
  const REMINDER_BRIEF = {
    objective: "Waiting in team: 3 overdue, 1 due soon, 4 pending proposals (oldest 15 days), 1 open report.",
    namespace: "team",
    week: "2027-W03",
    stewardship: { missing: 0, never_reviewed: 0, out_of_date: 0, overdue: 3, due: 1, nobody_to_act: 2 },
    responsible: [
      { account: "ana@example.com", items: 3 },
      { account: "lead@example.com", items: 1 },
    ],
    accounts: ["ana@example.com", "lead@example.com"],
    more_accounts: 4,
    waiting: { drafts_pending: 0, proposals_oldest_days: 15, proposals_pending: 4, reports_open: 1 },
    url: "https://loom.example/admin/review_queue?namespace=team&tab=stewardship",
  };
  const reminder = (brief: Record<string, unknown> = REMINDER_BRIEF): Partial<TaskRow> => ({
    kind: "namespace_reminder",
    priority: 3,
    blocked_on: "human",
    title: "Weekly reminder for team",
    from_agent: "namespace_reminder",
    from_subject: "process:namespace_reminder",
    disclosure: "internal",
    brief,
  });
  const menuItems = async (footer: HTMLElement) => {
    await userEvent.click(within(footer).getByRole("button", { name: "More actions" }));
    return screen.getAllByRole("menuitem").map((m) => m.textContent);
  };

  // Fails when a reminder offers Unblock or Reopen (which queue it for an agent), the Won't do
  // dialog or Edit brief, or when Dismiss is not the press that closes it. The page sends the
  // press as task.wont_do with the reason "dismissed" (Tasks.test.tsx).
  it("a reminder's primary is Dismiss, on the press, with Cancel under More", async () => {
    const onAction = mount("blocked", reminder());
    const f = await footerOf();
    expect(buttons(f)).toEqual(["More actions", "Dismiss"]);
    await userEvent.click(within(f).getByRole("button", { name: "Dismiss" }));
    expect(onAction).toHaveBeenCalledTimes(1);
    expect(onAction).toHaveBeenCalledWith("dismiss", expect.objectContaining({ task_id: "0123456789abcdef" }));
    expect(await menuItems(f)).toEqual(["Cancel task…", "Copy id"]);
    cleanup();

    // Once closed it offers no move: Reopen would put it in To do.
    for (const status of ["wont_do", "cancelled"] as const) {
      mount(status, { ...reminder(), reason: "dismissed" });
      const closed = await footerOf();
      expect(buttons(closed)).toEqual(["More actions"]);
      expect(await menuItems(closed)).toEqual(["Copy id"]);
      cleanup();
    }
  });

  // Fails when the counts print as raw keys, a zero is drawn, a number is not the brief's, or
  // the section does not say the counts are those of the post.
  it("a reminder shows its counts under When posted with the creation time and no Edit brief", async () => {
    mount("blocked", reminder());
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    await within(panel).findByText(REMINDER_BRIEF.objective);
    expect(
      within(panel)
        .getAllByRole("heading", { level: 3 })
        .map((h) => h.textContent),
    ).toEqual(["Objective", "When posted", "Should act", "Timeline"]);
    const section = (name: string) =>
      must(within(panel).getByRole("heading", { name }).closest(".tq-sec"), `${name} section`) as HTMLElement;
    const posted = section("When posted");
    // The time the task was posted, beside the title, and that the counts are of then.
    expect(posted).toHaveTextContent(/^When posted42m ago\. These counts are not refreshed\./);
    expect(
      [...posted.querySelectorAll("dt")].map((dt) => [dt.textContent, dt.nextElementSibling?.textContent]),
    ).toEqual([
      ["Overdue", "3"],
      ["Due soon", "1"],
      ["Nobody to act", "2"],
      ["Proposals waiting", "4"],
      ["Oldest proposal, days", "15"],
      ["Open reports", "1"],
    ]);
    expect([...section("Should act").querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "ana@example.com: 3 items",
      "lead@example.com: 1 item",
      "and 4 more",
    ]);
    // The brief's own keys are not printed as inputs.
    for (const raw of ["more accounts", "proposals pending", "accounts", "week"])
      expect(within(panel).queryByText(raw)).toBeNull();
    expect(await menuItems(await footerOf())).not.toContain("Edit brief");
    cleanup();

    // A brief with no account lists none, and one of another shape draws no count.
    mount("blocked", reminder({ objective: "Waiting in team: 1 open report.", namespace: "team", waiting: [] }));
    const bare = await screen.findByRole("complementary", { name: "Task detail" });
    await within(bare).findByText("Waiting in team: 1 open report.");
    expect(within(bare).queryByRole("heading", { name: "Should act" })).toBeNull();
    expect(within(bare).getByText("The reminder names no count.")).toBeInTheDocument();
  });

  // Fails when a reminder about the page's namespace leaves the app, or one about another
  // namespace opens this namespace's tab.
  it("the link is in-app for the page's namespace and the brief's address for another", async () => {
    window.history.replaceState(null, "", "/tasks?inbox=private-bot");
    mount("blocked", reminder());
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    expect(within(panel).queryByRole("link", { name: /Open Stewardship/ })).toBeNull();
    await userEvent.click(await within(panel).findByRole("button", { name: "Open Stewardship" }));
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("stewardship");
    cleanup();

    const url = "https://loom.example/admin/review_queue?namespace=support&tab=stewardship";
    mount("blocked", reminder({ ...REMINDER_BRIEF, namespace: "support", url }));
    const other = await screen.findByRole("complementary", { name: "Task detail" });
    expect(await within(other).findByRole("link", { name: /^Open Stewardship of support/ })).toHaveAttribute(
      "href",
      url,
    );
    expect(within(other).queryByRole("button", { name: "Open Stewardship" })).toBeNull();
    cleanup();

    // An address that is not absolute is no link: the namespace is named.
    mount(
      "blocked",
      reminder({ ...REMINDER_BRIEF, namespace: "support", url: "/admin/review_queue?namespace=support" }),
    );
    const named = await screen.findByRole("complementary", { name: "Task detail" });
    expect(await within(named).findByText("The items are in support.")).toBeInTheDocument();
    expect(within(named).queryByRole("link", { name: /Open Stewardship/ })).toBeNull();
    expect(within(named).queryByRole("button", { name: "Open Stewardship" })).toBeNull();
  });

  // The brief of a namespace with sources whose copies are withheld: a count and the epoch
  // second the first deletion is due at.
  const DUE = Math.floor(NOW / 1000) + 5 * 86_400;
  const withSources = (waiting: Record<string, unknown> = { sources_withheld: 2, sources_delete_at: DUE }) => ({
    ...REMINDER_BRIEF,
    waiting: { ...REMINDER_BRIEF.waiting, ...waiting },
  });
  const postedSection = async () => {
    const panel = await screen.findByRole("complementary", { name: "Task detail" });
    await within(panel).findByText(REMINDER_BRIEF.objective);
    const posted = within(panel).getByRole("heading", { name: "When posted" }).closest(".tq-sec");
    return must(posted, "When posted section") as HTMLElement;
  };

  // Fails when the deletion time is a count row, the sentence or its link is missing, one
  // source reads in the plural, or a brief without the keys draws a sentence.
  it("the two keys render as one sentence with the link", async () => {
    mount("blocked", reminder(withSources()));
    const posted = await postedSection();
    expect([...posted.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual([
      "Overdue",
      "Due soon",
      "Nobody to act",
      "Proposals waiting",
      "Oldest proposal, days",
      "Open reports",
    ]);
    const due = new Date(DUE * 1000).toISOString();
    const line = must(
      within(posted)
        .getByText(/withheld copies/)
        .closest("p"),
      "the sentence",
    );
    expect(line).toHaveTextContent(
      `2 sources have withheld copies; the first deletion is due ${listTime(due)}. Open Sources`,
    );
    expect(must(line.querySelector("time"), "the date")).toHaveAttribute("datetime", due);
    expect(within(line).getByRole("button", { name: "Open Sources" })).toBeInTheDocument();
    cleanup();

    // One source, and a brief with no deletion time: the first half alone.
    mount("blocked", reminder({ ...REMINDER_BRIEF, stewardship: {}, waiting: { sources_withheld: 1 } }));
    const alone = await postedSection();
    expect(alone).toHaveTextContent(/not refreshed\.1 source has withheld copies\. Open Sources$/);
    // The one time left is the task's creation, beside the title.
    expect(alone.querySelectorAll("time")).toHaveLength(1);
    expect(within(alone).queryByText("The reminder names no count.")).toBeNull();
    cleanup();

    // Neither key, or a time with no count: no sentence.
    for (const waiting of [{}, { sources_delete_at: DUE }]) {
      mount("blocked", reminder(withSources(waiting)));
      const none = await postedSection();
      expect(within(none).queryByText(/withheld copies/)).toBeNull();
      expect(within(none).queryByText(/Open Sources/)).toBeNull();
      cleanup();
    }
  });

  // Fails when the link of a reminder about the page's namespace leaves the app, or one
  // about another namespace opens this namespace's sources or an address the brief wrote.
  it("the link is in-app for the page's namespace and this dashboard's address for another", async () => {
    window.history.replaceState(null, "", "/tasks?inbox=private-bot");
    mount("blocked", reminder(withSources()));
    const posted = await postedSection();
    expect(within(posted).queryByRole("link", { name: /Open Sources/ })).toBeNull();
    await userEvent.click(within(posted).getByRole("button", { name: "Open Sources" }));
    expect(useStore.getState().view).toBe("knowledge");
    expect(window.location.pathname).toBe(viewHref("knowledge"));
    expect(new URLSearchParams(window.location.search).get("sources")).toBe("open");
    cleanup();

    mount("blocked", reminder({ ...withSources(), namespace: "support", url: "https://loom.example/elsewhere" }));
    const other = await postedSection();
    // A page load: every build serves /library, and the page moves it to /documents.
    expect(within(other).getByRole("link", { name: "Open Sources of support" })).toHaveAttribute(
      "href",
      "/library?namespace=support&sources=open",
    );
    expect(within(other).queryByRole("button", { name: /Open Sources/ })).toBeNull();
    cleanup();

    // A brief that names no namespace has the sentence and no link.
    mount("blocked", reminder({ ...withSources(), namespace: "" }));
    const unnamed = await postedSection();
    expect(unnamed).toHaveTextContent(/2 sources have withheld copies/);
    expect(within(unnamed).queryByText(/Open Sources/)).toBeNull();
  });

  // Under 1280 px the page renders the panel as a modal sheet: a dialog named by the task's
  // title that takes the focus, closes on Escape and hands the focus back to the task's row.
  it("as a sheet is a dialog that takes the focus, closes on Escape and returns it to the row", async () => {
    // Radix's Portal hands its child a ref to track it; the panel must take it.
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    vi.mocked(getTask).mockResolvedValueOnce(fullRow("todo"));
    const row = listRow("todo");
    function Page() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" data-task-id={row.task_id} onClick={() => setOpen(true)}>
            row
          </button>
          <RadixDialog.Root open={open} onOpenChange={setOpen}>
            <RadixDialog.Portal>
              {open && (
                <TaskPanel
                  identity={identity}
                  row={row}
                  inboxes={[INBOX]}
                  now={NOW}
                  reloadKey={0}
                  writeReason={null}
                  answerReason={null}
                  onClose={() => setOpen(false)}
                  onAction={noop}
                  onOpenTask={noop}
                  sheet
                />
              )}
            </RadixDialog.Portal>
          </RadixDialog.Root>
        </>
      );
    }
    const user = userEvent.setup();
    render(<Page />);
    await user.click(screen.getByRole("button", { name: "row" }));
    const dialog = await screen.findByRole("dialog", { name: row.title });
    expect(dialog).toHaveFocus();
    expect(screen.queryByRole("complementary", { name: "Task detail" })).toBeNull();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "row" })).toHaveFocus();
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/cannot be given refs/);
    errors.mockRestore();
  });
});
