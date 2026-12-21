import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CorrectionDetail as Correction, CorrectionStage } from "../../api/corrections";
import { axeViolations } from "../../test/axe";
import { CorrectionDetail } from "./CorrectionDetail";

// One correction as the Review queue's Corrections tab opens it: what a stage's references,
// external sources and cost read as, when Cancel is offered, and what a correction that is
// not served reads as. The client is the real one over a stubbed network.

const ID = "cor-0123456789abcdef0123-01";

const stage = (over: Partial<CorrectionStage> = {}): CorrectionStage => ({
  stage: "read-the-report",
  outcome: "completed",
  reason: "",
  inspected: [],
  external: [],
  outputs: [],
  cost: { usd: 0, input_tokens: 0, output_tokens: 0, model: "", source: "reported" },
  ...over,
});

const correction = (over: Partial<Correction> = {}): Correction => ({
  correction_id: ID,
  state: "open",
  result: "",
  plan_state: "",
  plan_items: 0,
  applied_items: 0,
  opened_by: "ana",
  attempt: 2,
  cost_usd: 0,
  interrupted: false,
  opened_at: "2026-01-02 03:04:05",
  updated_at: "2026-01-02 04:04:05",
  limits: { max_stages: 20, max_refs: 50, max_usd: 2.5, max_idle_s: 3600 },
  inputs: [{ ref: "report:rep-1", kind: "report", revision_text: "4", changed_since: false }],
  stages: [],
  actions: ["cancel"],
  action_reasons: { apply: "state" },
  ...over,
});

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

/** Answers each call in turn; a call past the last finds no correction. */
function stubFetch(...answers: Response[]) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => json({ found: false }));
  for (const response of answers) fetchMock.mockResolvedValueOnce(response);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The detail of `held`, once its read has answered. */
async function open(held: Correction) {
  const fetchMock = stubFetch(json({ found: true, correction: held }));
  const view = render(
    <CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />,
  );
  await screen.findByRole("heading", { name: "Stages" });
  return { fetchMock, ...view };
}

const stageRow = (name: string) => screen.getByText(name).closest("li") as HTMLElement;
/** The line of one reference. */
const line = (ref: string) => screen.getByText(ref).closest("li") as HTMLElement;
/** What stands under a label of the facts, or null with no such row. */
const fact = (label: string) =>
  (screen.queryByText(label, { selector: "dt" })?.nextElementSibling as HTMLElement | null | undefined) ?? null;
/** The labels of the correction's facts, in the order drawn. */
const factLabels = () =>
  [...(screen.getByText("Id", { selector: "dt" }).parentElement?.querySelectorAll("dt") ?? [])].map(
    (dt) => dt.textContent,
  );
/** Each link on screen: its text, its path and its query. */
const links = () =>
  screen.getAllByRole("link").map((link) => {
    const to = new URL(link.getAttribute("href") ?? "", window.location.origin);
    return [link.textContent, to.pathname, Object.fromEntries(to.searchParams)];
  });

