// The Review queue's Schema checks tab: what it reads, how it shows the namespace's counts
// and filters by state, what a row opens, and Detach for a check whose target is gone.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import {
  detachSchemaCheck,
  listSchemaChecks,
  type SchemaCheckList,
  type SchemaCheckSummary,
} from "../../api/schemaChecks";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { checkSectionOpen, keepCheckSectionOpen, STATE_LABEL } from "../../lib/schemaChecks";
import { useStore } from "../../lib/state";
import { MORE_SHOWN } from "../../lib/useShowMore";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { generatedOpsText } from "../../test/opNames";
import { SchemaChecksPanel } from "./SchemaChecks";

vi.mock("../../api/schemaChecks", () => ({ listSchemaChecks: vi.fn(), detachSchemaCheck: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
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
const SCOPE = { org: "acme", namespace: "team" };
const TAB = "/admin/review_queue?tab=schema_checks";
const NEEDS_ADMIN = "Needs admin on team. An admin of it can grant that.";
const CHIP_ORDER = ["drift", "unable", "out_of_date", "missing", "never_run", "passed"];

const inspect = vi.fn();
const openDocument = vi.fn();

/** The signed-in person's role on the namespace the panel reads; none while it loads. */
function seed(role?: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity,
      whoami: person,
      myNamespaces: role ? [member(role)] : null,
      inspectedMemoryKey: null,
      inspect,
      openDocument,
    });
  });
}

const check = (key: string, state: string, over: Partial<SchemaCheckSummary> = {}): SchemaCheckSummary => ({
  target_kind: "memory",
  target_key: key,
  agent: "-",
  source: "warehouse",
  state,
  last_result: null,
  ...over,
});

const ran = (outcome: string, over: Partial<NonNullable<SchemaCheckSummary["last_result"]>> = {}) => ({
  result_id: `r-${outcome}`,
  outcome,
  reason: null,
  checked_at: "2026-03-02T10:00:00Z",
  of_current_content: true,
  of_current_definition: true,
  ...over,
});

/** A namespace as the server lists it: by target kind, key and agent. */
const ITEMS = [
  check("recipes/revenue.md", "drift", { target_kind: "document", last_result: ran("drift") }),
  check("churn-definition", "unable", { agent: "analyst", last_result: ran("unable", { reason: "timeout" }) }),
  check("old-recipe", "missing", {
    last_result: ran("passed", { of_current_content: false, of_current_definition: false }),
  }),
  check("refund-window", "passed", { last_result: ran("passed") }),
];
const COUNTS = { total: 4, by_state: { drift: 1, unable: 1, missing: 1, passed: 1 } };
const LIST: SchemaCheckList = { items: ITEMS, counts: COUNTS };

const refusal = (status: number, code: string, message: string) =>
  new ApiError({ status, code, message, detail: { code, message } });

const table = () => screen.findByRole("table", { name: "Schema checks" });
const chip = (state: string, n: number) =>
  within(screen.getByRole("group", { name: "State" })).getByRole("button", { name: `${STATE_LABEL[state]}, ${n}` });
const rowOf = (name: string) => must(screen.getByText(name).closest("tr"), `the row of ${name}`);
const detachButton = (key: string) => screen.getByRole("button", { name: `Detach the schema check of ${key}` });
/** The states each read asked for, in the order the reads were made. */
const asked = () => vi.mocked(listSchemaChecks).mock.calls.map(([, opts]) => opts?.states);

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(listSchemaChecks).mockReset();
  vi.mocked(detachSchemaCheck).mockReset();
  vi.mocked(confirmAction).mockClear();
  vi.mocked(toast).mockClear();
  vi.mocked(toastError).mockClear();
  inspect.mockClear();
  openDocument.mockClear();
  vi.mocked(listSchemaChecks).mockResolvedValue(LIST);
  vi.mocked(detachSchemaCheck).mockResolvedValue({ changed: true, item: null });
  keepCheckSectionOpen(false);
  window.history.replaceState(null, "", TAB);
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
  window.history.replaceState(null, "", "/");
});

