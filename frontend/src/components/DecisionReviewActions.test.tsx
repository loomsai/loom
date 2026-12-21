import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DecisionCheckFlag, DecisionConfirmation, DecisionOrigin } from "../api";
import type { ReviewResult } from "../api/decisionReview";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import {
  CHANGED_LINE,
  COPY_LINK,
  DecisionReviewActions,
  MARKED_WRONG,
  REOPENED,
  REOPENED_AS_ADMIN,
  WITHDRAW_EDIT_STAYS,
  changedFields,
  confirmFlagsLine,
  decisionLink,
  type ReviewFields,
} from "./DecisionReviewActions";
import { ACTIONS_UNREAD_LINE, REVIEWS_OVER_CAP_LINE, REVIEWS_UNREAD_LINE } from "./DecisionTrust";

// A decision's review actions come from the read: Confirm, Edit and confirm…, Mark as
// wrong… and Withdraw my confirmation (Reopen on a decision marked wrong) when offered, and
// a refused action shown closed with the server's own sentence.

vi.mock("./Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));
vi.mock("../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/decisionReview")>()),
  reviewDecision: vi.fn(),
}));
vi.mock("../api/decisions", () => ({ readDecision: vi.fn() }));
import { readDecision } from "../api/decisions";
import { reviewDecision } from "../api/decisionReview";
import { toast } from "./Toast";

const SHA = "c".repeat(64);
const NOT_ON_LIST =
  "You aren't on this meeting's attendee list as ana@acme.com. Ask someone with write access to this namespace to confirm it.";
const WRITER = "Confirming needs write access to this namespace.";
const UNCONFIRMED: DecisionConfirmation = {
  state: "unconfirmed",
  by: [],
  process_checked: false,
  stale_review: false,
  needs_evidence: false,
  marked_wrong: null,
};

const result = (participant: boolean, actor = "human:ana@acme.com"): ReviewResult => ({
  changed: true,
  memory_id: "m1",
  namespace: "team",
  version: 4,
  content_sha256: SHA,
  status: "active",
  confirmation: {
    state: "confirmed",
    by: [{ actor, at: "2026-11-03T14:12:00Z", participant }],
    process_checked: false,
    stale_review: false,
    needs_evidence: false,
    marked_wrong: null,
  },
  review_id: "r1",
  actor,
  check_flags_reviewed: 0,
  sha256_before: SHA,
  participant,
});

