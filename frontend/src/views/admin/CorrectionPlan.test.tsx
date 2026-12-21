import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  CorrectionDetail as Correction,
  CorrectionOutcome,
  CorrectionPlanCitation,
  CorrectionPlanItem,
} from "../../api/corrections";
import { FOUND_NOTE } from "../../lib/citationReasons";
import { confirmAction } from "../../components/ConfirmDialog";
import { axeViolations } from "../../test/axe";
import { CorrectionDetail } from "./CorrectionDetail";
import { PLAN_CHANGED, PLAN_STALE_WARNING } from "./CorrectionPlan";

// An accept asks first: the person answers Accept and publish unless a test says otherwise.
vi.mock("../../components/ConfirmDialog", async (original) => ({
  ...(await original<typeof import("../../components/ConfirmDialog")>()),
  confirmAction: vi.fn(async () => true),
}));

// The change plan of a correction, as the detail of the Review queue's Corrections tab
// mounts it: what an item shows, when Accept and Reject are offered, what each sends and
// what the page reads after. The client is the real one over a stubbed network.

const ID = "cor-0123456789abcdef0123-01";
const SHA = "0123456789abcdef".repeat(4);
const NEXT_SHA = "fedcba9876543210".repeat(4);
const PUBLISHED = "9f8e7d6c5b4a".padEnd(64, "0");
const NAME = "fix-refund-window";

const citation = (over: Partial<CorrectionPlanCitation> = {}): CorrectionPlanCitation => ({
  key: "kb://policies/refunds",
  version: 3,
  verdict: "found",
  reason: "",
  passage: "Refunds take 14 days from delivery.",
  quote_spans: [[13, 20]],
  ...over,
});

const item = (over: Partial<CorrectionPlanItem> = {}): CorrectionPlanItem => ({
  item: NAME,
  action: "revise",
  proposed: "Refunds take 14 days.",
  existing: { value: "Refunds take 30 days.", content_sha256: "c".repeat(64) },
  target_changed: false,
  citations: [],
  verdict_counts: { found: 0, not_in_cited_revision: 0, unchecked: 0 },
  reason_counts: {},
  supports: [],
  conflicting: [],
  resolves: [],
  readers: "namespace",
  affects: [{ kind: "memory", memory_key: "policy/refunds" }],
  ...over,
});

/** A closed correction whose plan awaits review, as an admin who may accept reads it. */
const planned = (over: Partial<Correction> = {}): Correction => ({
  correction_id: ID,
  state: "closed",
  result: "awaiting_review",
  plan_state: "awaiting_review",
  plan_items: 1,
  applied_items: 0,
  plan: [item()],
  plan_sha256: SHA,
  outcomes: [],
  reports: [],
  decided_by: "",
  opened_by: "ana",
  attempt: 1,
  cost_usd: 0,
  interrupted: false,
  opened_at: "2026-01-02 03:04:05",
  updated_at: "2026-01-02 04:04:05",
  limits: { max_stages: 20, max_refs: 50, max_usd: 0, max_idle_s: 3600 },
  inputs: [],
  stages: [],
  actions: ["cancel", "apply"],
  action_reasons: {},
  ...over,
});

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const read = (held: object) => json({ found: true, correction: held });
const refused = (status: number, detail: object) => json({ detail }, status);

/** The detail of `held`, once its read has answered; `then` answers the calls after it,
 *  in turn. A call past the last finds no correction. */
async function open(held: object, ...then: (Response | Promise<Response>)[]) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => json({ found: false }));
  for (const response of [read(held), ...then]) fetchMock.mockImplementationOnce(async () => response);
  vi.stubGlobal("fetch", fetchMock);
  const view = render(
    <CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />,
  );
  await screen.findByRole("heading", { name: "Plan" });
  const ops = () => fetchMock.mock.calls.map(([url]) => String(url).split("/v1/knowledge.corrections.")[1]);
  const sent = (call: number) => JSON.parse(String(fetchMock.mock.calls[call][1]?.body));
  return { ops, sent, ...view };
}

const planItem = (name = NAME) => screen.getByText(name).closest("li") as HTMLElement;
/** The cell under the head's "Rejection reason", or null when the head has no such row. */
const rejectionReason = () => screen.queryByText("Rejection reason", { selector: "dt" })?.nextElementSibling ?? null;
/** The accept's button: "Accept" where the accept would publish nothing new. */
const accept = () => screen.getByRole("button", { name: /^Accept( and publish)?$/ });
/** The lines of what the accept did, as each reads. */
const acceptLines = () =>
  [...(screen.getByText("What the accept did").nextElementSibling?.querySelectorAll("li") ?? [])].map(
    (line) => line.textContent,
  );