describe("the Schema checks tab", () => {
  // Fails when a state the server sends has no chip, a chip counts in the browser, or a
  // state the counts leave out shows no number.
  it("the counts line shows every state the server sends", async () => {
    seed("viewer");
    const { container } = render(<SchemaChecksPanel />);
    await table();
    expect(screen.getByText("In this namespace: 4 schema checks")).toBeVisible();
    const chips = within(screen.getByRole("group", { name: "State" })).getAllByRole("button");
    expect(chips.map((c) => c.getAttribute("aria-label"))).toEqual(
      CHIP_ORDER.map(
        (state) => `${STATE_LABEL[state]}, ${COUNTS.by_state[state as keyof typeof COUNTS.by_state] ?? 0}`,
      ),
    );
    // A state the map leaves out reads 0.
    expect(chip("never_run", 0)).toBeVisible();
    expect(chip("out_of_date", 0)).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    const line = /export interface SchemaCheckSummary \{[^}]*?\n {2}state\??: ([^;]+);/.exec(text);
    const served = [...(line?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    expect(served.length).toBeGreaterThan(0);
    expect([...CHIP_ORDER].sort()).toEqual(served.sort());
  });

  // Fails when the filter runs in the browser, is sent as one value, or a reload loses it.
  it("a state filter sends state as a list and is written to the address", async () => {
    seed("viewer");
    render(<SchemaChecksPanel />);
    await table();
    expect(listSchemaChecks).toHaveBeenCalledWith(SCOPE, { states: [], signal: expect.any(AbortSignal) });
    await userEvent.click(chip("unable", 1));
    await waitFor(() => expect(asked()).toEqual([[], ["unable"]]));
    expect(window.location.search).toBe("?tab=schema_checks&check_state=unable");
    expect(chip("unable", 1)).toHaveAttribute("aria-pressed", "true");
    // A second state joins the first, in the chips' order.
    await userEvent.click(chip("drift", 1));
    await waitFor(() => expect(asked()[2]).toEqual(["drift", "unable"]));
    expect(new URLSearchParams(window.location.search).get("check_state")).toBe("drift,unable");
    // The last state chosen off leaves no key behind.
    await userEvent.click(chip("drift", 1));
    await userEvent.click(chip("unable", 1));
    await waitFor(() => expect(asked()[4]).toEqual([]));
    expect(window.location.search).toBe("?tab=schema_checks");
  });

  // Fails when a link or a reload with a filter lists every check, or a value that is no
  // state reaches the server.
  it("the filter comes from the address", async () => {
    window.history.replaceState(null, "", `${TAB}&check_state=drift,unable,nonsense`);
    seed("viewer");
    render(<SchemaChecksPanel />);
    await table();
    expect(asked()).toEqual([["drift", "unable"]]);
    expect(chip("drift", 1)).toHaveAttribute("aria-pressed", "true");
    expect(chip("unable", 1)).toHaveAttribute("aria-pressed", "true");
    expect(chip("passed", 1)).toHaveAttribute("aria-pressed", "false");
  });

  // Fails when the counts are taken from the rows on screen, or the rows leave while a
  // filtered read is out.
  it("the counts stay those of the namespace under a filter", async () => {
    seed("viewer");
    render(<SchemaChecksPanel />);
    const all = await table();
    let answer: (list: SchemaCheckList) => void = () => {};
    vi.mocked(listSchemaChecks).mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    await userEvent.click(chip("drift", 1));
    // The rows stay, marked busy, until the answer arrives.
    await waitFor(() => expect(all).toHaveAttribute("aria-busy", "true"));
    expect(within(all).getAllByRole("row")).toHaveLength(5);
    await act(async () => answer({ items: [ITEMS[0]], counts: COUNTS }));
    await waitFor(() => expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(2));
    expect(screen.getByRole("table")).not.toHaveAttribute("aria-busy");
    expect(screen.getByText("In this namespace: 4 schema checks")).toBeVisible();
    for (const state of ["drift", "unable", "missing", "passed"]) expect(chip(state, 1)).toBeVisible();
  });

  // Fails when a row opens nothing, opens the wrong kind, drops the memory's agent, or
  // opens the item with its Schema check section closed.
  it("a row opens its document or its memory with the section open", async () => {
    seed("viewer");
    render(<SchemaChecksPanel />);
    const list = await table();
    expect(within(rowOf("recipes/revenue.md")).getByText("Document")).toBeVisible();
    expect(within(rowOf("churn-definition")).getByText("analyst")).toBeVisible();
    expect(within(list).getAllByText("warehouse")).toHaveLength(4);
    expect(checkSectionOpen()).toBe(false);
    await userEvent.click(screen.getByRole("button", { name: "recipes/revenue.md" }));
    expect(openDocument).toHaveBeenCalledWith("recipes/revenue.md");
    expect(inspect).not.toHaveBeenCalled();
    expect(checkSectionOpen()).toBe(true);
    keepCheckSectionOpen(false);
    await userEvent.click(screen.getByRole("button", { name: "churn-definition" }));
    expect(inspect).toHaveBeenCalledWith("churn-definition", { agent: "analyst" });
    expect(checkSectionOpen()).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: "refund-window" }));
    expect(inspect).toHaveBeenLastCalledWith("refund-window", { agent: "-" });
    expect(openDocument).toHaveBeenCalledTimes(1);
  });

  // Fails when Detach is offered on a live target, is hidden from a role that cannot use
  // it, or a gone target's name still reads as something to open.
  it("a missing target offers Detach to an admin and shows it unavailable to a writer", async () => {
    seed("writer");
    const { unmount } = render(<SchemaChecksPanel />);
    await table();
    expect(detachButton("old-recipe")).toHaveAttribute("aria-disabled", "true");
    expect(detachButton("old-recipe")).toHaveAccessibleDescription(NEEDS_ADMIN);
    await userEvent.click(detachButton("old-recipe"));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(detachSchemaCheck).not.toHaveBeenCalled();
    // The name is text: there is nothing to open.
    expect(screen.queryByRole("button", { name: "old-recipe" })).toBeNull();
    expect(within(rowOf("old-recipe")).getByText("Target missing")).toBeVisible();
    // Only the missing row has the control.
    expect(screen.getAllByRole("button", { name: /^Detach/ })).toHaveLength(1);
    unmount();

    resetNamespaceRoleCache();
    seed("admin");
    const { container } = render(<SchemaChecksPanel />);
    await table();
    expect(detachButton("old-recipe")).not.toHaveAttribute("aria-disabled");
    expect(detachButton("old-recipe")).not.toHaveAccessibleDescription(NEEDS_ADMIN);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when Detach sends before it asks, sends anything but an empty list for the row's
  // target, or leaves the detached check on screen.
  it("Detach asks first and sends an empty list", async () => {
    seed("admin");
    render(<SchemaChecksPanel />);
    await table();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(detachButton("old-recipe"));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Detach the schema check of old-recipe?", confirmLabel: "Detach" }),
    );
    expect(detachSchemaCheck).not.toHaveBeenCalled();

    vi.mocked(listSchemaChecks).mockResolvedValue({
      items: ITEMS.filter((i) => i.target_key !== "old-recipe"),
      counts: { total: 3, by_state: { drift: 1, unable: 1, passed: 1 } },
    });
    await userEvent.click(detachButton("old-recipe"));
    await waitFor(() => expect(detachSchemaCheck).toHaveBeenCalledTimes(1));
    // The client sends `objects: []` for the target it is given.
    expect(detachSchemaCheck).toHaveBeenCalledWith(SCOPE, { kind: "memory", key: "old-recipe", agent: "-" });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Check detached", "ok"));
    // The list is read again, and the row is gone with its count.
    await waitFor(() => expect(screen.queryByText("old-recipe")).toBeNull());
    expect(listSchemaChecks).toHaveBeenCalledTimes(2);
    expect(screen.getByText("In this namespace: 3 schema checks")).toBeVisible();
    expect(chip("missing", 0)).toBeVisible();
    // The button that held the focus went with its row: the first row takes it.
    await waitFor(() => expect(screen.getByRole("button", { name: "recipes/revenue.md" })).toHaveFocus());
  });

  // Fails when the detach of the last check a filter matched leaves the focus on the page:
  // the table went with the row, and the next Tab would start from the top of the document.
  it("a detach that leaves no row hands the focus to the first state", async () => {
    window.history.replaceState(null, "", `${TAB}&check_state=missing`);
    vi.mocked(listSchemaChecks).mockResolvedValueOnce({ items: [ITEMS[2]], counts: COUNTS });
    vi.mocked(listSchemaChecks).mockResolvedValue({
      items: [],
      counts: { total: 3, by_state: { drift: 1, unable: 1, passed: 1 } },
    });
    seed("admin");
    render(<SchemaChecksPanel />);
    await table();
    await userEvent.click(detachButton("old-recipe"));
    expect(await screen.findByText("No schema checks match the filters in force")).toBeVisible();
    await waitFor(() => expect(chip("drift", 1)).toHaveFocus());
  });

  // Fails when the detach of the namespace's only check leaves the focus on the page: the
  // empty state has no control, so the page's heading takes it.
  it("a detach that leaves no check hands the focus to the page's heading", async () => {
    vi.mocked(listSchemaChecks).mockResolvedValueOnce({
      items: [ITEMS[2]],
      counts: { total: 1, by_state: { missing: 1 } },
    });
    vi.mocked(listSchemaChecks).mockResolvedValue({ items: [], counts: { total: 0, by_state: {} } });
    seed("admin");
    render(
      <main>
        <h1>Review queue</h1>
        <SchemaChecksPanel />
      </main>,
    );
    await table();
    await userEvent.click(detachButton("old-recipe"));
    expect(await screen.findByText("No schema check is attached in this namespace.")).toBeVisible();
    await waitFor(() => expect(screen.getByRole("heading", { name: "Review queue" })).toHaveFocus());
  });

  // Fails when a run that could not judge reads as a failure of the content, hides why, or
  // a result of earlier content reads as one of the content now.
  it("could not check shows its reason", async () => {
    seed("viewer");
    render(<SchemaChecksPanel />);
    await table();
    const unable = rowOf("churn-definition");
    expect(within(unable).getByText("Could not check: the source did not answer in time")).toBeVisible();
    expect(within(unable).queryByText("earlier content")).toBeNull();
    const missing = rowOf("old-recipe");
    expect(within(missing).getByText("earlier content")).toBeVisible();
    expect(within(missing).getByText("earlier definition")).toBeVisible();
    // A check never run has no time.
    vi.mocked(listSchemaChecks).mockResolvedValue({
      items: [check("new-recipe", "never_run")],
      counts: { total: 1, by_state: { never_run: 1 } },
    });
    cleanup();
    render(<SchemaChecksPanel />);
    await table();
    expect(screen.getByText("In this namespace: 1 schema check")).toBeVisible();
    expect(within(rowOf("new-recipe")).getByText("Never run")).toBeVisible();
    expect(within(rowOf("new-recipe")).getByText("—")).toBeVisible();
  });

  // Fails when a failed read shows an empty list, a server without the op shows an error
  // with a Retry, or a filter that matches nothing reads as a namespace with no check.
  it("the empty, filtered, failed and op-absent lines each render", async () => {
    seed("viewer");
    vi.mocked(listSchemaChecks).mockResolvedValue({ items: [], counts: { total: 0, by_state: {} } });
    render(<SchemaChecksPanel />);
    expect(await screen.findByText("No schema check is attached in this namespace.")).toBeVisible();
    expect(
      screen.getByText(
        "A namespace admin attaches one to a document on the Documents page or to a shared memory, under Schema check.",
      ),
    ).toBeVisible();
    expect(screen.queryByRole("group", { name: "State" })).toBeNull();
    cleanup();

    // Checks exist and none is in the chosen state: the counts stay, with the way back.
    window.history.replaceState(null, "", `${TAB}&check_state=never_run`);
    vi.mocked(listSchemaChecks).mockImplementation(async (_id, opts) =>
      opts?.states?.length ? { items: [], counts: COUNTS } : LIST,
    );
    render(<SchemaChecksPanel />);
    expect(await screen.findByText("No schema checks match the filters in force")).toBeVisible();
    expect(screen.getByText("In this namespace: 4 schema checks")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await table();
    expect(window.location.search).toBe("?tab=schema_checks");
    cleanup();

    vi.mocked(listSchemaChecks).mockReset();
    vi.mocked(listSchemaChecks).mockRejectedValueOnce(refusal(503, "UNAVAILABLE", "try again"));
    vi.mocked(listSchemaChecks).mockResolvedValue(LIST);
    render(<SchemaChecksPanel />);
    expect(await screen.findByText("Couldn't load schema checks")).toBeVisible();
    expect(screen.queryByText("No schema check is attached in this namespace.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await table();
    cleanup();

    vi.mocked(listSchemaChecks).mockRejectedValue(refusal(404, "UNKNOWN_OP", "no such op"));
    render(<SchemaChecksPanel />);
    expect(await screen.findByText("This server does not serve schema checks.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  // Fails when a filter that matched nothing is cleared or changed and the empty answer of
  // the read before is shown as the answer of the read that is out: a namespace with
  // checks would say it has none, or that the next filter matches none.
  it("an empty filtered list waits for the next read", async () => {
    const land: Array<(list: SchemaCheckList) => void> = [];
    const pending = () => new Promise<SchemaCheckList>((resolve) => land.push(resolve));
    const none = "No schema check is attached in this namespace.";
    const unmatched = "No schema checks match the filters in force";
    window.history.replaceState(null, "", `${TAB}&check_state=never_run`);
    vi.mocked(listSchemaChecks).mockResolvedValueOnce({ items: [], counts: COUNTS });
    seed("viewer");
    render(<SchemaChecksPanel />);
    expect(await screen.findByText(unmatched)).toBeVisible();

    // Another state: nothing says that it matches none until its read answers.
    vi.mocked(listSchemaChecks).mockReturnValueOnce(pending());
    await userEvent.click(chip("out_of_date", 0));
    await waitFor(() => expect(asked()).toHaveLength(2));
    expect(screen.queryByText(unmatched)).toBeNull();
    expect(screen.getByRole("status", { name: "Loading schema checks" })).toBeInTheDocument();
    expect(screen.getByText("In this namespace: 4 schema checks")).toBeVisible();
    await act(async () => land[0]({ items: [], counts: COUNTS }));
    expect(await screen.findByText(unmatched)).toBeVisible();

    // Cleared: the namespace's checks are still counted, and none is said to be missing.
    vi.mocked(listSchemaChecks).mockReturnValueOnce(pending());
    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(asked()).toHaveLength(3));
    expect(screen.queryByText(none)).toBeNull();
    expect(screen.queryByText(unmatched)).toBeNull();
    expect(screen.getByText("In this namespace: 4 schema checks")).toBeVisible();
    expect(screen.getByRole("status", { name: "Loading schema checks" })).toBeInTheDocument();
    await act(async () => land[1](LIST));
    expect(within(await table()).getAllByRole("row")).toHaveLength(5);
  });

  // Fails when the list is read for a role the dashboard does not know yet.
  it("an unknown role reads nothing and says why", async () => {
    seed();
    render(<SchemaChecksPanel />);
    expect(await screen.findByText("Your role on this namespace is still loading.")).toBeVisible();
    expect(listSchemaChecks).not.toHaveBeenCalled();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails when the tab draws every row of a full namespace at once, a refused detach
  // removes the row or stays silent, or a double click sends two detaches.
  it("five hundred rows render and a failed detach leaves the row", async () => {
    const many = Array.from({ length: 500 }, (_, i) =>
      check(`recipe-${String(i).padStart(3, "0")}`, i === 1 ? "missing" : "passed", {
        last_result: ran("passed"),
      }),
    );
    vi.mocked(listSchemaChecks).mockResolvedValue({
      items: many,
      counts: { total: 500, by_state: { passed: 499, missing: 1 } },
    });
    seed("admin");
    render(<SchemaChecksPanel />);
    const list = await table();
    expect(screen.getByText("In this namespace: 500 schema checks")).toBeVisible();
    expect(chip("passed", 499)).toBeVisible();
    expect(within(list).getAllByRole("row")).toHaveLength(MORE_SHOWN + 1);
    expect(screen.getByRole("button", { name: `Show ${MORE_SHOWN} more` })).toBeVisible();

    const failure = refusal(503, "UNAVAILABLE", "the store is busy");
    vi.mocked(detachSchemaCheck).mockRejectedValueOnce(failure);
    await userEvent.click(detachButton("recipe-001"));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't detach the check", failure));
    expect(toast).not.toHaveBeenCalled();
    // The row stays, and nothing is read again.
    expect(detachButton("recipe-001")).toBeVisible();
    expect(listSchemaChecks).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(detachButton("recipe-001")).not.toHaveAttribute("aria-busy"));

    // The second try: its call stays out, and a second click on the busy button sends nothing.
    let land: (r: { changed: boolean; item: null }) => void = () => {};
    vi.mocked(detachSchemaCheck).mockReturnValueOnce(new Promise((resolve) => (land = resolve)));
    await userEvent.dblClick(detachButton("recipe-001"));
    await waitFor(() => expect(detachButton("recipe-001")).toHaveAttribute("aria-busy", "true"));
    await userEvent.click(detachButton("recipe-001"));
    expect(detachSchemaCheck).toHaveBeenCalledTimes(2);
    await act(async () => land({ changed: true, item: null }));
    await waitFor(() => expect(listSchemaChecks).toHaveBeenCalledTimes(2));
    expect(detachSchemaCheck).toHaveBeenCalledTimes(2);
  });
});