describe("One correction", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  // Fails if a reference the host could not read is drawn as read, carries a revision, or
  // the two gaps share one wording.
  it("shows a gap for a reference that was not read", async () => {
    const { fetchMock, container } = await open(
      correction({
        stages: [
          stage({
            inspected: [
              { ref: "memory:mem-1", kind: "memory", revision_text: "7", changed_since: false, state: "read" },
              { ref: "memory:mem-2", kind: "memory", revision_text: "0", changed_since: null, state: "unreadable" },
              { ref: "run:run-9", kind: "run", revision_text: "0", changed_since: null, state: "missing" },
            ],
          }),
        ],
      }),
    );
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/knowledge\.corrections\.get$/);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      org: "acme",
      namespace: "team",
      correction_id: ID,
    });
    const read = screen.getByText("memory:mem-1").closest("li") as HTMLElement;
    expect(within(read).getByText("revision 7")).toBeInTheDocument();
    expect(within(read).queryByText(/Not read|not known|Changed since/)).toBeNull();
    const unreadable = screen.getByText("memory:mem-2").closest("li") as HTMLElement;
    expect(within(unreadable).getByText("Not read: no access")).toBeInTheDocument();
    expect(within(unreadable).queryByText(/revision/)).toBeNull();
    const missing = screen.getByText("run:run-9").closest("li") as HTMLElement;
    expect(within(missing).getByText("Not read: missing")).toBeInTheDocument();
    expect(within(missing).queryByText(/revision/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a reference written again since the stage reads as unchanged, or one whose
  // change the server could not tell reads as changed or as unchanged.
  it("marks a reference that changed since the stage", async () => {
    await open(
      correction({
        stages: [
          stage({
            inspected: [
              { ref: "document:kb://a", kind: "document", revision_text: "3", changed_since: true, state: "read" },
              { ref: "document:kb://b", kind: "document", revision_text: "5", changed_since: false, state: "read" },
              { ref: "", kind: "memory", revision_text: "9", changed_since: null, state: "read" },
            ],
          }),
        ],
      }),
    );
    const changed = screen.getByText("document:kb://a").closest("li") as HTMLElement;
    expect(within(changed).getByText("revision 3")).toBeInTheDocument();
    expect(within(changed).getByText("Changed since")).toBeInTheDocument();
    const same = screen.getByText("document:kb://b").closest("li") as HTMLElement;
    expect(within(same).queryByText(/Changed since|not known/)).toBeNull();
    // A record the caller cannot read now is served with its kind alone.
    const unknown = within(stageRow("read-the-report")).getByText("A memory that is not shown to you");
    expect(within(unknown.closest("li") as HTMLElement).getByText("Changed since: not known")).toBeInTheDocument();
  });

  // Fails if a correction that ended does not say why, a cancelled one does not say who
  // cancelled it, the run is text or opens elsewhere than the run in this namespace, a row
  // is drawn for a field the answer does not carry, or whoever decided a plan is named as
  // the canceller.
  it("shows why it ended, who cancelled it and its run, and no row without the field", async () => {
    const final = { actions: [], action_reasons: { cancel: "state", apply: "state" } };
    await open(
      correction({
        ...final,
        state: "cancelled",
        reason: "Opened on the wrong report.",
        decided_by: "lead@example.com",
        run_id: "run-7",
      }),
    );
    expect(fact("Reason")).toHaveTextContent("Opened on the wrong report.");
    expect(fact("Reason")).toHaveClass("whitespace-pre-wrap");
    expect(fact("Cancelled by")).toHaveTextContent("lead@example.com");
    expect(within(fact("Run") as HTMLElement).getByRole("link", { name: "run-7" })).toBeVisible();
    expect(links()).toContainEqual(["run-7", "/runs", { run: "run-7", namespace: "team" }]);
    expect(factLabels()).toEqual([
      "Id",
      "State",
      "Reason",
      "Cancelled by",
      "Opened by",
      "Run",
      "Attempt",
      "Opened",
      "Changed",
      "Cost",
    ]);
    cleanup();

    // Open, under no run: none of the three.
    await open(correction({ reason: "", decided_by: "", run_id: "" }));
    for (const label of ["Reason", "Cancelled by", "Run"]) expect(fact(label)).toBeNull();
    cleanup();
    // An answer without the fields.
    await open(correction());
    for (const label of ["Reason", "Cancelled by", "Run"]) expect(fact(label)).toBeNull();
    cleanup();

    // A rejected plan names its rejecter in the plan, not as a canceller.
    await open(
      correction({
        ...final,
        state: "closed",
        result: "awaiting_review",
        plan_state: "rejected",
        plan_sha256: "a".repeat(64),
        reason: "The plan is ready for review.",
        decided_by: "lead@example.com",
        decision_reason: "Not this quarter.",
      }),
    );
    expect(fact("Reason")).toHaveTextContent("The plan is ready for review.");
    expect(fact("Cancelled by")).toBeNull();
    expect(fact("Decided by")).toHaveTextContent("lead@example.com");
    expect(factLabels().slice(0, 5)).toEqual(["Id", "State", "Result", "Reason", "Opened by"]);
    cleanup();

    // A canceller the server names with no person.
    await open(correction({ ...final, state: "cancelled", reason: "Stopped.", decided_by: "-" }));
    expect(fact("Reason")).toHaveTextContent("Stopped.");
    expect(fact("Cancelled by")).toBeNull();
  });

  // Fails if an input written again since it was read says nothing, an unchanged one is
  // marked, one whose change is not known reads as either, or an input reads as a gap.
  it("marks an input that changed since it was read", async () => {
    await open(
      correction({
        inputs: [
          { ref: "memory:mem-1", kind: "memory", revision_text: "7", changed_since: true },
          { ref: "memory:mem-2", kind: "memory", revision_text: "8", changed_since: false },
          { ref: "document:kb://a", kind: "document", revision_text: "3", changed_since: null },
          { ref: "document:kb://b", kind: "document", revision_text: "4" },
        ],
      }),
    );
    expect(within(line("memory:mem-1")).getByText("Changed since")).toBeInTheDocument();
    expect(within(line("memory:mem-1")).getByText("revision 7")).toBeInTheDocument();
    expect(within(line("memory:mem-2")).queryByText(/Changed since|not known/)).toBeNull();
    expect(within(line("memory:mem-2")).getByText("revision 8")).toBeInTheDocument();
    for (const ref of ["document:kb://a", "document:kb://b"])
      expect(within(line(ref)).getByText("Changed since: not known")).toBeInTheDocument();
    expect(screen.queryByText(/Not read/)).toBeNull();
    // One line an input, none inside another.
    const list = line("memory:mem-1").parentElement as HTMLElement;
    expect(list.children).toHaveLength(4);
    expect(list.querySelector("li li")).toBeNull();
  });

  // Fails if a report or a run the correction read is text, opens another page or another
  // namespace, if a reference the server withheld or a record no page opens is a link, if
  // text the server never read (an output, an external address) becomes one, or if a report
  // with no name to hand is linked by its whole id.
  it("links a report and a run reference of an input and of a stage, and no withheld one", async () => {
    const report = "0123456789abcdef0123456789abcdef";
    await open(
      correction({
        inputs: [
          { ref: `report:${report}`, kind: "report", revision_text: "4", changed_since: false },
          { ref: "run:run-7", kind: "run", revision_text: "0", changed_since: false },
          { ref: "memory:mem-1", kind: "memory", revision_text: "7", changed_since: false },
          { ref: "", kind: "report", revision_text: "0", changed_since: null },
        ],
        stages: [
          stage({
            inspected: [
              { ref: "report:rep-2", kind: "report", revision_text: "2", changed_since: false, state: "read" },
              { ref: "run:run-9", kind: "run", revision_text: "0", changed_since: null, state: "missing" },
            ],
            external: [{ label: "wiki", address: "run:run-1", state: "read" }],
            outputs: ["report:rep-3"],
          }),
        ],
      }),
    );
    const reports = (id: string) => ({ tab: "reports", report: id, namespace: "team" });
    // Opened outside the Corrections tab, no report has a name to hand: the head of its id.
    expect(links()).toEqual([
      ["Report 0123456789ab", "/admin/review_queue", reports(report)],
      ["run:run-7", "/runs", { run: "run-7", namespace: "team" }],
      ["Report rep-2", "/admin/review_queue", reports("rep-2")],
      ["run:run-9", "/runs", { run: "run-9", namespace: "team" }],
    ]);
    // A linked reference keeps the revision that was read beside it.
    expect(within(line("Report 0123456789ab")).getByText("revision 4")).toBeInTheDocument();
    for (const text of ["A report that is not shown to you", "memory:mem-1", "report:rep-3", "run:run-1"])
      expect(screen.getByText(text).closest("a")).toBeNull();
  });

  // Fails if a stage's cost drops who measured it, its tokens or its model, or a stage
  // that cost nothing prints a sum.
  it("labels a cost as reported or metered", async () => {
    await open(
      correction({
        cost_usd: 0.0512,
        stages: [
          stage({
            stage: "host-stage",
            cost: { usd: 0.0412, input_tokens: 1200, output_tokens: 300, model: "model-a", source: "reported" },
          }),
          stage({
            stage: "server-stage",
            outcome: "skipped",
            cost: { usd: 0.01, input_tokens: 0, output_tokens: 0, model: "", source: "metered" },
          }),
          stage({ stage: "free-stage", outcome: "failed" }),
        ],
      }),
    );
    expect(
      within(stageRow("host-stage")).getByText("$0.0412, 1,200 input and 300 output tokens, model-a, reported"),
    ).toBeInTheDocument();
    expect(within(stageRow("server-stage")).getByText("$0.0100, metered")).toBeInTheDocument();
    expect(within(stageRow("free-stage")).getByText("—, reported")).toBeInTheDocument();
    // The outcome of each stage, in the stored order.
    expect(screen.getAllByRole("listitem").filter((li) => li.hasAttribute("data-stage"))).toHaveLength(3);
    expect(within(stageRow("host-stage")).getByText("Completed")).toBeInTheDocument();
    expect(within(stageRow("server-stage")).getByText("Skipped")).toBeInTheDocument();
    expect(within(stageRow("free-stage")).getByText("Failed")).toBeInTheDocument();
    // The correction's own sum.
    expect(screen.getByText("$0.0512")).toBeInTheDocument();
  });

  // Fails if an external source's address is a link, or the source reads as checked by the
  // server.
  it("shows an external source as unverified text", async () => {
    await open(
      correction({
        stages: [
          stage({
            external: [
              { label: "Billing wiki", address: "https://wiki.example.com/billing", state: "read" },
              { label: "Vendor portal", address: "", state: "no_access" },
            ],
            outputs: ["document:kb://draft"],
          }),
        ],
      }),
    );
    const wiki = screen.getByText("Billing wiki").closest("li") as HTMLElement;
    expect(within(wiki).getByText("https://wiki.example.com/billing")).toBeInTheDocument();
    expect(within(wiki).getByText("Read, not verified")).toBeInTheDocument();
    const portal = screen.getByText("Vendor portal").closest("li") as HTMLElement;
    expect(within(portal).getByText("No access, not verified")).toBeInTheDocument();
    // The stage holds no link: the correction's input, a report, is one of its own.
    expect(stageRow("read-the-report").querySelector("a")).toBeNull();
    expect(screen.getByText("document:kb://draft")).toBeInTheDocument();
  });

  // Fails if Cancel is offered where the server's `actions` does not name it, the reason it
  // is unavailable is missing, or a closed correction's plan gets a Cancel that rejects it.
  it("offers cancel only when the server allows it", async () => {
    await open(correction());
    const offered = screen.getByRole("button", { name: "Cancel correction…" });
    expect(offered).not.toHaveAttribute("aria-disabled");
    cleanup();

    await open(correction({ state: "cancelled", actions: [], action_reasons: { cancel: "state", apply: "state" } }));
    const final = screen.getByRole("button", { name: "Cancel correction…" });
    expect(final).toHaveAttribute("aria-disabled", "true");
    expect(final).toHaveAccessibleDescription("This correction is already final.");
    cleanup();

    await open(correction({ actions: [], action_reasons: { cancel: "role" } }));
    expect(screen.getByRole("button", { name: "Cancel correction…" })).toHaveAccessibleDescription(
      "Only its opener or an admin of this namespace can cancel.",
    );
    cleanup();

    // A closed correction whose plan waits: the server offers `cancel`, which rejects the plan.
    await open(
      correction({
        state: "closed",
        result: "awaiting_review",
        plan_state: "partly_applied",
        plan_items: 3,
        applied_items: 1,
        actions: ["cancel", "apply"],
        action_reasons: {},
      }),
    );
    expect(screen.queryByRole("button", { name: /Cancel/ })).toBeNull();
    // The plan's state and count.
    expect(screen.getByText("Partly published, 1 of 3 published")).toBeInTheDocument();
  });

  // Fails if a Cancel pressed on a correction that closed with a plan since the page read it
  // sends the cancel, which the server would store as the plan's rejection.
  it("sends no cancel for a correction that closed since it was read", async () => {
    const closed = correction({
      state: "closed",
      result: "awaiting_review",
      plan_state: "awaiting_review",
      plan_items: 2,
      actions: ["cancel", "apply"],
      action_reasons: {},
    });
    const fetchMock = stubFetch(
      json({ found: true, correction: correction() }),
      json({ found: true, correction: closed }),
      json({ found: true, correction: closed }),
    );
    render(<CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Cancel correction…" }));
    const dialog = await screen.findByRole("dialog", { name: "Cancel this correction" });
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Reason" }), "the host stopped");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel correction" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // The correction as it is now, with no Cancel, which would reject its plan.
    expect(await screen.findByText("Awaiting review, 0 of 2 published")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Cancel/ })).toBeNull();
    expect(fetchMock.mock.calls.map(([url]) => String(url).split("/v1/")[1])).toEqual([
      "knowledge.corrections.get",
      "knowledge.corrections.get",
      "knowledge.corrections.get",
    ]);
  });

  // Fails if a failed read before the write is worded as a write that may have been saved,
  // or the cancel is sent after it.
  it("words a failed read before the cancel as a read", async () => {
    const fetchMock = stubFetch(
      json({ found: true, correction: correction() }),
      json({ detail: { code: "INTERNAL_ERROR", message: "boom" } }, 500),
    );
    render(<CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />);
    await userEvent.click(await screen.findByRole("button", { name: "Cancel correction…" }));
    const dialog = await screen.findByRole("dialog", { name: "Cancel this correction" });
    const field = within(dialog).getByRole("textbox", { name: "Reason" });
    await userEvent.type(field, "the host stopped");
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel correction" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Loom hit an internal error");
    expect(alert).not.toHaveTextContent("It may have been saved");
    expect(field).toHaveValue("the host stopped");
    expect(fetchMock.mock.calls.map(([url]) => String(url).split("/v1/")[1])).toEqual([
      "knowledge.corrections.get",
      "knowledge.corrections.get",
    ]);
  });

  // Fails if a 400 on the read, which is never about the id, reads as a missing correction
  // with no error and no Retry.
  it("shows a 400 on the read as a failed read with retry", async () => {
    stubFetch(json({ detail: { code: "VALIDATION_FAILED", message: "Body is not valid JSON" } }, 400));
    render(<CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />);
    expect(await screen.findByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Body is not valid JSON");
    expect(
      screen.queryByText("This correction is not available: it does not exist, or you cannot read it."),
    ).toBeNull();
  });

  // Fails if an address that names a correction, opened on a server that does not serve
  // the read, shows an error with a Retry that cannot succeed where the list says the
  // page is not available.
  it("says corrections are not available on a server without the read", async () => {
    stubFetch(json({ detail: "Not Found" }, 404));
    render(<CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />);
    expect(await screen.findByText("Corrections are not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if a correction that does not exist, one the caller may not read and an id the
  // server does not take as one differ, or any of them shows a Retry or an error.
  it("says one thing for a missing and an unreadable correction", async () => {
    stubFetch(
      json({ found: false }),
      json({ found: false, correction: null }),
      // A cut or mistyped id is refused before the read.
      json(
        { detail: [{ type: "string_pattern_mismatch", loc: ["correction_id"], msg: "String should match pattern" }] },
        422,
      ),
    );
    for (const _ of [0, 1, 2]) {
      render(<CorrectionDetail org="acme" namespace="team" correctionId={ID} onBack={() => {}} onChanged={() => {}} />);
      expect(
        await screen.findByText("This correction is not available: it does not exist, or you cannot read it."),
      ).toBeVisible();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
      expect(screen.getByRole("button", { name: "Back to corrections" })).toBeInTheDocument();
      cleanup();
    }
  });

  // Fails if a reason, a stage name, a label, an address or a reference is drawn as markup,
  // or a reference's id reaches its link's address unencoded.
  it("renders markup in a reason as text", async () => {
    const markup = '<img src=x onerror="alert(1)"><b>bold</b>';
    const { container } = await open(
      correction({
        interrupted: true,
        reason: markup,
        inputs: [{ ref: `report:${markup}`, kind: "report", revision_text: "1", changed_since: false }],
        stages: [
          stage({
            outcome: "failed",
            reason: markup,
            external: [{ label: `wiki ${markup}`, address: `https://example.com/${markup}`, state: "unavailable" }],
            outputs: [`document:${markup}`],
          }),
        ],
      }),
    );
    // The correction's own reason and the stage's.
    expect(screen.getAllByText(markup)).toHaveLength(2);
    expect(fact("Reason")).toHaveTextContent(markup);
    expect(screen.getByText(`wiki ${markup}`)).toBeInTheDocument();
    // A report with no name to hand: the head of its id.
    const named = `Report ${markup.slice(0, 12)}`;
    expect(screen.getByText(named)).toBeInTheDocument();
    expect(screen.getByText(`https://example.com/${markup}`)).toBeInTheDocument();
    expect(screen.getByText(`document:${markup}`)).toBeInTheDocument();
    expect(container.querySelector("img, b")).toBeNull();
    // The one link is the report reference's, and its address holds the id as a query value.
    const link = screen.getByRole("link", { name: named });
    expect([...container.querySelectorAll("a")]).toEqual([link]);
    expect(new URL(link.getAttribute("href") ?? "", window.location.origin).searchParams.get("report")).toBe(markup);
    // The idle limit the correction was opened with.
    expect(screen.getByText("Interrupted: no write for longer than its idle limit of 1 hour.")).toBeInTheDocument();
  });
});
