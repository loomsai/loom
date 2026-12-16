import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TaskRow } from "../api/tasks";
import { ApiError } from "../lib/errors";
import { questionBrief, type QuestionBrief } from "../lib/questions";
import { axeViolations } from "../test/axe";
import { must } from "../test/must";
import { QuestionAnswerDialog } from "./QuestionAnswerDialog";

// The answer dialog: the question in full, the choice starting on the recommendation, one
// submit button that says what it sends, the line on whether the answer is reused, and a
// sentence for each refusal.

vi.mock("../api/tasks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/tasks")>();
  return { ...actual, answerQuestion: vi.fn() };
});
vi.mock("../components/Toast", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../components/Toast")>();
  return { ...actual, toast: vi.fn() };
});
import { answerQuestion } from "../api/tasks";
import { toast } from "../components/Toast";

const identity = { org: "dev", namespace: "team" };
const LONG = `Should the importer retry ${"a slow replica ".repeat(26)}before it gives up?`;

const brief = (extra: Record<string, unknown> = {}): QuestionBrief =>
  must(
    questionBrief({
      v: 1,
      question: LONG,
      context: "The importer times out on large files.",
      options: [
        { id: "a", label: "Three tries", why: "Fails fast" },
        { id: "b", label: "Five tries", why: "Rides out a slow replica" },
      ],
      recommended: "a",
      recommended_reason: "The replica recovers within a minute.",
      addressed_to: "",
      ...extra,
    }),
    "brief",
  );

const task = { task_id: "q-1", title: "Retry policy", inbox: "questions-team" } as TaskRow;

const answered = (choice: string, label: string) => ({
  question_id: "q-1",
  status: "answered" as const,
  answer: {
    choice,
    label,
    text: "",
    note: "",
    answered_by: "human:maya@example.com",
    answered_via: "dashboard",
    answered_at: null,
    decision_key: "decision/retry",
    decision_namespace: "team",
    decision_record_id: "r-1",
  },
  next: "",
});

function mount(b: QuestionBrief = brief(), reason: string | null = null, subject = "maya@example.com") {
  const onAnswered = vi.fn();
  const onStale = vi.fn();
  const onOpenChange = vi.fn();
  render(
    <QuestionAnswerDialog
      open
      onOpenChange={onOpenChange}
      identity={identity}
      task={task}
      brief={b}
      subject={subject}
      reason={reason}
      onAnswered={onAnswered}
      onStale={onStale}
    />,
  );
  return { onAnswered, onStale, onOpenChange, dialog: screen.getByRole("dialog", { name: "Answer a question" }) };
}

