// The schema check panel of a document's preview and of the memory drawer: what it reads,
// how it words the server's state, reason and findings, and when Run check is offered.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { submitReport } from "../api/reports";
import {
  getSchemaCheck,
  runSchemaCheck,
  type SchemaCheckItem,
  type SchemaCheckRead,
  type SchemaCheckResult,
} from "../api/schemaChecks";
import { ApiError } from "../lib/errors";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { FINDING_LABEL, REASON_LABEL, STATE_LABEL } from "../lib/schemaChecks";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { generatedOpsText } from "../test/opNames";
import { SchemaCheckPanel } from "./SchemaCheckPanel";

vi.mock("../api/schemaChecks", () => ({ getSchemaCheck: vi.fn(), runSchemaCheck: vi.fn() }));
// The report dialog as it is, with its one write kept for the test.
vi.mock("../api/reports", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/reports")>()),
  submitReport: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => []),
}));

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const identity = { org: "acme", namespace: "team", agent: "loom-ui" };
const PLACE = { org: "acme", namespace: "team" };
const TARGET = { kind: "document", uri: "recipes/revenue.md" } as const;
const SHA = "a".repeat(64);
const READ = { sha: SHA, write: { kind: "document", docId: "d-1", revision: 3 } } as const;

/** The signed-in person's role on the namespace the panel reads. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({ identity, whoami: person, myNamespaces: [member(role)] });
  });
}

const item = (state: string, over: Partial<SchemaCheckItem> = {}): SchemaCheckItem => ({
  target_kind: "document",
  target_key: TARGET.uri,
  agent: "-",
  source: "warehouse",
  objects: [{ database: "sales", table: "orders", column: "amount", type: "Float" }],
  definition_id: "def-1",
  defined_by: "human:ana@example.com",
  defined_at: "2026-03-01T10:00:00Z",
  of_current_content: true,
  state,
  ...over,
});

const result = (id: string, over: Partial<SchemaCheckResult> = {}): SchemaCheckResult => ({
  result_id: id,
  outcome: "passed",
  reason: null,
  checked_at: "2026-03-02T10:00:00Z",
  checked_by: "human:ana@example.com",
  of_current_content: true,
  of_current_definition: true,
  ok_count: 3,
  findings: [],
  ...over,
});

/** The answer of a run: its item names the result it stored, as the server's does. */
const ran = (state: string, stored: SchemaCheckResult) => ({
  item: item(state, { last_result: { result_id: stored.result_id } }),
  result: stored,
});

/** A read whose item names its newest result, as the server's does. */
const found = (state: string, results: SchemaCheckResult[], over: Partial<SchemaCheckRead> = {}): SchemaCheckRead => ({
  found: true,
  item: item(state, { last_result: results[0] ? { result_id: results[0].result_id } : null }),
  results,
  next_before: null,
  ...over,
});

const DRIFT = result("r-2", {
  outcome: "drift",
  ok_count: 2,
  findings: [
    { database: "sales", table: "orders", column: "amount", finding: "column_missing", expected: "Float" },
    {
      database: "sales",
      table: "orders",
      column: "placed_at",
      finding: "type_changed",
      expected: "DateTime",
      live_type: "String",
    },
    { database: "sales", table: "refunds", column: "id", finding: "table_missing" },
    { database: "hr", table: "people", column: "name", finding: "not_granted" },
  ],
});

const refusal = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code, message, detail: { code, message, ...detail } });

function show(read: { sha: string | null; write: (typeof READ)["write"] } = READ) {
  return render(<SchemaCheckPanel place={PLACE} target={TARGET} read={read} />);
}

const runButton = () => screen.getByRole("button", { name: "Run check" });
const NEEDS_WRITER = "Needs writer on team. An admin of it can grant that.";