function show(fields: ReviewFields, origin: DecisionOrigin = "meeting", onReviewed = () => {}, status = "active") {
  return render(
    <DecisionReviewActions
      org="dev"
      namespace="team"
      memoryId="m1"
      memoryKey="decision:redis"
      origin={origin}
      status={status}
      contentSha256={SHA}
      fields={fields}
      onReviewed={onReviewed}
    />,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("DecisionReviewActions", () => {
  it("offers a writer or a participant Confirm, and Withdraw my confirmation once confirmed", async () => {
    show({ review_actions: ["confirm"], review_refusals: {}, review_refusal_text: {} });
    const confirm = screen.getByRole("button", { name: "Confirm" });
    expect(confirm).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByRole("button", { name: "Withdraw my confirmation" })).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
    cleanup();
    show({ review_actions: ["withdraw"], review_refusals: {}, review_refusal_text: {} });
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(screen.getByRole("button", { name: "Withdraw my confirmation" })).not.toHaveAttribute("aria-disabled");
  });

  it.each([
    ["a reader who took no part", "meeting", NOT_ON_LIST],
    ["a reader of a recorded decision", "recorded", WRITER],
  ] as const)("shows %s Confirm closed, with exactly the server's sentence", async (_who, origin, text) => {
    show(
      {
        review_actions: [],
        review_refusals: { confirm: "x" },
        review_refusal_text: { confirm: text },
      },
      origin,
    );
    const confirm = screen.getByRole("button", { name: "Confirm" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(confirm).toHaveAccessibleDescription(text);
    expect(text.includes("service account")).toBe(false);
    await userEvent.hover(confirm);
    expect((await screen.findByRole("tooltip")).textContent).toBe(text);
  });

  it("shows no action whose refusal has no sentence, and nothing for a server a release behind", () => {
    const { container } = show({
      review_actions: [],
      review_refusals: { withdraw: "person_required" },
    });
    expect(container).toBeEmptyDOMElement();
    cleanup();
    expect(show({}).container).toBeEmptyDOMElement();
  });

  it.each([
    ["meeting", "Confirm the meeting decided this, as written. It doesn't mean you agree."],
    ["chat", "Confirm the Slack conversation decided this, as written. It doesn't mean you agree."],
    ["document", "Confirm this decision is right, as written."],
    ["recorded", "Confirm this decision is right, as written."],
  ] as const)("says what a confirm of a %s decision means", async (origin, tip) => {
    show({ review_actions: ["confirm"] }, origin);
    await userEvent.hover(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(tip);
  });

  it("confirms the text it shows and undoes it with a withdraw", async () => {
    const reviewed = vi.fn();
    vi.mocked(reviewDecision).mockResolvedValue(result(true));
    show({ review_actions: ["confirm"] }, "meeting", reviewed);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "confirm", {
        ifMatch: SHA,
      }),
    );
    expect(toast).toHaveBeenCalledWith("Confirmed. Shown as confirmed by you (participant).", "ok", {
      action: expect.objectContaining({ label: "Undo" }),
    });
    expect(reviewed).toHaveBeenCalled();
    const undo = vi.mocked(toast).mock.calls[0]?.[2]?.action;
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    undo?.run();
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenLastCalledWith({ org: "dev", namespace: "team" }, "m1", "withdraw", {
        ifMatch: undefined,
      }),
    );
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith("Confirmation withdrawn.", "ok"));
  });

  // The caller's own record decides "(participant)": the newest confirmation may be another
  // person's, as after a repeat confirm by Ana once Ben, who attended, confirmed.
  it("names no participation the caller's own record lacks", async () => {
    const ben = { actor: "human:ben@acme.com", at: "2026-11-03T15:00:00Z", participant: true };
    const mine = result(false);
    vi.mocked(reviewDecision).mockResolvedValue({
      ...mine,
      changed: false,
      confirmation: { ...mine.confirmation, by: [ben, ...mine.confirmation.by] },
    });
    show({ review_actions: ["confirm"] }, "document");
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Confirmed. Shown as confirmed by you.", "ok", expect.anything()),
    );
  });

  it("says the decision changed when the confirm is refused for another text", async () => {
    const reviewed = vi.fn();
    vi.mocked(reviewDecision).mockRejectedValue(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "changed" }),
    );
    show({ review_actions: ["confirm"] }, "meeting", reviewed);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(CHANGED_LINE, "info"));
    expect(reviewed).toHaveBeenCalled();
  });

  // Confirm marks every open check flag as checked, so it names them first; with none open
  // it sends at once.
  it("asks before a confirm marks open check flags as checked", async () => {
    const flag = (category: DecisionCheckFlag["category"], text: string, more: Partial<DecisionCheckFlag> = {}) => ({
      category,
      text,
      field: "outcome" as const,
      quote_index: null,
      char_start: 0,
      char_end: text.length,
      offset_ms: null,
      said_at: null,
      suggestion: "",
      reviewed: false,
      ...more,
    });
    const flags = [flag("number", "18"), flag("name", "Russia"), flag("term_near", "Russia", { suggestion: "Rusk" })];
    const line =
      "Confirming marks 2 check flags as checked: 18 · number, Russia · name · may be 'Rusk'. Check them against the quote and the recording first.";
    expect(confirmFlagsLine(flags)).toBe(line);
    expect(confirmFlagsLine(flags.map((f) => ({ ...f, reviewed: true })))).toBe("");
    expect(confirmFlagsLine(undefined)).toBe("");
    const reviewed = vi.fn();
    vi.mocked(reviewDecision).mockResolvedValue(result(true));
    show({ review_actions: ["confirm"], check_flags: flags }, "meeting", reviewed);
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(line);
    expect(reviewDecision).not.toHaveBeenCalled();
    expect(await axeViolations(document.body)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(reviewDecision).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    const again = await screen.findByRole("dialog");
    await userEvent.click(within(again).getByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "confirm", {
        ifMatch: SHA,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(reviewed).toHaveBeenCalled();
    cleanup();
    vi.mocked(reviewDecision).mockClear();
    show({ review_actions: ["confirm"], check_flags: flags.map((f) => ({ ...f, reviewed: true })) });
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(reviewDecision).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("offers Edit and confirm… on meeting and chat decisions only", () => {
    for (const origin of ["meeting", "chat"] as const) {
      show({ review_actions: ["confirm", "correct", "reject"] }, origin);
      expect(screen.getByRole("button", { name: "Edit and confirm…" })).toBeInTheDocument();
      cleanup();
    }
    for (const origin of ["document", "recorded"] as const) {
      show({ review_actions: ["confirm", "correct", "reject"] }, origin);
      expect(screen.queryByRole("button", { name: "Edit and confirm…" })).toBeNull();
      expect(screen.getByRole("button", { name: "Mark as wrong…" })).toBeInTheDocument();
      cleanup();
    }
  });

  it("sends only the fields the editor changed, at the text it shows", async () => {
    vi.mocked(readDecision).mockResolvedValue({
      memory_key: "decision:redis",
      scenario: "Session cache",
      outcome: "Drop the Redis session cache",
      reasoning: "One cache is enough",
      alternatives: ["Keep both"],
      decision_maker: "",
      made_at: "2026-11-03T14:12:00Z",
    });
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["confirm", "correct", "reject"] });
    await userEvent.click(screen.getByRole("button", { name: "Edit and confirm…" }));
    const outcome = await screen.findByLabelText("Outcome");
    expect(screen.getByRole("button", { name: "Save and confirm" })).toBeDisabled();
    await userEvent.clear(outcome);
    await userEvent.type(outcome, "Keep the in-process cache at 80 MB");
    await userEvent.click(screen.getByRole("button", { name: "Save and confirm" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "correct", {
        ifMatch: SHA,
        fields: { outcome: "Keep the in-process cache at 80 MB" },
      }),
    );
    // No Undo: a withdraw would take back the confirmation and leave the edit.
    expect(toast).toHaveBeenCalledWith("Edited and confirmed. Shown as confirmed by you.", "ok");
  });

  it("counts a blank, an unchanged or a reordered-whitespace field as no change", () => {
    const was = { outcome: "A", reasoning: "B", alternatives: "x\ny" };
    expect(changedFields(was, { outcome: " A ", reasoning: "", alternatives: "x\n\n y " })).toEqual({});
    expect(changedFields(was, { ...was, alternatives: "x" })).toEqual({ alternatives: ["x"] });
  });

  it.each([
    ["meeting", "in this transcript"],
    ["chat", "in this Slack conversation"],
    ["document", "in this document"],
    ["recorded", null],
  ] as const)("asks before marking a %s decision wrong, and undoes the mark", async (origin, place) => {
    vi.mocked(reviewDecision).mockResolvedValue({ ...result(false), status: "rejected" });
    show({ review_actions: ["confirm", "reject"] }, origin);
    await userEvent.click(screen.getByRole("button", { name: "Mark as wrong…" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Mark this decision as wrong? It leaves search");
    expect(dialog).not.toHaveTextContent("Undo is on the notice");
    if (place) expect(dialog).toHaveTextContent(`will not mine it again from this quote ${place}`);
    else expect(dialog).not.toHaveTextContent("mine");
    await userEvent.type(screen.getByLabelText(/Reason/), "Not decided here");
    await userEvent.click(screen.getByRole("button", { name: "Mark as wrong" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "reject", {
        ifMatch: SHA,
        reason: "Not decided here",
      }),
    );
    expect(toast).toHaveBeenCalledWith(MARKED_WRONG, "ok", {
      action: expect.objectContaining({ label: "Undo" }),
    });
    const undo = vi.mocked(toast).mock.calls[0]?.[2]?.action;
    vi.mocked(reviewDecision).mockResolvedValue({ ...result(false), reopened: true });
    undo?.run();
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenLastCalledWith({ org: "dev", namespace: "team" }, "m1", "withdraw", {
        ifMatch: undefined,
      }),
    );
  });

  it("offers Reopen on a decision marked wrong, which sends a withdraw", async () => {
    vi.mocked(reviewDecision).mockResolvedValue({ ...result(false), reopened: true });
    show({ review_actions: ["withdraw"] }, "meeting", () => {}, "rejected");
    expect(screen.queryByRole("button", { name: "Withdraw my confirmation" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Reopen" }));
    await waitFor(() =>
      expect(reviewDecision).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "m1", "withdraw", {
        ifMatch: undefined,
      }),
    );
    expect(toast).toHaveBeenCalledWith(REOPENED, "ok");
    cleanup();
    vi.mocked(reviewDecision).mockResolvedValue({
      ...result(false),
      reopened: true,
      as_admin: true,
    });
    show({ review_actions: ["withdraw"] }, "chat", () => {}, "rejected");
    await userEvent.click(screen.getByRole("button", { name: "Reopen" }));
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith(REOPENED_AS_ADMIN, "ok"));
  });

  it("gives a viewer who may not edit the served sentence and a link for someone who can", async () => {
    const participant =
      "You attended this meeting, but fixing this decision needs write access to this namespace. Send its link to someone who can edit there.";
    const fields = {
      review_actions: ["confirm"],
      review_refusals: { correct: "writer_required", reject: "writer_required" },
      review_refusal_text: { correct: participant, reject: participant },
    };
    show({ ...fields, confirmation: UNCONFIRMED }, "meeting");
    await userEvent.hover(screen.getByRole("button", { name: "Mark as wrong…" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(participant);
    // The decision waits: the Review queue pinned to it, where someone who can edit reviews it.
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: COPY_LINK }));
    const link = new URL(await navigator.clipboard.readText());
    expect(link.pathname).toBe("/admin/review_queue");
    expect(Object.fromEntries(link.searchParams)).toEqual({
      namespace: "team",
      tab: "meetings_chat",
      key: "decision:redis",
    });
    cleanup();
    show({ ...fields, review_refusal_text: { correct: WRITER, reject: WRITER } }, "recorded");
    expect(screen.queryByRole("button", { name: COPY_LINK })).toBeNull();
  });

  // The queue lists only a decision that waits: a confirmed one, or one whose meeting is gone,
  // would open an empty list there.
  it.each([
    ["a confirmed", { confirmation: { ...UNCONFIRMED, state: "confirmed" } }],
    ["a source-gone", { confirmation: UNCONFIRMED, source_gone: true }],
  ] as const)("links %s decision to the Memories page with it open", async (_which, facts) => {
    show({
      review_actions: [],
      review_refusals: { correct: "writer_required", reject: "writer_required" },
      review_refusal_text: { correct: WRITER, reject: WRITER },
      ...facts,
    });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: COPY_LINK }));
    const link = new URL(await navigator.clipboard.readText());
    expect(link.pathname).toBe("/memories");
    expect(Object.fromEntries(link.searchParams)).toEqual({ namespace: "team", memory: "decision:redis" });
    expect(decisionLink("team", "decision:redis", false)).toBe(link.toString());
  });

  it.each([
    ["meeting", "Confirmation withdrawn. Your edit stays; use Edit and confirm… to change it."],
    ["chat", "Confirmation withdrawn. Your edit stays; use Edit and confirm… to change it."],
    ["document", "Confirmation withdrawn. Your edit stays; use Edit to change it."],
    ["recorded", "Confirmation withdrawn. Your edit stays; use Edit to change it."],
  ] as const)("says a %s decision's edit stays when its editor withdraws their confirmation", async (origin, said) => {
    vi.mocked(reviewDecision).mockResolvedValue(result(false));
    show({ review_actions: ["withdraw"], caller_review: "correct" }, origin);
    await userEvent.click(screen.getByRole("button", { name: WITHDRAW_EDIT_STAYS }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "ok"));
  });

  it.each([
    ["decision_trust: review_records_unread (TimeoutError)", REVIEWS_UNREAD_LINE],
    ["decision_trust: review_records_over_cap", REVIEWS_OVER_CAP_LINE],
    ["decision_trust: item_facts_unread (TimeoutError)", ACTIONS_UNREAD_LINE],
    ["decision_trust: roles_unread", ACTIONS_UNREAD_LINE],
  ])("says a read that could not decide them (%s) instead of offering none", (note, line) => {
    show({ review_actions: [], review_refusals: {}, review_refusal_text: {}, degraded: [note] });
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