describe("QuestionAnswerDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });
  afterEach(cleanup);

  it("shows the whole question, its context and the recommendation, and starts on the recommended option", async () => {
    const { dialog } = mount();
    expect(LONG.length).toBeGreaterThan(400);
    expect(within(dialog).getByText(LONG)).toBeInTheDocument();
    expect(within(dialog).getByText("The importer times out on large files.")).toBeInTheDocument();
    expect(
      within(dialog).getByText("Recommended: Three tries. The replica recovers within a minute."),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole("radio", { name: "Three tries (recommended)" })).toBeChecked();
    expect(within(dialog).getByRole("button", { name: "Accept recommendation" })).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Answer" })).toBeNull();
    // The group and the Other field are told apart.
    expect(within(dialog).getByRole("radiogroup", { name: "Your choice" })).toBeInTheDocument();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("accepting the recommendation sends `recommended` with the note", async () => {
    vi.mocked(answerQuestion).mockResolvedValue(answered("a", "Three tries"));
    const { dialog, onAnswered, onOpenChange } = mount();
    const user = userEvent.setup();
    await user.type(within(dialog).getByLabelText("Note (optional)"), "Fine for now");
    await user.click(within(dialog).getByRole("button", { name: "Accept recommendation" }));
    await waitFor(() =>
      expect(answerQuestion).toHaveBeenCalledWith(identity, {
        question_id: "q-1",
        choice: "recommended",
        note: "Fine for now",
      }),
    );
    expect(toast).toHaveBeenCalledWith("Answered: Three tries", "ok");
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onAnswered).toHaveBeenCalledTimes(1);
  });

  it("another option turns the button into Answer and sends that option's id; back to the recommendation sends `recommended`", async () => {
    vi.mocked(answerQuestion).mockResolvedValue(answered("b", "Five tries"));
    const { dialog } = mount();
    const user = userEvent.setup();
    await user.click(within(dialog).getByRole("radio", { name: "Five tries" }));
    const answer = within(dialog).getByRole("button", { name: "Answer" });
    await user.click(answer);
    await waitFor(() => expect(answerQuestion).toHaveBeenCalledWith(identity, { question_id: "q-1", choice: "b" }));
    cleanup();
    vi.clearAllMocks();
    vi.mocked(answerQuestion).mockResolvedValue(answered("a", "Three tries"));
    const again = mount().dialog;
    await user.click(within(again).getByRole("radio", { name: "Five tries" }));
    await user.click(within(again).getByRole("radio", { name: "Three tries (recommended)" }));
    await user.click(within(again).getByRole("button", { name: "Accept recommendation" }));
    await waitFor(() =>
      expect(answerQuestion).toHaveBeenCalledWith(identity, { question_id: "q-1", choice: "recommended" }),
    );
  });

  it("Other with no words sends nothing, says what to do and focuses the field; with words it sends them", async () => {
    vi.mocked(answerQuestion).mockResolvedValue(answered("other", "Other"));
    const { dialog } = mount();
    const user = userEvent.setup();
    await user.click(within(dialog).getByRole("radio", { name: "Other" }));
    await user.click(within(dialog).getByRole("button", { name: "Answer" }));
    expect(answerQuestion).not.toHaveBeenCalled();
    const field = within(dialog).getByLabelText("Your own answer");
    expect(within(dialog).getByText("Write your answer, or pick one of the options.")).toBeInTheDocument();
    expect(field).toHaveFocus();
    expect(field).toHaveAttribute("aria-invalid", "true");
    await user.type(field, "Retry until the replica answers");
    await user.click(within(dialog).getByRole("button", { name: "Answer" }));
    await waitFor(() =>
      expect(answerQuestion).toHaveBeenCalledWith(identity, {
        question_id: "q-1",
        choice: "other",
        text: "Retry until the replica answers",
      }),
    );
  });

  it("says whether the answer is reused: for anyone, for the viewer, never for a teammate's", () => {
    const reused = "Later questions like this one will be answered with your choice, without asking anyone.";
    const mine = "Later questions to you like this one will be answered with your choice, without asking you.";
    const notReused = /It is not reused for later questions/;
    mount();
    expect(screen.getByText(new RegExp(reused))).toBeInTheDocument();
    expect(screen.queryByText(notReused)).toBeNull();
    cleanup();
    mount(brief({ addressed_to: "human:maya@example.com" }));
    expect(screen.getByText(new RegExp(mine))).toBeInTheDocument();
    expect(screen.queryByText(notReused)).toBeNull();
    cleanup();
    mount(brief({ addressed_to: "human:sam@example.com" }));
    expect(screen.getByText(notReused)).toBeInTheDocument();
    expect(screen.queryByText(new RegExp(mine))).toBeNull();
  });

  it.each([
    ["QUESTION_ANSWERED", 409, "Someone answered this question already.", true],
    ["QUESTION_DISMISSED", 409, "This question was dismissed.", true],
    ["RESOURCE_NOT_FOUND", 404, "No question you can read has this id.", false],
    ["", 404, "Answering needs a newer server. Try again after the upgrade.", false],
  ])("a refusal says why (%s %s)", async (code, status, words, stale) => {
    const err = new ApiError({ status, code });
    vi.mocked(answerQuestion).mockRejectedValue(err);
    const { dialog, onAnswered, onStale } = mount();
    await userEvent.setup().click(within(dialog).getByRole("button", { name: "Accept recommendation" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(words);
    expect(onAnswered).not.toHaveBeenCalled();
    expect(onStale).toHaveBeenCalledTimes(stale ? 1 : 0);
  });

  it("a viewer sees the submit button unavailable with the role it needs, and a press sends nothing", async () => {
    const { dialog } = mount(brief(), "Needs the writer role in team.");
    const submit = within(dialog).getByRole("button", { name: "Accept recommendation" });
    expect(submit).toHaveAttribute("aria-disabled", "true");
    expect(submit).toHaveAccessibleDescription("Needs the writer role in team.");
    await userEvent.setup().click(submit);
    expect(answerQuestion).not.toHaveBeenCalled();
  });
});
