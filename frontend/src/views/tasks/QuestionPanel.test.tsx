import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { RunGetResponse } from "../../api";
import type { TaskRow } from "../../api/tasks";
import { axeViolations } from "../../test/axe";
import { QuestionPanel } from "./QuestionPanel";

// A question's body in the task panel: the question, whom it is for, the options with the
// recommendation, its links, the precedents and the asking run read with the viewer's own
// grants, and once answered the answer, with the decision's words when it can be read.

vi.mock("../../api/decisions", () => ({
  listPrecedents: vi.fn(async () => ({ precedents: [], ignoredArgs: [] })),
  readDecision: vi.fn(async () => null),
}));
vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return { ...actual, getRun: vi.fn() };
});
vi.mock("../../api/tasks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/tasks")>();
  return { ...actual, cancelTask: vi.fn(), answerQuestion: vi.fn() };
});
// The review brief drawer reads on its own (its own tests cover it): here, what it is opened with.
vi.mock("../code/ReviewBriefDrawer", () => ({
  ReviewBriefDrawer: (p: { open: boolean; prNumber: number; target: { repo: string } }) =>
    p.open ? <p>{`Brief of PR #${p.prNumber} in ${p.target.repo}`}</p> : null,
}));
import { getRun } from "../../api";
import { listPrecedents, readDecision } from "../../api/decisions";
import { answerQuestion, cancelTask } from "../../api/tasks";

const identity = { org: "dev", namespace: "team" };

/** A panel section, by its heading. */
const sectionOf = (title: string): HTMLElement =>
  screen.getByRole("heading", { name: title }).closest<HTMLElement>(".tq-sec") ?? document.body;

const brief = (extra: Record<string, unknown> = {}) => ({
  v: 1,
  question: "Which retry policy should the importer use?",
  context: "The importer times out on large files.",
  options: [
    { id: "a", label: "Three tries", why: "Fails fast" },
    { id: "b", label: "Five tries", why: "Rides out a slow replica" },
  ],
  recommended: "a",
  recommended_reason: "The replica recovers within a minute.",
  links: { files: ["importer/retry.py"], pr_number: 0, urls: ["https://example.com/runbook"] },
  run_id: "run-1",
  run_namespace: "factory",
  addressed_to: "",
  asked_via: "mcp",
  ...extra,
});

const question = (extra: Partial<TaskRow> = {}): TaskRow =>
  ({
    task_id: "q-1",
    inbox: "questions-team",
    kind: "question",
    priority: 2,
    status: "blocked",
    reason: "",
    blocked_on: "human",
    not_before: null,
    resume_at: null,
    deadline: null,
    defer_count: 0,
    title: "Which retry policy should the importer use?",
    from_agent: "importer",
    from_subject: "sa:importer",
    owner: "",
    lease_until: null,
    parent_task_id: null,
    disclosure: "internal",
    created_at: "2026-09-20T00:00:00",
    updated_at: "2026-09-20T00:00:00",
    version: 1,
    org: "dev",
    namespace: "team",
    brief: brief(),
    outcome: {},
    origin: "",
    attempt: 0,
    fence: 0,
    last_actor: "",
    ...extra,
  }) as TaskRow;

const run = (status: string): RunGetResponse =>
  ({ found: true, run: { run_id: "run-1", goal: "Import the October files", status } }) as unknown as RunGetResponse;

const DECISION = {
  memory_key: "decision/retry",
  namespace: "team",
  scenario: "Which retry policy should the importer use?",
  outcome: "Five tries",
  reasoning: "The replica is slow on Mondays.",
  decision_maker: "human:maya@example.com",
  made_at: "2026-09-20T01:00:00",
  record_id: "r-1",
};

/** The question answered with "Five tries", whose decision is DECISION. */
const answered = (outcome: Record<string, unknown> = {}) =>
  question({
    status: "done",
    outcome: {
      choice: "b",
      answered_via: "dashboard",
      decision_key: "decision/retry",
      decision_namespace: "team",
      decision_record_id: "r-1",
      ...outcome,
    },
  });

function mount(task: TaskRow, fleet: string[] = ["team", "factory"], writeReason: string | null = null) {
  const onChanged = vi.fn();
  const view = render(
    <QuestionPanel
      identity={identity}
      task={task}
      subject="maya@example.com"
      fleet={fleet}
      writeReason={writeReason}
      onChanged={onChanged}
    />,
  );
  return { onChanged, ...view };
}