describe("the schema check panel", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    vi.mocked(getSchemaCheck).mockResolvedValue(found("passed", [result("r-1")]));
    seed("writer");
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  // Fails when the server gains a state, a reason or a finding the panel shows as a raw code.
  it("every state, reason and finding the server sends has one label", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    const values = (type: string, field: string) => {
      const line = new RegExp(`export interface ${type} \\{[^}]*?\\n  ${field}\\??: ([^;]+);`).exec(text);
      return [...(line?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    };
    expect(Object.keys(STATE_LABEL).sort()).toEqual(values("SchemaCheckItem", "state").sort());
    expect(Object.keys(REASON_LABEL).sort()).toEqual(values("SchemaCheckResult", "reason").sort());
    expect(Object.keys(FINDING_LABEL).sort()).toEqual(values("SchemaCheckFinding", "finding").sort());
    expect(values("SchemaCheckItem", "state").length).toBeGreaterThan(0);
    // A result's outcome is worded by the state of the same name.
    for (const outcome of values("SchemaCheckResult", "outcome")) expect(STATE_LABEL[outcome]).toBeTruthy();
    for (const table of [STATE_LABEL, REASON_LABEL, FINDING_LABEL])
      expect(new Set(Object.values(table)).size).toBe(Object.keys(table).length);
  });

  // Fails when a drift is shown as a state alone, or the objects that held are not counted.
  it("names each object that is not as declared and counts the rest", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(found("drift", [DRIFT]));
    const { container } = show();
    expect(await screen.findByText("Drift")).toBeVisible();
    expect(getSchemaCheck).toHaveBeenCalledWith(PLACE, TARGET, { signal: expect.any(AbortSignal) });
    expect(screen.getByText("Source: warehouse")).toBeVisible();
    const lines = within(screen.getByRole("list", { name: "What was found" }))
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(lines).toEqual([
      "sales.orders.amount: the column is missing",
      "sales.orders.placed_at: the type changed (declared DateTime, found String)",
      "sales.refunds.id: the table is missing",
      "hr.people.name: the source's credential may not read it",
    ]);
    expect(screen.getByText("2 other objects are as declared.")).toBeVisible();
    expect(screen.getByText(/^Checked/)).toHaveTextContent("by ana@example.com");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a run that could not judge reads as a failure of the content, or hides why.
  it("shows could not check with its reason", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("unable", [result("r-3", { outcome: "unable", reason: "timeout", ok_count: 0, checked_by: "<erased>" })]),
    );
    show();
    expect(await screen.findByText("Could not check: the source did not answer in time")).toBeVisible();
    expect(screen.getByText(/^Checked/)).toHaveTextContent("by a removed account");
    expect(screen.queryByText(/as declared/)).toBeNull();
  });

  it("counts every object of a check that passed, and words a state without a result", async () => {
    const { unmount } = show();
    expect(await screen.findByText("Passed")).toBeVisible();
    expect(screen.getByText("All 3 objects are as declared.")).toBeVisible();
    unmount();
    vi.mocked(getSchemaCheck).mockResolvedValue(found("never_run", []));
    show();
    expect(await screen.findByText("Never run")).toBeVisible();
    expect(screen.getByText("This check has not run on the current content.")).toBeVisible();
    expect(screen.queryByText(/^Checked/)).toBeNull();
  });

  // Fails when the control is hidden from a viewer, or a viewer's click reaches the server.
  it("a viewer sees Run check unavailable with the writer role named", async () => {
    seed("viewer");
    show();
    await screen.findByText("Passed");
    expect(runButton()).toHaveAttribute("aria-disabled", "true");
    expect(runButton()).toHaveAccessibleDescription(NEEDS_WRITER);
    fireEvent.click(runButton());
    expect(runSchemaCheck).not.toHaveBeenCalled();
  });

  // Fails when the panel reads before the caller's role is known.
  it("an unknown role reads nothing and says why", async () => {
    act(() => {
      useStore.setState({ identity, whoami: person, myNamespaces: null });
    });
    show();
    expect(await screen.findByText("Your role on this namespace is still loading.")).toBeVisible();
    expect(getSchemaCheck).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Run check" })).toBeNull();
  });

  // Fails when a result of other content, or of a replaced definition, reads as current.
  it("marks a result of earlier content and one of an earlier definition", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("passed", [
        result("r-9"),
        result("r-8", { of_current_definition: false, outcome: "drift", findings: DRIFT.findings, ok_count: 0 }),
        result("r-7", {
          of_current_content: false,
          of_current_definition: false,
          outcome: "unable",
          reason: "access_refused",
        }),
      ]),
    );
    show();
    await screen.findByText("Passed");
    const toggle = screen.getByRole("button", { name: "History" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    const rows = within(screen.getByRole("list", { name: "Earlier results" })).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Drift");
    expect(rows[0]).toHaveTextContent("of an earlier definition");
    expect(rows[0]).not.toHaveTextContent("of earlier content");
    expect(rows[1]).toHaveTextContent("Could not check: access refused");
    expect(rows[1]).toHaveTextContent("of earlier content");
    expect(rows[1]).toHaveTextContent("of an earlier definition");
    // A row's findings open on request.
    expect(within(rows[0]).queryByText(/the table is missing/)).toBeNull();
    fireEvent.click(within(rows[0]).getByRole("button", { name: "What was found" }));
    expect(within(rows[0]).getByText(/the table is missing/)).toBeVisible();
    expect(within(rows[1]).queryByRole("button", { name: "What was found" })).toBeNull();
  });

  it("an empty history says so", async () => {
    show();
    await screen.findByText("Passed");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    expect(screen.getByText("No earlier result.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
  });

  // Fails when a server without the op reads as a target without a check.
  it("the line for no check and the line for a server without the op differ", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue({ found: false, item: null, results: [], next_before: null });
    const { unmount } = show();
    expect(await screen.findByText("No schema check is attached.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Run check" })).toBeNull();
    unmount();
    vi.mocked(getSchemaCheck).mockRejectedValue(refusal(404, "", "Not Found"));
    show();
    expect(await screen.findByText("This server does not serve schema checks.")).toBeVisible();
    expect(screen.queryByText("No schema check is attached.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  // Fails when a failed read is shown as no check, or Retry reads nothing.
  it("a failed read shows Retry and reads again", async () => {
    vi.mocked(getSchemaCheck).mockRejectedValueOnce(
      refusal(404, "RESOURCE_NOT_FOUND", "namespace team is not registered"),
    );
    show();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load schema check");
    expect(alert).toHaveTextContent("namespace team is not registered");
    expect(screen.queryByText("No schema check is attached.")).toBeNull();
    expect(screen.queryByText("This server does not serve schema checks.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Passed")).toBeVisible();
    expect(getSchemaCheck).toHaveBeenCalledTimes(2);
  });

  // Fails when a 409 shows the server's code, or leaves the state the run was refused for.
  it("a 409 names the admin's step and reads the check again", async () => {
    show();
    await screen.findByText("Passed");
    vi.mocked(runSchemaCheck).mockRejectedValue(
      refusal(
        409,
        "PRECONDITION_FAILED",
        "the check is attached to earlier content; a namespace admin attaches it to the current content",
      ),
    );
    vi.mocked(getSchemaCheck).mockResolvedValue(found("out_of_date", [result("r-1", { of_current_content: false })]));
    fireEvent.click(runButton());
    // The line is the server's sentence, before and after the read that follows the refusal.
    const line = /the check is attached to earlier content; a namespace admin attaches it to the current content/i;
    expect(await screen.findByText(line)).toBeVisible();
    expect(await screen.findByText("Attached to earlier content")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent(line);
    expect(screen.queryByText(/^This check is attached to earlier content\. A namespace admin/)).toBeNull();
    expect(runSchemaCheck).toHaveBeenCalledWith(PLACE, TARGET);
    expect(getSchemaCheck).toHaveBeenCalledTimes(2);
  });

  it("a refused run shows the server's words and reads the check again", async () => {
    show();
    await screen.findByText("Passed");
    vi.mocked(runSchemaCheck).mockRejectedValue(
      refusal(422, "VALIDATION_FAILED", "no schema check is attached to this target"),
    );
    vi.mocked(getSchemaCheck).mockResolvedValue({ found: false, item: null, results: [], next_before: null });
    fireEvent.click(runButton());
    expect(await screen.findByText("No schema check is attached.")).toBeVisible();
    expect(screen.getByText(/no schema check is attached to this target/i)).toBeVisible();
    expect(getSchemaCheck).toHaveBeenCalledTimes(2);
  });

  // Fails when the dashboard sends a run the server refuses for every caller.
  it("a check attached to earlier content offers no run", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(found("out_of_date", [result("r-1", { of_current_content: false })]));
    show();
    expect(await screen.findByText("Attached to earlier content")).toBeVisible();
    expect(screen.getByText(/It does not run until a namespace admin attaches it/)).toBeVisible();
    expect(runButton()).toHaveAttribute("aria-disabled", "true");
    expect(runButton()).toHaveAccessibleDescription(
      "Attached to earlier content. A namespace admin attaches it to the current content first.",
    );
    fireEvent.click(runButton());
    expect(runSchemaCheck).not.toHaveBeenCalled();
    // The result of the earlier content is history, not the state's judgement.
    expect(screen.queryByText(/^Checked/)).toBeNull();
  });

  it("a check whose target is missing offers no run", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(found("missing", []));
    show();
    expect(await screen.findByText("Target missing")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Run check" })).toBeNull();
  });

  // Fails when older results are read from the start again, or replace the page shown.
  it("load older sends next_before and appends", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("passed", [result("r-9"), result("r-8", { outcome: "drift" })], { next_before: "2026-03-01T09:00:00Z" }),
    );
    show();
    await screen.findByText("Passed");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("passed", [result("r-7", { outcome: "unable", reason: "source_removed" })]),
    );
    // A press, so the button holds the focus as it does for a keyboard user.
    await userEvent.setup().click(screen.getByRole("button", { name: "Load older" }));
    await screen.findByText("Could not check: the source's registration was removed");
    expect(getSchemaCheck).toHaveBeenLastCalledWith(PLACE, TARGET, { before: "2026-03-01T09:00:00Z", limit: 20 });
    const rows = within(screen.getByRole("list", { name: "Earlier results" })).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Drift");
    expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
    // The last page removed the button that held the focus: the section's heading takes it.
    expect(screen.getByRole("button", { name: "History" })).toHaveFocus();
  });

  // Fails when a name or a type from the source is parsed as markup.
  it("prints a live type holding markup as text", async () => {
    const markup = '<img src=x onerror="alert(1)">';
    const drift = result("r-5", {
      outcome: "drift",
      ok_count: 0,
      findings: [
        {
          database: "sales",
          table: "<b>orders</b>",
          column: "amount",
          finding: "type_changed",
          expected: "Float",
          live_type: markup,
        },
      ],
    });
    vi.mocked(getSchemaCheck).mockResolvedValue({
      ...found("drift", [drift]),
      item: item("drift", {
        last_result: { result_id: "r-5" },
        objects: [{ database: "sales", table: "<b>orders</b>", column: "amount", type: markup }],
      }),
    });
    const { container } = show();
    const list = await screen.findByRole("list", { name: "What was found" });
    expect(list).toHaveTextContent(`sales.<b>orders</b>.amount: the type changed (declared Float, found ${markup})`);
    // A declared column and its type are the source's text too.
    fireEvent.click(screen.getByRole("button", { name: "1 column" }));
    expect(screen.getByRole("list", { name: "Declared columns" })).toHaveTextContent(
      `sales.<b>orders</b>.amount: ${markup}`,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
  });

  it("reads the check again when the content read changes", async () => {
    const { rerender } = show();
    await screen.findByText("Passed");
    expect(getSchemaCheck).toHaveBeenCalledTimes(1);
    rerender(<SchemaCheckPanel place={PLACE} target={{ ...TARGET }} read={{ ...READ }} />);
    expect(getSchemaCheck).toHaveBeenCalledTimes(1);
    vi.mocked(getSchemaCheck).mockResolvedValue(found("out_of_date", []));
    rerender(<SchemaCheckPanel place={PLACE} target={TARGET} read={{ ...READ, sha: "b".repeat(64) }} />);
    expect(await screen.findByText("Attached to earlier content")).toBeVisible();
    expect(getSchemaCheck).toHaveBeenCalledTimes(2);
  });

  // Fails when a 409 for a target with no content to check is worded as earlier content.
  it("a 409 for a missing target shows the server's remedy, not the earlier-content line", async () => {
    show();
    await screen.findByText("Passed");
    vi.mocked(runSchemaCheck).mockRejectedValue(
      refusal(
        409,
        "PRECONDITION_FAILED",
        "the checked item has no content to check; a namespace admin detaches the check or restores the item",
      ),
    );
    vi.mocked(getSchemaCheck).mockResolvedValue(found("missing", []));
    fireEvent.click(runButton());
    expect(await screen.findByText("Target missing")).toBeVisible();
    expect(screen.getByText(/a namespace admin detaches the check or restores the item/)).toBeVisible();
    expect(screen.queryByText(/This check is attached to earlier content/)).toBeNull();
  });

  // Fails when a read that began before a run answers after it and puts the older list back.
  it("a read that answers after a run does not undo the run", async () => {
    let late: (read: SchemaCheckRead) => void = () => {};
    vi.mocked(getSchemaCheck)
      .mockReset()
      .mockResolvedValueOnce(found("never_run", []))
      .mockReturnValueOnce(new Promise((resolve) => (late = resolve)))
      .mockResolvedValue(found("passed", [result("r-1")]));
    const { rerender } = show();
    await screen.findByText("Never run");
    // The content on screen changes: the second read is out while the run is sent.
    rerender(<SchemaCheckPanel place={PLACE} target={TARGET} read={{ ...READ, sha: "b".repeat(64) }} />);
    await waitFor(() => expect(getSchemaCheck).toHaveBeenCalledTimes(2));
    vi.mocked(runSchemaCheck).mockResolvedValue(ran("passed", result("r-1")));
    await act(async () => {
      fireEvent.click(runButton());
    });
    expect(screen.getByText("Passed")).toBeVisible();
    await act(async () => {
      late(found("never_run", []));
    });
    // The run is followed by a read of its own, and the earlier read's answer is dropped.
    await waitFor(() => expect(getSchemaCheck).toHaveBeenCalledTimes(3));
    expect(screen.getByText("Passed")).toBeVisible();
    expect(screen.queryByText("Never run")).toBeNull();
    expect(screen.getAllByText(/^Checked/)).toHaveLength(1);
  });

  // Fails when a run that answers where no list is shown leaves its result alone, with no
  // earlier result beside it.
  it("a run that answers after the list failed to load reads the list again", async () => {
    let answer: (run: ReturnType<typeof ran>) => void = () => {};
    vi.mocked(getSchemaCheck)
      .mockReset()
      .mockResolvedValueOnce(found("passed", [result("r-9")]))
      .mockRejectedValueOnce(refusal(500, "INTERNAL", "the read failed"))
      .mockResolvedValue(
        found("drift", [result("r-10", { outcome: "drift" }), result("r-9")], { next_before: "2026-03-02T09:00:00Z" }),
      );
    vi.mocked(runSchemaCheck).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const { rerender } = show();
    await screen.findByText("Passed");
    fireEvent.click(runButton());
    // The content on screen changes while the run is out, and its read fails.
    rerender(<SchemaCheckPanel place={PLACE} target={TARGET} read={{ ...READ, sha: "b".repeat(64) }} />);
    await screen.findByRole("button", { name: "Retry" });
    await act(async () => {
      answer(ran("drift", result("r-10", { outcome: "drift" })));
    });
    await waitFor(() => expect(getSchemaCheck).toHaveBeenCalledTimes(3));
    fireEvent.click(await screen.findByRole("button", { name: "History" }));
    const rows = within(screen.getByRole("list", { name: "Earlier results" })).getAllByRole("listitem");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("Passed");
    expect(screen.getByRole("button", { name: "Load older" })).toBeVisible();
  });

  // Fails when a page of older results is appended to a list that was read again meanwhile.
  it("an older page asked from a list that was read again is dropped", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("passed", [result("r-9"), result("r-8", { outcome: "drift" })], { next_before: "2026-03-01T09:00:00Z" }),
    );
    const { rerender } = show();
    await screen.findByText("Passed");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    let older: (read: SchemaCheckRead) => void = () => {};
    vi.mocked(getSchemaCheck).mockReturnValueOnce(new Promise((resolve) => (older = resolve)));
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("drift", [result("r-10", { outcome: "drift" }), result("r-9")], { next_before: "2026-03-02T09:00:00Z" }),
    );
    rerender(<SchemaCheckPanel place={PLACE} target={TARGET} read={{ ...READ, sha: "b".repeat(64) }} />);
    await waitFor(() => expect(getSchemaCheck).toHaveBeenCalledTimes(3));
    await act(async () => {
      older(found("passed", [result("r-1", { outcome: "unable", reason: "timeout" })]));
    });
    const rows = within(screen.getByRole("list", { name: "Earlier results" })).getAllByRole("listitem");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("Passed");
    expect(screen.queryByText(/the source did not answer in time/)).toBeNull();
    // The list read again keeps its own next page.
    const more = screen.getByRole("button", { name: "Load older" });
    expect(more).not.toHaveAttribute("aria-busy");
    vi.mocked(getSchemaCheck).mockResolvedValue(found("drift", [result("r-8", { outcome: "drift" })]));
    fireEvent.click(more);
    await waitFor(() =>
      expect(getSchemaCheck).toHaveBeenLastCalledWith(PLACE, TARGET, { before: "2026-03-02T09:00:00Z", limit: 20 }),
    );
  });

  // Fails when a page of older results that fails after its list was read again shows its
  // failure on the list that replaced it, or changes whether that list's Load older waits.
  it("an older page that fails after its list was read again leaves the new list as it is", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("passed", [result("r-9"), result("r-8", { outcome: "drift" })], { next_before: "2026-03-01T09:00:00Z" }),
    );
    const { rerender } = show();
    await screen.findByText("Passed");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    let fail: (error: unknown) => void = () => {};
    vi.mocked(getSchemaCheck).mockReturnValueOnce(new Promise((_resolve, reject) => (fail = reject)));
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("drift", [result("r-10", { outcome: "drift" }), result("r-9")], { next_before: "2026-03-02T09:00:00Z" }),
    );
    rerender(<SchemaCheckPanel place={PLACE} target={TARGET} read={{ ...READ, sha: "b".repeat(64) }} />);
    await waitFor(() => expect(getSchemaCheck).toHaveBeenCalledTimes(3));
    const earlier = () => within(screen.getByRole("list", { name: "Earlier results" })).getAllByRole("listitem");
    await waitFor(() => expect(earlier()[0]).toHaveTextContent("Passed"));
    // The earlier list's request is still out: the new list's button does not wait for it.
    expect(screen.getByRole("button", { name: "Load older" })).not.toHaveAttribute("aria-busy");
    // The new list asks for its own older page, which stays out.
    vi.mocked(getSchemaCheck).mockReturnValueOnce(new Promise(() => {}));
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    await waitFor(() => expect(getSchemaCheck).toHaveBeenCalledTimes(4));
    await act(async () => {
      fail(refusal(500, "INTERNAL", "the read failed"));
    });
    expect(screen.queryByText(/Couldn't load older results/)).toBeNull();
    // The new list's own page is still out: its button waits and a press sends nothing more.
    const more = screen.getByRole("button", { name: "Load older" });
    expect(more).toHaveAttribute("aria-busy", "true");
    fireEvent.click(more);
    expect(getSchemaCheck).toHaveBeenCalledTimes(4);
    expect(earlier()).toHaveLength(1);
  });

  // Fails when a result that a read and a run both answered is listed twice.
  it("a run's result that the panel already holds is shown once", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(found("passed", [result("r-2"), result("r-1", { outcome: "drift" })]));
    show();
    await screen.findByText("Passed");
    vi.mocked(runSchemaCheck).mockResolvedValue(ran("passed", result("r-2")));
    await act(async () => {
      fireEvent.click(runButton());
    });
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const rows = within(screen.getByRole("list", { name: "Earlier results" })).getAllByRole("listitem");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("Drift");
  });

  // Fails when the result beside the state is the first one served and not the one the
  // state came from: a build serves no result that holds a finding it does not know.
  it("shows beside the state only the result the server names as the newest", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("drift", [result("r-1", { checked_by: "human:old@example.com" })], {
        item: item("drift", { last_result: { result_id: "r-2" } }),
      }),
    );
    show();
    expect(await screen.findByText("Drift")).toBeVisible();
    expect(screen.queryByText(/^Checked/)).toBeNull();
    expect(screen.queryByText("All 3 objects are as declared.")).toBeNull();
    // The older run is history.
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const rows = within(screen.getByRole("list", { name: "Earlier results" })).getAllByRole("listitem");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("by old@example.com");
  });

  // Fails when the wait and the clock it is counted from are read at two times.
  it("the countdown starts at the seconds the server named when the clock turns meanwhile", async () => {
    show();
    await screen.findByText("Passed");
    vi.mocked(runSchemaCheck).mockRejectedValueOnce(
      refusal(503, "OVERLOADED", "this check ran a moment ago", { retry_after_s: 3 }),
    );
    let at = Date.now();
    const clock = vi.spyOn(Date, "now").mockImplementation(() => (at += 1));
    await act(async () => {
      fireEvent.click(runButton());
    });
    clock.mockRestore();
    expect(runButton()).toHaveAccessibleDescription("Run again in 3 seconds.");
  });

  // Stress: fails when a click during the wait or during a run sends a second run, when the
  // wait never ends, or when the retried run's result is listed twice.
  it("a run that answers a retry and then a result shows one result", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(found("never_run", []));
    show();
    await screen.findByText("Never run");
    vi.useFakeTimers();
    vi.mocked(runSchemaCheck).mockRejectedValueOnce(
      refusal(503, "OVERLOADED", "this check ran a moment ago", { retry_after_s: 3, retryable: true }),
    );
    await act(async () => {
      fireEvent.click(runButton());
    });
    expect(screen.getByText(/this check ran a moment ago/i)).toBeVisible();
    expect(runButton()).toHaveAttribute("aria-disabled", "true");
    expect(runButton()).toHaveAccessibleDescription("Run again in 3 seconds.");
    fireEvent.click(runButton());
    fireEvent.click(runButton());
    expect(runSchemaCheck).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(runButton()).toHaveAccessibleDescription("Run again in 2 seconds.");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(runButton()).not.toHaveAttribute("aria-disabled");
    // The line that said to wait goes when the wait ends.
    expect(screen.queryByText(/this check ran a moment ago/i)).toBeNull();

    let answer: (run: { item: SchemaCheckItem; result: SchemaCheckResult }) => void = () => {};
    vi.mocked(runSchemaCheck).mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    fireEvent.click(runButton());
    // A second click while the run is out sends nothing.
    expect(runButton()).toHaveAttribute("aria-busy", "true");
    fireEvent.click(runButton());
    expect(runSchemaCheck).toHaveBeenCalledTimes(2);
    await act(async () => {
      answer(ran("passed", result("r-1")));
    });
    vi.useRealTimers();
    expect(screen.getByText("Passed")).toBeVisible();
    expect(screen.getByText("All 3 objects are as declared.")).toBeVisible();
    expect(screen.getAllByText(/^Checked/)).toHaveLength(1);
    expect(screen.queryByText(/this check ran a moment ago/i)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    expect(screen.getByText("No earlier result.")).toBeVisible();
    // The run's answer is the result: no read follows it.
    expect(getSchemaCheck).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(runButton()).not.toHaveAttribute("aria-busy"));
  });

  it("waits the Retry-After header's seconds when the body names none, and ten when neither does", async () => {
    show();
    await screen.findByText("Passed");
    vi.mocked(runSchemaCheck).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "OVERLOADED", message: "another run is under way", retryAfter: 1 }),
    );
    await act(async () => {
      fireEvent.click(runButton());
    });
    expect(runButton()).toHaveAccessibleDescription("Run again in 1 second.");
    await waitFor(() => expect(runButton()).not.toHaveAttribute("aria-disabled"));
    vi.mocked(runSchemaCheck).mockRejectedValueOnce(refusal(503, "OVERLOADED", "a rollout is not finished"));
    await act(async () => {
      fireEvent.click(runButton());
    });
    expect(runButton()).toHaveAccessibleDescription("Run again in 10 seconds.");
  });

  /** A read of a check in `state` whose item holds `over`, with its newest result named. */
  const declaring = (state: string, results: SchemaCheckResult[], over: Partial<SchemaCheckItem>): SchemaCheckRead => ({
    ...found(state, results),
    item: item(state, { last_result: results[0] ? { result_id: results[0].result_id } : null, ...over }),
  });
  /** What stands beside a row's label. */
  const valueOf = (label: string) => screen.getByText(label).nextElementSibling;
  const reportButton = () => screen.queryByRole("button", { name: /^Report this result…/ });
  // A result id as the server serves it.
  const DRIFT_ID = "7d0e1c7a-3b52-4f0e-9a6d-2c8f4b1e5a90";
  const drifted = () => found("drift", [result(DRIFT_ID, { outcome: "drift", ok_count: 2, findings: DRIFT.findings })]);

  // Fails when the declared columns or the attacher are kept from a role that reads the
  // check, when the list is open at rest, or when a column with no type prints one.
  it("shows a viewer what the check declares and who attached it", async () => {
    seed("viewer");
    vi.mocked(getSchemaCheck).mockResolvedValue(
      declaring("passed", [result("r-1")], {
        objects: [
          { database: "sales", table: "orders", column: "amount", type: "Float" },
          { database: "sales", table: "orders", column: "id", type: "" },
        ],
      }),
    );
    const { container } = show();
    const toggle = await screen.findByRole("button", { name: "2 columns" });
    expect(valueOf("Declares")).toContainElement(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("list", { name: "Declared columns" })).toBeNull();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const lines = within(screen.getByRole("list", { name: "Declared columns" }))
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(lines).toEqual(["sales.orders.amount: Float", "sales.orders.id"]);
    expect(valueOf("Attached by")).toHaveTextContent("ana@example.com");
    expect(valueOf("Attached")?.querySelector("time")).toHaveAttribute("datetime", "2026-03-01T10:00:00.000Z");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a field the answer lacks is drawn as an empty row or a made-up value.
  it("draws no row for a field the answer lacks", async () => {
    for (const definedBy of ["", "-"]) {
      vi.mocked(getSchemaCheck).mockResolvedValue(
        declaring("passed", [result("r-1")], { objects: [], defined_by: definedBy, defined_at: "" }),
      );
      const { container, unmount } = show();
      await screen.findByText("Passed");
      for (const label of ["Declares", "Attached by", "Attached"]) expect(screen.queryByText(label)).toBeNull();
      expect(container.querySelector("dl")).toBeNull();
      unmount();
    }
  });

  it("an erased attacher reads as a removed account", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(declaring("passed", [result("r-1")], { defined_by: "<erased>" }));
    show();
    await screen.findByText("Passed");
    expect(valueOf("Attached by")).toHaveTextContent("a removed account");
  });

  it("one column reads '1 column'", async () => {
    show();
    expect(await screen.findByRole("button", { name: "1 column" })).toBeVisible();
  });

  // Fails when the rows or the report control are drawn before Run check: the section
  // hands the focus to its first button after a changed check.
  it("Run check stays the section's first button", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(drifted());
    const { container } = show();
    await screen.findByText("Drift");
    expect(screen.getByRole("button", { name: "1 column" })).toBeVisible();
    expect(reportButton()).toBeVisible();
    expect(container.querySelector("button")).toBe(runButton());
  });

  // Fails when the report names another item or write than the host read, cites another
  // result than the newest, or sends a reference the dialog did not say it cites.
  it("offers Report this result on a drift and cites the result", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(drifted());
    vi.mocked(submitReport).mockResolvedValue({ report_id: "rep-1", state: "open", version: 1 });
    const user = userEvent.setup();
    show();
    await screen.findByText("Drift");
    await user.click(screen.getByRole("button", { name: "Report this result…: recipes/revenue.md" }));
    const dialog = await screen.findByRole("dialog", { name: "Report a problem · recipes/revenue.md" });
    expect(within(dialog).getByText("This report cites the schema check result on screen.")).toBeVisible();
    await user.click(within(dialog).getByRole("radio", { name: "Incorrect" }));
    await user.click(within(dialog).getByLabelText("What is wrong (required)"));
    await user.paste("The amount column is gone.");
    await user.click(within(dialog).getByRole("button", { name: "File report" }));
    expect(await within(dialog).findByText("Problem report filed")).toBeVisible();
    expect(submitReport).toHaveBeenCalledTimes(1);
    expect(submitReport).toHaveBeenCalledWith(
      PLACE,
      {
        target_kind: "document",
        target_key: TARGET.uri,
        target_doc_id: "d-1",
        target_version: 3,
        kind: "incorrect",
        problem: "The amount column is gone.",
        evidence: [`schema_check:${DRIFT_ID}`],
      },
      { idempotencyKey: expect.any(String) },
    );
  });

  // Fails when a run that could not judge, or a state with no judgement of the content on
  // screen, offers a report of its result.
  it.each([
    ["passed", [result("r-1")]],
    ["unable", [result("r-1", { outcome: "unable", reason: "timeout", ok_count: 0 })]],
    ["never_run", []],
    ["out_of_date", [result("r-1", { outcome: "drift", findings: DRIFT.findings, of_current_content: false })]],
    ["missing", []],
  ] as const)("offers no report for a result that is not a drift: %s", async (state, results) => {
    vi.mocked(getSchemaCheck).mockResolvedValue(found(state, [...results]));
    show();
    await screen.findByRole("button", { name: "History" });
    expect(reportButton()).toBeNull();
  });

  // Fails when an earlier drift, which may be of earlier content, offers a report.
  it("offers no report on a History row", async () => {
    vi.mocked(getSchemaCheck).mockResolvedValue(
      found("passed", [result("r-9"), result("r-8", { outcome: "drift", findings: DRIFT.findings, ok_count: 0 })]),
    );
    show();
    fireEvent.click(await screen.findByRole("button", { name: "History" }));
    expect(within(screen.getByRole("list", { name: "Earlier results" })).getByText("Drift")).toBeVisible();
    expect(reportButton()).toBeNull();
  });

  // Fails when the control is hidden from a viewer, or a viewer's press opens the dialog.
  it("a viewer sees Report this result unavailable with the writer role named", async () => {
    seed("viewer");
    vi.mocked(getSchemaCheck).mockResolvedValue(drifted());
    show();
    await screen.findByText("Drift");
    const button = screen.getByRole("button", { name: /^Report this result…/ });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(NEEDS_WRITER);
    fireEvent.click(button);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(submitReport).not.toHaveBeenCalled();
  });
});