/** Each link under `scope`: its text, its path and its query. */
const linksIn = (scope: HTMLElement) =>
  within(scope)
    .getAllByRole("link")
    .map((link) => {
      const to = new URL(link.getAttribute("href") ?? "", window.location.origin);
      return [link.textContent, to.pathname, Object.fromEntries(to.searchParams)];
    });
/** The Reports tab's address of one report. */
const reportPage = (id: string) => ["/admin/review_queue", { tab: "reports", report: id, namespace: "team" }];

describe("A correction's plan", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  // Fails if an item draws only its proposed text, the two sides are swapped, or the head
  // drops the plan's state, its published count or the hash an accept approves.
  it("shows existing and proposed content as text with the difference", async () => {
    const { container } = await open(planned());
    const row = planItem();
    expect(within(row).getByText("Revise")).toBeInTheDocument();
    expect(within(row).getByText("Everyone who reads this namespace")).toBeInTheDocument();
    expect(within(row).getByText("− Current")).toBeInTheDocument();
    expect(within(row).getByText("+ Proposed")).toBeInTheDocument();
    expect(within(row).getByText("Refunds take 30 days.")).toHaveClass("text-danger");
    expect(within(row).getByText("Refunds take 14 days.")).toHaveClass("text-success");
    expect(within(row).getByText("policy/refunds")).toBeInTheDocument();
    expect(screen.getByText("Awaiting review, 0 of 1 published")).toBeInTheDocument();
    expect(screen.getByText(SHA.slice(0, 12))).toBeInTheDocument();
    expect(screen.queryByText(SHA)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    // An add has no existing side; a row the reader cannot read says so above the proposal.
    cleanup();
    await open(
      planned({
        plan: [
          item({ item: "new-fact", action: "add", existing: null, readers: "user" }),
          item({ item: "hidden-row", existing: null }),
        ],
      }),
    );
    const added = planItem("new-fact");
    expect(within(added).getByText("Add")).toBeInTheDocument();
    expect(within(added).getByText("One user")).toBeInTheDocument();
    expect(within(added).getByText("New")).toBeInTheDocument();
    expect(within(added).queryByText(/Current|cannot read/)).toBeNull();
    const hidden = planItem("hidden-row");
    expect(within(hidden).getByText("You cannot read the current content.")).toBeInTheDocument();
    expect(within(hidden).getByText("Refunds take 14 days.")).toBeInTheDocument();
  });

  // Fails if an object value is drawn as "[object Object]", on one line, or indented on
  // one side only, so that every line of the two sides differs.
  it("prints an object value as indented JSON on both sides", async () => {
    await open(
      planned({
        plan: [
          item({
            proposed: { days: 14, unit: "day" },
            existing: { value: { days: 30, unit: "day" }, content_sha256: "c".repeat(64) },
          }),
        ],
      }),
    );
    const lines = Array.from(planItem().querySelectorAll("div")).map((line) => line.textContent);
    expect(lines).toContain('−  "days": 30,');
    expect(lines).toContain('+  "days": 14,');
    // A line both sides hold is drawn once, unmarked.
    expect(lines.filter((line) => line?.trim() === '"unit": "day"')).toEqual(['   "unit": "day"']);
  });

  // Fails if the passage is cut by UTF-16 units: the mark then starts one character late.
  it("marks the quoted spans in a found citation's passage", async () => {
    const passage = "😀 Refunds take 14 days from delivery.";
    const start = Array.from("😀 Refunds take ").length;
    await open(
      planned({
        plan: [
          item({
            citations: [citation({ passage, quote_spans: [[start, start + 7]] })],
            verdict_counts: { found: 1, not_in_cited_revision: 0, unchecked: 0 },
          }),
        ],
      }),
    );
    const row = planItem();
    expect(within(row).getByText("kb://policies/refunds")).toBeInTheDocument();
    expect(within(row).getByText("revision 3")).toBeInTheDocument();
    const marks = Array.from(row.querySelectorAll("mark")).map((mark) => mark.textContent);
    expect(marks).toEqual(["14 days"]);
    expect(row.querySelector("mark")?.parentElement?.textContent).toBe(passage);
  });

  // Fails if a citation the server did not name is drawn as a row, with a revision, or
  // with anything it carries; if it is left out of the count; or if the count gives a
  // cause: the server names no document for one that is gone as for one kept back.
  it("shows a count and no document name for a citation the reader cannot read", async () => {
    await open(
      planned({
        plan: [
          item({
            citations: [
              citation({ verdict: "unchecked", reason: "superseded", passage: "" }),
              citation({ key: null, version: null, verdict: "unchecked", reason: "unreadable", passage: "kept back" }),
            ],
            verdict_counts: { found: 0, not_in_cited_revision: 0, unchecked: 2 },
            reason_counts: { superseded: 1, unreadable: 1 },
          }),
        ],
      }),
    );
    const row = planItem();
    expect(within(row).getByText("1 citation with no document shown to you")).toBeInTheDocument();
    expect(within(row).queryByText("kept back")).toBeNull();
    expect(within(row).getAllByText(/^revision /)).toHaveLength(1);
    // The citation that is named reads its reason in words.
    expect(within(row).getByText("the document changed since")).toBeInTheDocument();
    expect(
      within(row).getByText(
        "0 found, 0 not in the cited revision, 2 not checked: the document changed since (1), you cannot read the document (1)",
      ),
    ).toBeInTheDocument();
  });

  // Fails if the verdict counts are shown without what `found` does not say.
  it("shows the note that found is not support", async () => {
    await open(
      planned({
        plan: [item({ citations: [citation()], verdict_counts: { found: 1, not_in_cited_revision: 0, unchecked: 0 } })],
      }),
    );
    const row = planItem();
    expect(within(row).getByText("1 found, 0 not in the cited revision, 0 not checked")).toBeInTheDocument();
    expect(within(row).getByText(FOUND_NOTE)).toBeInTheDocument();
  });

  // Fails if Accept is hidden where the server does not offer it, works there, or two of
  // the server's reasons share one sentence.
  it("gives one reason per case when accept is unavailable", async () => {
    const cases = {
      signed_out: "Sign-in is off on this server, so nobody can accept.",
      service_account: "A service account cannot accept.",
      role: "Only an admin of this namespace can accept.",
      actor: "You prepared this plan.",
      filer: "This plan rests on your report; another admin must accept it.",
    };
    for (const [code, sentence] of Object.entries(cases)) {
      const { ops } = await open(planned({ actions: ["cancel"], action_reasons: { apply: code } }));
      expect(accept()).toHaveAttribute("aria-disabled", "true");
      expect(accept()).toHaveAccessibleDescription(sentence);
      await userEvent.click(accept());
      expect(ops()).toEqual(["get"]);
      cleanup();
    }
  });

  // Fails if a plan whose target moved cannot be sent from the page, is sent without the
  // warning, or the page keeps Accept on the plan the server stored stale; or if the focus
  // of the button that leaves drops to the page.
  it("a changed target can still be sent and reads stale after", async () => {
    const moved = planned({ plan: [item({ target_changed: true })] });
    const { ops } = await open(
      moved,
      refused(409, {
        code: "PRECONDITION_FAILED",
        message: "the plan is stale",
        reason: "stale",
        plan_state: "stale",
        items: [{ item: NAME, reason: "target_changed" }],
      }),
      read({
        ...moved,
        plan_state: "stale",
        decided_by: "bo",
        actions: [],
        action_reasons: { apply: "state", cancel: "state" },
        outcomes: [{ item: NAME, state: "stale", reason: "target_changed" }],
      }),
    );
    expect(within(planItem()).getByText("Changed since the plan")).toBeInTheDocument();
    expect(screen.getByText(PLAN_STALE_WARNING)).toBeInTheDocument();
    expect(accept()).not.toHaveAttribute("aria-disabled");
    await userEvent.click(accept());
    expect(await screen.findByText("Stale: the target changed since the plan was prepared")).toBeInTheDocument();
    expect(ops()).toEqual(["get", "apply", "get"]);
    expect(screen.getByText("Stale, 0 of 1 published")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Accept|Reject/ })).toBeNull();
    expect(screen.queryByText(PLAN_STALE_WARNING)).toBeNull();
    // The button pressed is gone: the focus it held is on the plan's heading.
    expect(screen.getByRole("heading", { name: "Plan" })).toHaveFocus();
  });

  // Fails if the accept names another hash than the plan on the page, such as one read
  // again before the call: the reviewer would approve text the page did not show.
  it("sends the hash of the plan it shows", async () => {
    const { ops, sent } = await open(
      planned(),
      json({ correction: planned(), outcomes: [], reports: [] }),
      read(planned()),
    );
    await userEvent.click(accept());
    await waitFor(() => expect(ops()).toEqual(["get", "apply", "get"]));
    expect(sent(1)).toMatchObject({ org: "acme", namespace: "team", correction_id: ID, approved_sha256: SHA });
  });

  // Fails if a stray click on Accept and publish publishes: the person is asked first, and
  // Cancel sends nothing.
  it("asks before an accept, and Cancel sends nothing", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const { ops } = await open(planned(), json({ correction: planned(), outcomes: [], reports: [] }), read(planned()));
    await userEvent.click(accept());
    await waitFor(() =>
      expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Accept and publish this plan?" })),
    );
    expect(ops()).toEqual(["get"]);
    expect(accept()).not.toHaveAttribute("aria-disabled");
  });

  // Fails if the confirm of a plan an accept marks stale promises a publish or names its
  // button so, counts an item an earlier accept published, says a procedure revision is not
  // served, or, with every item published, promises a publish instead of the open reports
  // or counts none of them. The page's button reads as its confirm's.
  it("words the accept's confirm by what it would do", async () => {
    const asked = async (held: Correction) => {
      cleanup();
      vi.mocked(confirmAction).mockClear();
      vi.mocked(confirmAction).mockResolvedValueOnce(false);
      await open(held);
      const button = accept().textContent;
      await userEvent.click(accept());
      await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
      const { title, message, confirmLabel } = vi.mocked(confirmAction).mock.calls[0][0];
      expect(button).toBe(confirmLabel);
      return [title, message, confirmLabel];
    };
    expect(await asked(planned({ plan: [item({ target_changed: true })] }))).toEqual([
      "Accept this plan?",
      `${PLAN_STALE_WARNING} An accept is not undone.`,
      "Accept",
    ]);
    const four = [
      item({ item: "a" }),
      item({ item: "b" }),
      item({ item: "c", action: "procedure" }),
      item({ item: "d", action: "procedure" }),
    ];
    const open2 = (["rep-1", "rep-2"] as const).map((id) => ({
      report_id: id,
      state: "open",
      reason: "resolve_failed",
    }));
    const partly = planned({
      plan_state: "partly_applied",
      plan_items: 4,
      applied_items: 1,
      plan: four,
      outcomes: [{ item: "b", state: "applied" }],
      reports: open2,
    });
    expect(await asked(partly)).toEqual([
      "Accept and publish this plan?",
      "1 item is published as shown, and readers are served it from now on. 2 procedure revisions are published and served at once, and each stays under test until its procedure's evaluation keeps it or restores the graph before it. An accept is not undone: a later correction replaces what it published.",
      "Accept and publish",
    ]);
    const settled = four.map((one) => ({ item: one.item, state: "applied" }));
    expect(await asked({ ...partly, applied_items: 4, outcomes: settled })).toEqual([
      "Accept this plan?",
      "Every item is published. The accept resolves what it can of the 2 reports still open.",
      "Accept",
    ]);
    expect(await asked({ ...partly, applied_items: 4, outcomes: settled, reports: [] })).toEqual([
      "Accept this plan?",
      "Every item is published. The accept resolves what it can of the reports still open.",
      "Accept",
    ]);
  });

  // Fails if a rejection is sent with no reason, the page keeps the decision buttons on
  // the plan it rejected, the head does not show the reason the read after it serves, or
  // the focus drops to the page when they leave.
  it("needs a reason to reject", async () => {
    const half = planned({
      plan_state: "partly_applied",
      plan_items: 2,
      applied_items: 1,
      plan: [item(), item({ item: "second" })],
    });
    const rejected = {
      ...half,
      plan_state: "rejected",
      decided_by: "bo",
      decision_reason: "The source is out of date.",
      actions: [],
      action_reasons: {},
    };
    const { ops, sent } = await open(half, json({ correction: rejected }), read(rejected));
    await userEvent.click(screen.getByRole("button", { name: "Reject plan…" }));
    const dialog = await screen.findByRole("dialog", { name: "Reject this plan" });
    expect(await axeViolations(dialog)).toEqual([]);
    await userEvent.click(within(dialog).getByRole("button", { name: "Reject plan" }));
    expect(within(dialog).getByText("Enter a reason.")).toBeInTheDocument();
    expect(ops()).toEqual(["get"]);

    await userEvent.type(within(dialog).getByLabelText("Reason"), "  The source is out of date.  ");
    await userEvent.click(within(dialog).getByRole("button", { name: "Reject plan" }));
    expect(await screen.findByText("Rejected, 1 of 2 published")).toBeInTheDocument();
    expect(ops()).toEqual(["get", "cancel", "get"]);
    expect(sent(1)).toMatchObject({
      org: "acme",
      namespace: "team",
      correction_id: ID,
      reason: "The source is out of date.",
    });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("button", { name: /Accept|Reject/ })).toBeNull();
    expect(screen.getByText("bo")).toBeInTheDocument();
    expect(rejectionReason()).toHaveTextContent("The source is out of date.");
    // The dialog's opener is gone: the focus is on the plan's heading.
    expect(screen.getByRole("heading", { name: "Plan" })).toHaveFocus();
  });

  // Fails if the head drops the reason a plan was rejected with, draws it as markup or
  // on one line, or draws the row for a reason that is empty, absent or not a rejection's.
  it("shows the rejecter's reason as text and no row without one", async () => {
    const reason = "<b>Old</b> source.\nSee the review.";
    const rejected = (over: Partial<Correction> = {}) =>
      planned({ plan_state: "rejected", decided_by: "bo", actions: [], ...over });
    const { container } = await open(rejected({ decision_reason: reason }));
    expect(rejectionReason()?.textContent).toBe(reason);
    expect(rejectionReason()).toHaveClass("whitespace-pre-wrap");
    expect(container.querySelector("b")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    // A reason a redaction or the rejecter's erasure removed, and an answer without the field.
    for (const held of [rejected({ decision_reason: "" }), rejected()]) {
      cleanup();
      await open(held);
      expect(screen.getByText("Decided by")).toBeInTheDocument();
      expect(rejectionReason()).toBeNull();
    }
    cleanup();
    await open(planned());
    expect(screen.queryByText("Decided by")).toBeNull();
    expect(rejectionReason()).toBeNull();
  });

  // Fails if a rejected plan still shows the refusal of an accept sent before it or the
  // sentence about a changed plan.
  it("a rejection clears what an earlier accept left on the page", async () => {
    const reject = async () => {
      await userEvent.click(screen.getByRole("button", { name: "Reject plan…" }));
      const dialog = await screen.findByRole("dialog", { name: "Reject this plan" });
      await userEvent.type(within(dialog).getByLabelText("Reason"), "Out of date.");
      await userEvent.click(within(dialog).getByRole("button", { name: "Reject plan" }));
      expect(await screen.findByText("Rejected, 0 of 1 published")).toBeInTheDocument();
    };
    const rejected = planned({ plan_state: "rejected", decided_by: "bo", actions: [] });

    await open(
      planned(),
      refused(503, { code: "OVERLOADED", message: "the citations could not all be checked; retry" }),
      json({ correction: rejected }),
      read(rejected),
    );
    await userEvent.click(accept());
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    await reject();
    expect(screen.queryByRole("alert")).toBeNull();

    cleanup();
    await open(
      planned(),
      refused(409, { code: "PRECONDITION_FAILED", message: "read the plan again", reason: "plan_sha256" }),
      read(planned({ plan_sha256: NEXT_SHA })),
      json({ correction: rejected }),
      read(rejected),
    );
    await userEvent.click(accept());
    expect(await screen.findByText(PLAN_CHANGED)).toBeInTheDocument();
    await reject();
    expect(screen.queryByText(PLAN_CHANGED)).toBeNull();
  });

  // Fails if what an accept did is not shown, a refused item reads as published, or
  // a published row is named by anything but the head of its content hash; or if the row
  // an item published reads as a target that moved under the plan.
  it("shows a refused item beside the applied ones and the report line", async () => {
    const two = planned({ plan_items: 2, plan: [item(), item({ item: "second", action: "procedure" })] });
    const outcomes = [
      { item: NAME, state: "applied", content_sha256: PUBLISHED },
      { item: "second", state: "refused", code: "PRECONDITION_FAILED" },
    ];
    const reports = [{ report_id: "rep-1", state: "resolved", resolution_revision: "1765432100000000123" }];
    const after = {
      ...two,
      plan_state: "partly_applied",
      applied_items: 1,
      decided_by: "bo",
      // The row the plan published is at another revision than the plan was written on.
      plan: [item({ target_changed: true }), item({ item: "second", action: "procedure" })],
      outcomes,
      reports,
    };
    await open(two, json({ correction: after, outcomes, reports }), read(after));
    await userEvent.click(accept());
    expect(await screen.findByText("Published 9f8e7d6c5b4a")).toBeInTheDocument();
    expect(screen.getByText("Refused: PRECONDITION_FAILED")).toBeInTheDocument();
    // The report is the link; the line reads as one sentence.
    expect(acceptLines()).toContain("Report rep-1 resolved on revision 1765432100000000123");
    expect(await screen.findByText("Partly published, 1 of 2 published")).toBeInTheDocument();
    // Still decidable: a repeat of the accept tries the refused item again, and the item
    // it published holds no accept back.
    expect(accept()).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByText(PLAN_STALE_WARNING)).toBeNull();
    expect(screen.queryByText("Changed since the plan")).toBeNull();

    // A procedure's revision that waits for its evaluation says so.
    cleanup();
    await open({
      ...after,
      outcomes: [{ item: "second", state: "applied", under_test: true, revision: 3 }],
      reports: [],
    });
    expect(screen.getByText("Published as revision 3, under test")).toBeInTheDocument();
  });

  // Fails if a promoted definition or a procedure's revision reads as a bare "Published",
  // a revision under test reads as serving, or a published row loses its hash.
  it.each<[string, Partial<CorrectionOutcome>, string]>([
    ["a promoted definition", { promoted: true, content_sha256: PUBLISHED }, "Published and promoted to every reader"],
    ["a procedure revision under test", { revision: 3, under_test: true }, "Published as revision 3, under test"],
    ["a procedure revision that serves", { revision: 3, under_test: false }, "Published as revision 3"],
    ["a row", { content_sha256: PUBLISHED, promoted: false, revision: 0 }, "Published 9f8e7d6c5b4a"],
    ["nothing more", {}, "Published"],
  ])("words each published item by what it published: %s", async (_case, outcome, words) => {
    await open(
      planned({
        plan_state: "applied",
        applied_items: 1,
        outcomes: [{ item: NAME, state: "applied", ...outcome }],
        actions: [],
        action_reasons: { apply: "state", cancel: "state" },
      }),
    );
    expect(acceptLines()).toEqual([`${NAME}${words}`]);
  });

  // Fails if a report a plan resolves, rests on or settled is text, opens elsewhere than
  // that report in this namespace, is linked by its whole id, or a reference no page opens,
  // or one the server withheld, becomes a link. Opened outside the Corrections tab, no
  // report has a name to hand: each is the head of its id.
  it("links the reports a plan resolves, rests on and settled", async () => {
    await open(
      planned({
        plan_state: "partly_applied",
        plan: [
          item({
            resolves: ["rep-1", "rep-2"],
            supports: [
              { ref: "report:rep-3", kind: "report" },
              { ref: "run:run-7", kind: "run" },
              { ref: "memory:mem-1", kind: "memory" },
              { ref: null, kind: "report" },
            ],
            conflicting: [{ ref: "report:rep-4", kind: "report" }],
          }),
        ],
        reports: [
          { report_id: "rep-1", state: "resolved", resolution_revision: "1765432100000000123" },
          { report_id: "rep-2", state: "open", reason: "under_test" },
        ],
      }),
    );
    const did = screen.getByText("What the accept did").nextElementSibling as HTMLElement;
    expect(linksIn(did)).toEqual([
      ["Report rep-1", ...reportPage("rep-1")],
      ["Report rep-2", ...reportPage("rep-2")],
    ]);
    expect(acceptLines()).toEqual([
      "Report rep-1 resolved on revision 1765432100000000123",
      "Report rep-2 stays open: the procedure revision is still under test",
    ]);
    expect(linksIn(planItem())).toEqual([
      ["Report rep-4", ...reportPage("rep-4")],
      ["Report rep-3", ...reportPage("rep-3")],
      ["run:run-7", "/runs", { run: "run-7", namespace: "team" }],
      ["Report rep-1", ...reportPage("rep-1")],
      ["Report rep-2", ...reportPage("rep-2")],
    ]);
    for (const text of ["memory:mem-1", "A report that is not shown to you"])
      expect(within(planItem()).getByText(text).closest("a")).toBeNull();
  });

  // Fails if a report that stays open drops why, two reasons share one wording, or a
  // reason this build does not know is drawn as nothing.
  it("words a report that stays open by its reason", async () => {
    const open_ = (report_id: string, reason: string, more: object = {}) => ({
      report_id,
      state: "open",
      reason,
      ...more,
    });
    await open(
      planned({
        plan_state: "partly_applied",
        reports: [
          open_("r1", "item_refused", { item: "second" }),
          open_("r2", "under_test"),
          open_("r3", "awaits_promotion"),
          open_("r4", "not_served_revision"),
          open_("r5", "revision_replaced"),
          open_("r6", "resolve_failed"),
          open_("r7", "target_gone"),
          { report_id: "r8", state: "dismissed" },
        ],
      }),
    );
    expect(acceptLines()).toEqual([
      "Report r1 stays open: item second was not published",
      "Report r2 stays open: the procedure revision is still under test",
      "Report r3 stays open: the corrected fact is not promoted yet",
      "Report r4 stays open: readers are served another revision",
      "Report r5 stays open: the procedure serves another graph",
      "Report r6 stays open: resolving failed; accept again to retry",
      "Report r7 stays open: target_gone",
      "Report r8 was dismissed",
    ]);
  });

  // Fails if a plan that takes no decision still offers one: the server would refuse it.
  it("offers no accept on a stale plan", async () => {
    for (const plan_state of ["stale", "rejected", "applied"]) {
      await open(planned({ plan_state, actions: [], action_reasons: { apply: "state", cancel: "state" } }));
      expect(screen.getByText(NAME)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Accept|Reject/ })).toBeNull();
      cleanup();
    }
  });

  // Fails if the refusal for a citation the reviewer cannot read is drawn as a generic
  // permission error, names no item, or makes the page read the plan again.
  it("says who must accept when a cited document is unreadable", async () => {
    const { ops } = await open(
      planned(),
      refused(403, {
        code: "AUTH_INSUFFICIENT",
        message: "item 'fix-refund-window' cites a document you cannot read",
        reason: "citation_unreadable",
        item: NAME,
      }),
    );
    await userEvent.click(accept());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `You cannot read a document item ${NAME} cites; an admin who can must accept.`,
    );
    expect(ops()).toEqual(["get", "apply"]);
    expect(accept()).not.toHaveAttribute("aria-disabled");

    // Any other refusal is the server's words.
    cleanup();
    await open(
      planned(),
      refused(503, { code: "OVERLOADED", message: "the citations could not all be checked; retry", retry_after_s: 5 }),
    );
    await userEvent.click(accept());
    expect(await screen.findByRole("alert")).toHaveTextContent(/the citations could not all be checked; retry/i);
  });

  // Fails if a memory version reaches the page: it is above 2^53, so the number a browser
  // parses is another version than the one stored.
  it("prints no memory version from a number", async () => {
    const version = "1765432100000000123";
    // The body as the server writes it: the versions are JSON numbers.
    const body = JSON.stringify({
      found: true,
      correction: planned({
        plan_state: "partly_applied",
        applied_items: 1,
        outcomes: [{ item: NAME, state: "applied", content_sha256: PUBLISHED }],
      }),
    })
      .replace('"target_changed":false', `"target_changed":false,"target":{"version":${version}}`)
      .replace('"value":"Refunds take 30 days."', `"value":"Refunds take 30 days.","version":${version}`)
      .replace('"state":"applied"', `"state":"applied","version":${version}`);
    expect(body.split(version)).toHaveLength(4);
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(body, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const { container } = render(
      <CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />,
    );
    await screen.findByRole("heading", { name: "Plan" });
    expect(screen.getByText("Published 9f8e7d6c5b4a")).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/17654321/);
  });

  // Fails if a value, a passage or a reference is set as HTML.
  it("renders markup in a value as text", async () => {
    const markup = '<img src=x onerror="alert(1)"><b>bold</b>';
    const { container } = await open(
      planned({
        plan: [
          item({
            proposed: markup,
            citations: [citation({ passage: `${markup} Refunds`, quote_spans: [[0, 4]] })],
            verdict_counts: { found: 1, not_in_cited_revision: 0, unchecked: 0 },
            conflicting: [{ ref: `document:${markup}`, kind: "document" }],
            supports: [{ ref: null, kind: "report" }],
            resolves: ["rep-1"],
          }),
        ],
      }),
    );
    expect(container.querySelector("img, b, script")).toBeNull();
    const row = planItem();
    expect(within(row).getByText(markup)).toBeInTheDocument();
    expect(within(row).getByText(`document:${markup}`)).toBeInTheDocument();
    expect(within(row).getByText("A report that is not shown to you")).toBeInTheDocument();
    expect(within(row).getByText("Report rep-1")).toBeInTheDocument();
  });

  // Fails if a second press while the first accept runs sends a second call.
  it("disables accept while one is in flight", async () => {
    let answer: (response: Response) => void = () => {};
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    const { ops } = await open(planned(), pending, read(planned()));
    await userEvent.dblClick(accept());
    expect(accept()).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("button", { name: "Reject plan…" })).toHaveAccessibleDescription(
      "Wait for the accept to finish.",
    );
    await userEvent.click(accept());
    expect(ops()).toEqual(["get", "apply"]);
    answer(json({ correction: planned(), outcomes: [], reports: [] }));
    await waitFor(() => expect(ops()).toEqual(["get", "apply", "get"]));
    await waitFor(() => expect(accept()).not.toHaveAttribute("aria-disabled"));
  });

  // Fails if a 409 is drawn as an error over the old plan, or the page does not read the
  // plan again: the reviewer would keep pressing Accept on a plan that is gone.
  it("an accept answered 409 leaves the page on the stale plan", async () => {
    const cited = planned({
      plan: [item({ citations: [citation()], verdict_counts: { found: 1, not_in_cited_revision: 0, unchecked: 0 } })],
    });
    const { ops } = await open(
      cited,
      refused(409, { code: "PRECONDITION_FAILED", message: "the plan is stale", reason: "stale", plan_state: "stale" }),
      read({
        ...cited,
        plan_state: "stale",
        actions: [],
        action_reasons: { apply: "state", cancel: "state" },
        outcomes: [{ item: NAME, state: "stale", reason: "superseded" }],
      }),
    );
    await userEvent.click(accept());
    expect(await screen.findByText("Stale: the document changed since")).toBeInTheDocument();
    expect(ops()).toEqual(["get", "apply", "get"]);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(PLAN_CHANGED)).toBeNull();
    expect(screen.queryByRole("button", { name: /Accept|Reject/ })).toBeNull();

    // Another plan under the same correction: the page shows it and says to read it.
    cleanup();
    const next = planned({ plan_sha256: NEXT_SHA, plan: [item({ proposed: "Refunds take 21 days." })] });
    const again = await open(
      planned(),
      refused(409, {
        code: "PRECONDITION_FAILED",
        message: "approved_sha256 is not the plan's hash; read the plan again",
        reason: "plan_sha256",
        current_sha256: NEXT_SHA,
      }),
      read(next),
      json({ correction: next, outcomes: [], reports: [] }),
    );
    await userEvent.click(accept());
    expect(await screen.findByText("Refunds take 21 days.")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(PLAN_CHANGED);
    expect(screen.getByText(NEXT_SHA.slice(0, 12))).toBeInTheDocument();
    // The next press approves the plan now shown.
    await userEvent.click(accept());
    await waitFor(() => expect(again.ops()).toEqual(["get", "apply", "get", "apply", "get"]));
    expect(again.sent(3).approved_sha256).toBe(NEXT_SHA);
    expect(screen.queryByText(PLAN_CHANGED)).toBeNull();

    // A plan another reviewer decided meanwhile: its state, and why nothing was sent on.
    cleanup();
    const applied = planned({ plan_state: "applied", applied_items: 1, decided_by: "cy", actions: [] });
    await open(
      planned(),
      refused(409, {
        code: "PRECONDITION_FAILED",
        message: "the correction holds no plan that awaits review",
        reason: "state",
        state: "closed",
        plan_state: "applied",
      }),
      read(applied),
    );
    await userEvent.click(accept());
    expect(await screen.findByText("Published, 1 of 1 published")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(PLAN_CHANGED);
    expect(screen.queryByRole("button", { name: /Accept|Reject/ })).toBeNull();
  });
});