describe("QuestionPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRun).mockResolvedValue(run("active"));
    vi.mocked(listPrecedents).mockResolvedValue({ precedents: [], ignoredArgs: [] });
    vi.mocked(readDecision).mockResolvedValue(null);
  });
  afterEach(cleanup);

  it("shows the question, whom it is for, the options, the links, the precedents and the asking run", async () => {
    const { container } = mount(question());
    expect(screen.getByText("Which retry policy should the importer use?")).toBeInTheDocument();
    expect(screen.getByText("The importer times out on large files.")).toBeInTheDocument();
    expect(screen.getByText("For anyone")).toBeInTheDocument();
    const options = sectionOf("Options");
    expect(within(options).getByText("Three tries")).toBeInTheDocument();
    expect(within(options).getByText("Recommended")).toBeInTheDocument();
    expect(within(options).getByText("Rides out a slow replica")).toBeInTheDocument();
    expect(within(options).getByText("Recommended because: The replica recovers within a minute.")).toBeInTheDocument();
    expect(screen.getByText("importer/retry.py")).toHaveClass("font-mono");
    expect(screen.getByRole("link", { name: "https://example.com/runbook (opens in a new tab)" })).toBeInTheDocument();
    expect(await screen.findByText("No precedent")).toBeInTheDocument();
    expect(await screen.findByText("Import the October files")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open run" })).toBeInTheDocument();
    // A running run: nothing to dismiss.
    expect(screen.queryByText("Asking run ended")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // The PR is the asking run's repository's: the run read names it, and without the run the
  // number names no repository.
  it("opens the linked PR's review brief in the asking run's repository", async () => {
    const user = userEvent.setup();
    const withPr = brief({ links: { files: [], pr_number: 830, urls: [] } });
    vi.mocked(getRun).mockResolvedValue({ ...run("active"), state: { repo: "acme/importer" } } as RunGetResponse);
    mount(question({ brief: withPr }));
    await user.click(await screen.findByRole("button", { name: "PR #830" }));
    expect(await screen.findByText("Brief of PR #830 in acme/importer")).toBeInTheDocument();
    cleanup();
    mount(question({ brief: withPr }), ["team"]);
    expect(screen.getByText("PR #830")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "PR #830" })).toBeNull();
  });

  it("reads the precedents and the run only in namespaces the viewer reads", async () => {
    mount(question());
    await screen.findByText("No precedent");
    expect(vi.mocked(listPrecedents).mock.calls[0]).toEqual([
      identity,
      expect.objectContaining({
        query: "Which retry policy should the importer use?",
        namespaces: ["team", "factory"],
        category: "question",
        topK: 3,
      }),
    ]);
    expect(getRun).toHaveBeenCalledWith({ org: "dev", namespace: "factory" }, "run-1");
    cleanup();
    vi.clearAllMocks();
    mount(question(), ["team"]);
    await screen.findByText("No precedent");
    expect(vi.mocked(listPrecedents).mock.calls[0][1].namespaces).toEqual(["team"]);
    expect(getRun).not.toHaveBeenCalled();
    // The run's id stays in view, with no read.
    expect(screen.getByText("run-1")).toBeInTheDocument();
  });

  it("a question for the viewer says so, and one for a teammate names her", async () => {
    mount(question({ brief: brief({ addressed_to: "human:maya@example.com" }) }));
    expect(screen.getByText("For you")).toBeInTheDocument();
    cleanup();
    mount(question({ brief: brief({ addressed_to: "human:sam@example.com" }) }));
    expect(screen.getByText("For sam@example.com")).toBeInTheDocument();
  });

  it("a run that ended offers Dismiss, which cancels the question in one click", async () => {
    vi.mocked(getRun).mockResolvedValue(run("completed"));
    const closed = question({ status: "cancelled", reason: "asking run ended" });
    vi.mocked(cancelTask).mockResolvedValue({ task: closed, seq: 2 });
    const { onChanged } = mount(question());
    expect(await screen.findByText("Asking run ended")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(cancelTask).toHaveBeenCalledWith(identity, "q-1", "asking run ended"));
    expect(answerQuestion).not.toHaveBeenCalled();
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(closed));
  });

  it("a double click on Dismiss sends task.cancel once; a refused one lets it be pressed again", async () => {
    vi.mocked(getRun).mockResolvedValue(run("completed"));
    let answer!: () => void;
    vi.mocked(cancelTask).mockImplementationOnce(
      () =>
        new Promise((r) => {
          answer = () => r({ task: question({ status: "cancelled" }), seq: 2 });
        }),
    );
    const { onChanged } = mount(question());
    await screen.findByText("Asking run ended");
    const user = userEvent.setup();
    await user.dblClick(screen.getByRole("button", { name: "Dismiss" }));
    expect(cancelTask).toHaveBeenCalledTimes(1);
    answer();
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    // Until the panel reads the closed task, the button stays waiting.
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(cancelTask).toHaveBeenCalledTimes(1);
    cleanup();
    vi.mocked(cancelTask)
      .mockRejectedValueOnce(new Error("down"))
      .mockResolvedValueOnce({
        task: question({ status: "cancelled" }),
        seq: 2,
      });
    mount(question());
    await screen.findByText("Asking run ended");
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Dismiss" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(cancelTask).toHaveBeenCalledTimes(3);
  });

  it("an answered question shows the option's label, then the decision's words, reason and person", async () => {
    vi.mocked(readDecision).mockResolvedValue(DECISION);
    // The search finds the question's own decision beside an earlier one.
    vi.mocked(listPrecedents).mockResolvedValue({
      precedents: [
        { ...DECISION, similarity: 1 },
        { ...DECISION, memory_key: "decision/older", outcome: "Seven tries", similarity: 0.8 },
      ],
      ignoredArgs: [],
    });
    mount(answered());
    const answer = sectionOf("Answer");
    expect(within(answer).getByText("Five tries")).toBeInTheDocument();
    expect(await within(answer).findByText("The replica is slow on Mondays.")).toBeInTheDocument();
    expect(within(answer).getByText(/answered in the dashboard · by maya@example.com/)).toBeInTheDocument();
    expect(within(answer).getByRole("button", { name: "Open decision" })).toBeInTheDocument();
    expect(readDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "decision/retry");
    // Its own decision is its answer, never one of its precedents.
    const precedents = sectionOf("Precedents");
    expect(await within(precedents).findByText("Seven tries")).toBeInTheDocument();
    expect(within(precedents).queryByText("Five tries")).toBeNull();
  });

  it("an answered question asks for one more precedent, so its own decision leaves three", async () => {
    const earlier = (n: number) => ({
      ...DECISION,
      memory_key: `decision/older-${n}`,
      outcome: `${n} tries`,
      similarity: 0.8,
    });
    vi.mocked(listPrecedents).mockResolvedValue({
      precedents: [{ ...DECISION, similarity: 1 }, earlier(6), earlier(7), earlier(8)],
      ignoredArgs: [],
    });
    mount(answered());
    const precedents = sectionOf("Precedents");
    expect(await within(precedents).findByText("8 tries")).toBeInTheDocument();
    expect(within(precedents).getAllByRole("listitem")).toHaveLength(3);
    expect(vi.mocked(listPrecedents).mock.calls[0][1].topK).toBe(4);
  });

  it("dates a meeting precedent by when it was said and a recorded one by when it was decided", async () => {
    vi.mocked(listPrecedents).mockResolvedValue({
      precedents: [
        {
          ...DECISION,
          memory_key: "decision/meeting",
          outcome: "Ship the export on Friday",
          origin: "meeting",
          made_at: "2026-11-03T14:12:34Z",
          similarity: 0.9,
        },
        { ...DECISION, memory_key: "decision/recorded", origin: "recorded", similarity: 0.8 },
      ],
      ignoredArgs: [],
    });
    mount(question());
    const precedents = sectionOf("Precedents");
    expect(await within(precedents).findByText("Said Nov 3, 2026")).toBeInTheDocument();
    expect(within(precedents).getByText("Decided Sep 20, 2026")).toBeInTheDocument();
  });

  it("an agent's answer names its maker once, and none when the decision can't be read", async () => {
    vi.mocked(readDecision).mockResolvedValue({ ...DECISION, decision_maker: "process:sa:factory-a1b2c3" });
    mount(answered({ answered_via: "mcp" }));
    const answer = sectionOf("Answer");
    expect(await within(answer).findByText(/^answered by an agent \(Factory bot\)$/)).toBeInTheDocument();
    cleanup();
    vi.mocked(readDecision).mockResolvedValue(null);
    mount(answered({ answered_via: "mcp" }));
    await waitFor(() => expect(readDecision).toHaveBeenCalledTimes(2));
    expect(within(sectionOf("Answer")).getByText(/^answered by an agent$/)).toBeInTheDocument();
  });

  it("a decision a later answer revised leaves the label alone", async () => {
    vi.mocked(readDecision).mockResolvedValue({ ...DECISION, record_id: "r-2" });
    mount(answered());
    await waitFor(() => expect(readDecision).toHaveBeenCalled());
    const answer = sectionOf("Answer");
    expect(within(answer).getByText("Five tries")).toBeInTheDocument();
    expect(within(answer).queryByText("The replica is slow on Mondays.")).toBeNull();
    expect(within(answer).queryByText(/by maya@example.com/)).toBeNull();
  });

  it("a decision in a namespace the viewer doesn't read is neither read nor linked", async () => {
    mount(answered({ decision_namespace: "elsewhere" }));
    await screen.findByText("No precedent");
    const answer = sectionOf("Answer");
    expect(within(answer).getByText("Five tries")).toBeInTheDocument();
    expect(within(answer).queryByRole("button", { name: "Open decision" })).toBeNull();
    expect(readDecision).not.toHaveBeenCalled();
  });

  it("a decision that is gone leaves the label alone, with no error", async () => {
    mount(
      question({
        status: "done",
        outcome: { choice: "a", decision_key: "decision/retry", decision_namespace: "team" },
      }),
    );
    await waitFor(() => expect(readDecision).toHaveBeenCalled());
    const answer = sectionOf("Answer");
    expect(within(answer).getByText("Three tries")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a brief it cannot read says so and offers no actions", () => {
    mount(question({ brief: { v: 2 } }));
    expect(screen.getByText("This question's details can't be read.")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
