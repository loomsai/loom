import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, isSingleUser, type MemoryDetail, type MyNamespaceEntry, type WhoAmI } from "../../api";
import {
  assignStewardship,
  getStewardship,
  listStewardship,
  reportCorrection,
  reviewStewardship,
  type StewardshipItem,
  type StewardshipList,
} from "../../api/stewardship";
import { MemoryInspector } from "../../components/MemoryInspector";
import { StewardshipDialog } from "../../flows/StewardshipDialog";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { assignRefusal, PROBLEM_LABEL, STATE_LABEL, stateTone } from "../../lib/stewardship";
import { axeViolations } from "../../test/axe";
import { generatedOpsText } from "../../test/opNames";
import { StewardshipPanel } from "./Stewardship";

vi.mock("../../api/stewardship", () => ({
  listStewardship: vi.fn(),
  getStewardship: vi.fn(),
  assignStewardship: vi.fn(),
  reportCorrection: vi.fn(),
  reviewStewardship: vi.fn(),
}));
// The dialog's suggestions, and the reads the memory drawer makes when it opens.
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listGrants: vi.fn(async () => ({ rows: [] })),
  listMine: vi.fn(async () => []),
  // The reminder line's read (Stewardship.reminder.test.tsx): no row, so it draws nothing.
  getNamespace: vi.fn(async () => null),
  getMemory: vi.fn(),
  memoryHistory: vi.fn(async () => ({ rows: [] })),
  memoryRelated: vi.fn(async () => ({ results: [] })),
  memoryLineage: vi.fn(async () => ({ steps: [] })),
  getProvenance: vi.fn(async () => ({ found: false })),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  isSingleUser: vi.fn(() => false),
}));
vi.mock("../../api/memoryLifecycle", () => ({
  memoryEvidence: vi.fn(async () => ({ found: true, truncated: false, items: [] })),
  memoryBacklinks: vi.fn(async () => ({ found: true, digests: [], links_in: [], links_out: [] })),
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
const NEEDS_ADMIN = "Needs admin on team. An admin of it can grant that.";
const ABSENT = "Stewardship is not available on this deployment yet.";

/** The signed-in person's role on the namespace the panel reads. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({ identity, whoami: person, myNamespaces: [member(role)], inspectedMemoryKey: null });
  });
}

const item = (key: string, over: Partial<StewardshipItem> = {}): StewardshipItem => ({
  target_kind: "memory",
  target_key: key,
  agent: "-",
  steward: "ana@example.com",
  responsible: "ana@example.com",
  review_every_days: 90,
  state: "never_reviewed",
  problem: null,
  ...over,
});

/** A namespace as the server lists it: items with a problem first. */
const ITEMS = [
  item("sla-hours", { steward: "", responsible: "lead@example.com", problem: "unassigned" }),
  item("on-call-rota", { steward: "group:ops", responsible: "lead@example.com", agent: "support" }),
  item("old-runbook", { state: "missing" }),
  item("refund-window"),
];

const LIST: StewardshipList = {
  items: ITEMS,
  truncated: false,
  counts: { total: 4, by_state: { never_reviewed: 3, missing: 1 }, by_problem: { unassigned: 1 } },
  fallback_steward: "lead@example.com",
  fallback_problem: null,
};

const refused = (message: string, status = 422, code = "VALIDATION_FAILED") => new ApiError({ status, code, message });

const dialog = (onClose: () => void = () => {}) =>
  render(
    <StewardshipDialog
      org="acme"
      namespace="team"
      target={{ kind: "memory", key: "refund-window", agent: "-" }}
      onClose={onClose}
    />,
  );

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(listStewardship).mockReset();
  vi.mocked(getStewardship).mockReset();
  vi.mocked(assignStewardship).mockReset();
  vi.mocked(reportCorrection).mockReset();
  vi.mocked(reviewStewardship).mockReset();
  vi.mocked(getMemory).mockReset();
  vi.mocked(listStewardship).mockResolvedValue(LIST);
  vi.mocked(assignStewardship).mockResolvedValue({ changed: true });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
  window.history.replaceState(null, "", "/");
});

const TAB = "/admin/review_queue?tab=stewardship";
const GONE = "That item is not under stewardship any more.";
/** The items of the table, by the link of each row, in the order drawn. */
const drawn = (table: HTMLElement) =>
  within(table)
    .getAllByRole("row")
    .slice(1)
    .map((row) => row.querySelector("[data-row-open]")?.textContent);

describe("the Stewardship tab", () => {
  // Fails when the tab draws from anything but its own read, or drops a column of it.
  it("reads on open", async () => {
    seed("admin");
    const { container } = render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(listStewardship).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listStewardship).mock.calls[0][0]).toEqual(SCOPE);
    expect(vi.mocked(listStewardship).mock.calls[0][1]).toMatchObject({ mine: false, problemsOnly: false, limit: 500 });
    // The counts cover the namespace, whatever is listed.
    expect(
      screen.getByText(
        "In this namespace: 4 items under stewardship. No review recorded 3 · Item unavailable 1 · No steward 1",
      ),
    ).toBeVisible();
    expect(screen.getByText("Fallback steward: lead@example.com")).toBeVisible();
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(4);
    // No steward: the problem, and who it falls to.
    expect(within(rows[0]).getByText("No steward")).toBeVisible();
    expect(within(rows[0]).getByText("falls to lead@example.com")).toBeVisible();
    // A group by its id, and the agent when the row has one.
    expect(within(rows[1]).getByText("group ops")).toBeVisible();
    expect(within(rows[1]).getByText("support")).toBeVisible();
    // A missing item says so in place of a state.
    expect(within(rows[2]).getByText("Item unavailable")).toBeVisible();
    expect(within(rows[2]).queryByText("No review recorded")).toBeNull();
    expect(within(rows[3]).getByText("No review recorded")).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when the server gains a state or a problem the dashboard shows as a raw code.
  it("every state and problem the server sends has one label", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    const values = (field: string) => {
      const line = new RegExp(`export interface StewardshipItem \\{[^}]*?\\n  ${field}\\?: ([^;]+);`).exec(text);
      return [...(line?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    };
    expect(Object.keys(STATE_LABEL).sort()).toEqual(values("state").sort());
    expect(Object.keys(PROBLEM_LABEL).sort()).toEqual(values("problem").sort());
    expect(values("state").length).toBeGreaterThan(0);
    const labels = [...Object.values(STATE_LABEL), ...Object.values(PROBLEM_LABEL)];
    expect(new Set(labels).size).toBe(labels.length);
  });

  // Fails when a role below admin loses the rows, or is offered a write the server refuses.
  it("a viewer sees the rows and what each control needs", async () => {
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(within(table).getAllByRole("row")).toHaveLength(5);
    const change = screen.getByRole("button", { name: "Change" });
    expect(change).toHaveAttribute("aria-disabled", "true");
    expect(change).toHaveAccessibleDescription(NEEDS_ADMIN);
    await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    const menu = await screen.findByRole("menu", { name: "Actions for refund-window" });
    for (const name of ["Change steward…", "Remove steward", "End stewardship"]) {
      const entry = within(menu).getByRole("menuitem", { name });
      expect(entry).toHaveAttribute("aria-disabled", "true");
      expect(entry).toHaveAccessibleDescription(NEEDS_ADMIN);
      await userEvent.click(entry);
    }
    expect(assignStewardship).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Fails when a filter runs in the browser over the listed rows instead of on the server.
  it("sends Mine and Problems only to the server, and says when nothing matches", async () => {
    seed("writer");
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    vi.mocked(listStewardship).mockResolvedValue({ ...LIST, items: [] });
    const mine = screen.getByRole("button", { name: "Mine" });
    expect(mine).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(mine);
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    expect(vi.mocked(listStewardship).mock.calls[1][1]).toMatchObject({ mine: true, problemsOnly: false });
    expect(mine).toHaveAttribute("aria-pressed", "true");
    // Items exist, none match: not the empty state.
    expect(await screen.findByRole("button", { name: "Clear filters" })).toBeVisible();
    expect(screen.queryByText("No stewards yet")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Problems only" }));
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(3));
    expect(vi.mocked(listStewardship).mock.calls[2][1]).toMatchObject({ mine: true, problemsOnly: true });
  });

  // Fails when a row action writes another target, or ends stewardship without asking.
  it("an admin removes a steward and ends stewardship from the row's menu", async () => {
    seed("admin");
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    const pick = async (name: string) => {
      await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
      await userEvent.click(await screen.findByRole("menuitem", { name }));
    };
    const target = { kind: "memory", key: "refund-window", agent: "-" };
    await pick("Remove steward");
    await waitFor(() => expect(assignStewardship).toHaveBeenCalledWith(SCOPE, target, { steward: "" }));
    // The list is read again after the write.
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    await pick("End stewardship");
    // The steward goes with the interval, as the confirmation says.
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenLastCalledWith(SCOPE, target, { steward: "", review_every_days: 0 }),
    );
    // An item with nobody named has no steward to remove.
    await userEvent.click(screen.getByRole("button", { name: "Actions for sla-hours" }));
    expect(await screen.findByRole("menuitem", { name: "End stewardship" })).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: "Remove steward" })).toBeNull();
  });

  // Fails when the fallback steward's form asks for an interval, which the server refuses
  // for the namespace, or addresses a memory.
  it("an admin names the fallback steward, with no interval", async () => {
    vi.mocked(getStewardship).mockResolvedValue({
      found: true,
      item: { target_kind: "namespace", target_key: "", steward: "lead@example.com", review_every_days: 0 },
    });
    seed("admin");
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    await userEvent.click(screen.getByRole("button", { name: "Change" }));
    const box = await screen.findByRole("dialog", { name: "Fallback steward" });
    const steward = await within(box).findByRole("combobox", { name: "Steward" });
    expect(steward).toHaveValue("lead@example.com");
    expect(vi.mocked(getStewardship).mock.calls[0].slice(0, 2)).toEqual([SCOPE, { kind: "namespace" }]);
    expect(within(box).queryByRole("spinbutton")).toBeNull();
    await userEvent.clear(steward);
    await userEvent.type(steward, "ana@example.com");
    await userEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, { kind: "namespace" }, { steward: "ana@example.com" }),
    );
    // The register is read again after the write.
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Fallback steward" })).toBeNull());
  });

  // Fails when the items nobody can act on are left out of the line, or a zero is shown.
  it("the counts line shows nobody to act", async () => {
    vi.mocked(listStewardship).mockResolvedValue({
      ...LIST,
      counts: { total: 4, by_state: { overdue: 4 }, by_problem: { steward_no_grant: 2 }, nobody_to_act: 2 },
    });
    seed("admin");
    render(<StewardshipPanel />);
    expect(
      await screen.findByText(
        "In this namespace: 4 items under stewardship. Overdue 4 · Steward has no writer grant 2 · Nobody to act 2",
      ),
    ).toBeVisible();
    cleanup();
    resetNamespaceRoleCache();
    vi.mocked(listStewardship).mockResolvedValue({
      ...LIST,
      counts: { total: 4, by_state: { overdue: 4 }, by_problem: {}, nobody_to_act: 0 },
    });
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByText("In this namespace: 4 items under stewardship. Overdue 4")).toBeVisible();
  });

  // Fails when a write made from the memory drawer over the tab leaves the register as it
  // was read before the write.
  it("reads again after a write from the memory drawer", async () => {
    vi.mocked(listStewardship).mockResolvedValueOnce({ items: [], counts: { total: 0 }, fallback_steward: "" });
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByText("No stewards yet")).toBeVisible();
    // The app's drawer reports each of its writes through the store.
    act(() => useStore.getState().bumpMemoriesVersion());
    expect(await screen.findByRole("table", { name: "Stewardship" })).toBeVisible();
    expect(listStewardship).toHaveBeenCalledTimes(2);
  });

  // Fails when an empty namespace reads as an error, or tells a reader to do an admin's step.
  it("says No stewards yet, with the admin's next step", async () => {
    vi.mocked(listStewardship).mockResolvedValue({ items: [], counts: { total: 0 }, fallback_steward: "" });
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByText("No stewards yet")).toBeVisible();
    expect(screen.getByText(/open a memory and choose Stewardship from its More menu/)).toBeVisible();
    expect(screen.getByText("Fallback steward: none")).toBeVisible();
    cleanup();
    resetNamespaceRoleCache();
    seed("viewer");
    render(<StewardshipPanel />);
    expect(
      await screen.findByText("A namespace admin names a steward for a shared memory or a document."),
    ).toBeVisible();
  });

  // Fails when a build without the op shows an error banner, or a real failure shows no Retry.
  it("says stewardship is not available when the server lacks the op", async () => {
    vi.mocked(listStewardship).mockRejectedValue(new ApiError({ status: 404, message: "Not Found" }));
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByText(ABSENT)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Change" })).toBeNull();
    cleanup();
    // Any other failure keeps the error state.
    vi.mocked(listStewardship).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    resetNamespaceRoleCache();
    seed("admin");
    render(<StewardshipPanel />);
    expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();
    expect(screen.queryByText(ABSENT)).toBeNull();
  });

  // Fails when a role that cannot list is sent the read.
  it("reads nothing for a role it does not know", async () => {
    act(() => {
      useStore.setState({ identity, whoami: person, myNamespaces: null, inspectedMemoryKey: null });
    });
    render(<StewardshipPanel />);
    expect(await screen.findByText("Your role on this namespace is still loading.")).toBeVisible();
    expect(listStewardship).not.toHaveBeenCalled();
  });

  // Fails when a link to one item opens the tab on the list's own order with nothing to
  // tell the item apart, or when another item of the same key is taken for it.
  it("shows the item the address names first", async () => {
    // Two memories of one key under two agents, and a document spelled like a memory.
    vi.mocked(listStewardship).mockResolvedValue({
      ...LIST,
      items: [
        ...ITEMS,
        item("refund-window", { agent: "support" }),
        item("refund-window", { target_kind: "document" }),
      ],
    });
    window.history.replaceState(null, "", `${TAB}&target_kind=memory&target_key=refund-window&target_agent=support`);
    seed("admin");
    const { container } = render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    // The fifth item of the list leads; the others keep the list's order.
    expect(drawn(table)).toEqual([
      "refund-window",
      "sla-hours",
      "on-call-rota",
      "old-runbook",
      "refund-window",
      "refund-window",
    ]);
    const [first, ...others] = within(table).getAllByRole("row").slice(1);
    expect(first).toHaveAttribute("aria-current", "true");
    expect(within(first).getByText("Selected")).toBeVisible();
    expect(within(first).getByText("support")).toBeVisible();
    expect(within(first).queryByText("Document")).toBeNull();
    for (const other of others) {
      expect(other).not.toHaveAttribute("aria-current");
      expect(within(other).queryByText("Selected")).toBeNull();
    }
    // The focus is on the item's link, and the line for a missing item is not said.
    await waitFor(() => expect(first.querySelector("[data-row-open]")).toHaveFocus());
    expect(screen.queryByText(GONE)).toBeNull();
    // Its menu holds what every row's does.
    await userEvent.click(within(first).getByRole("button", { name: "Actions for refund-window" }));
    expect(await screen.findByRole("menuitem", { name: "Review…" })).toBeVisible();
    await userEvent.keyboard("{Escape}");
    // A read of the same list leaves the focus where the person put it.
    const mine = screen.getByRole("button", { name: "Mine" });
    await userEvent.click(mine);
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByRole("table", { name: "Stewardship" })).not.toHaveAttribute("aria-busy"));
    expect(mine).toHaveFocus();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails when a document's link marks the memory of the same key, or a link with no agent
  // misses a document, whose agent is `-`.
  it("tells a document from a memory of the same key", async () => {
    vi.mocked(listStewardship).mockResolvedValue({
      ...LIST,
      items: [...ITEMS, item("refund-window", { target_kind: "document" })],
    });
    window.history.replaceState(null, "", `${TAB}&target_kind=document&target_key=refund-window`);
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    const [first] = within(table).getAllByRole("row").slice(1);
    expect(first).toHaveAttribute("aria-current", "true");
    expect(within(first).getByText("Document")).toBeVisible();
    expect(within(table).getAllByText("Selected")).toHaveLength(1);
  });

  // Fails when a link to an item that left stewardship opens the tab as if nothing was
  // asked, or when a filter that hides the item is read as the item being gone.
  it("says the item is not under stewardship any more", async () => {
    window.history.replaceState(null, "", `${TAB}&target_kind=memory&target_key=retired-key&target_agent=-`);
    seed("writer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(await screen.findByText(GONE)).toBeVisible();
    // The list is shown as usual under the line.
    expect(drawn(table)).toEqual(ITEMS.map((i) => i.target_key));
    expect(within(table).queryByText("Selected")).toBeNull();
    for (const row of within(table).getAllByRole("row")) expect(row).not.toHaveAttribute("aria-current");
    // Under a filter the list is not the whole namespace: nothing is said about the item.
    await userEvent.click(screen.getByRole("button", { name: "Mine" }));
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText(GONE)).toBeNull());
  });

  // Fails when a list that was cut before it reached the item is read as the item being gone.
  it("says nothing about an item that a cut list does not hold", async () => {
    vi.mocked(listStewardship).mockResolvedValue({ ...LIST, truncated: true });
    window.history.replaceState(null, "", `${TAB}&target_kind=memory&target_key=past-the-cut&target_agent=-`);
    seed("writer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    await waitFor(() => expect(table).not.toHaveAttribute("aria-busy"));
    expect(screen.getByText("The first 500 are listed.")).toBeVisible();
    expect(screen.queryByText(GONE)).toBeNull();
    expect(drawn(table)).toEqual(ITEMS.map((i) => i.target_key));
  });

  // Fails when the tab says an item is gone to an address that names none.
  it("marks nothing when the address names no item", async () => {
    window.history.replaceState(null, "", TAB);
    seed("writer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(drawn(table)).toEqual(ITEMS.map((i) => i.target_key));
    expect(within(table).queryByText("Selected")).toBeNull();
    expect(screen.queryByText(GONE)).toBeNull();
  });
});

describe("the stewardship item dialog", () => {
  const SHARED: MemoryDetail = {
    found: true,
    memory_id: "m-1",
    value: "Refunds within 30 days",
    memory_type: "semantic",
    confidence: 0.9,
    version: 2,
    pinned: false,
    created_at: "2026-09-18T09:00:00Z",
    updated_at: "2026-09-18T09:00:00Z",
    tags: [],
    status: "active",
    agent: "support",
    user_id: "-",
    session_id: "-",
  };
  const inspector = (memoryKey: string, onChanged = () => {}) => (
    <MemoryInspector identity={identity} memoryKey={memoryKey} onClose={() => {}} onChanged={onChanged} />
  );
  /** The Stewardship entry of the More menu, once the drawer shows its memory. */
  const entry = async () => {
    await screen.findByText("Refunds within 30 days");
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    return within(await screen.findByRole("menu", { name: "More actions" })).getByRole("menuitem", {
      name: "Stewardship…",
    });
  };
  const drawer = async (detail: MemoryDetail, onChanged?: () => void) => {
    vi.mocked(getMemory).mockResolvedValue(detail);
    render(inspector("refund-window", onChanged));
    return entry();
  };

  // Fails when the drawer's entry addresses another row than the one on screen, sends a
  // field the admin did not set, or saves without telling the page under the drawer.
  it("an admin assigns from the drawer", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    seed("admin");
    const changed = vi.fn();
    await userEvent.click(await drawer(SHARED, changed));
    const box = await screen.findByRole("dialog", { name: "Stewardship · refund-window" });
    expect(await within(box).findByText("No steward is assigned. A namespace admin can assign one.")).toBeVisible();
    const target = { kind: "memory", key: "refund-window", agent: "support" };
    expect(vi.mocked(getStewardship).mock.calls[0].slice(0, 2)).toEqual([SCOPE, target]);
    const steward = within(box).getByRole("combobox", { name: "Steward" });
    expect(steward).toHaveAccessibleDescription(/People with a writer or admin grant on this namespace/);
    await userEvent.type(steward, "ana@example.com");
    await userEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, target, {
        steward: "ana@example.com",
        review_every_days: 90,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Stewardship · refund-window" })).toBeNull());
    // The drawer's own report of a write: the lists under it read again.
    expect(changed).toHaveBeenCalledTimes(1);
  });

  // Fails when the dialog of the memory left opens again on the one the drawer moved to.
  it("the drawer closes the dialog when it moves to another memory", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    vi.mocked(getMemory).mockImplementation(async (_id, key) =>
      key === "refund-window" ? SHARED : { ...SHARED, memory_id: "m-2", value: "Paid within 14 days" },
    );
    seed("admin");
    const view = render(inspector("refund-window"));
    await userEvent.click(await entry());
    expect(await screen.findByRole("dialog", { name: "Stewardship · refund-window" })).toBeVisible();
    view.rerender(inspector("payout-window"));
    await screen.findByText("Paid within 14 days");
    expect(screen.queryByRole("dialog", { name: /^Stewardship · / })).toBeNull();
    expect(getStewardship).toHaveBeenCalledTimes(1);
  });

  // Fails when the entry opens for a row the server answers as not found, or refuses.
  it("the drawer's entry says why one user's row and a sensitive row take no steward", async () => {
    seed("admin");
    const owned = await drawer({ ...SHARED, user_id: "alice" });
    expect(owned).toHaveAttribute("aria-disabled", "true");
    expect(owned).toHaveAccessibleDescription(/belongs to one user or session/);
    cleanup();
    const sensitive = await drawer({ ...SHARED, sensitivity: "high" });
    expect(sensitive).toHaveAccessibleDescription("A sensitive memory takes no steward.");
    await userEvent.click(sensitive);
    expect(getStewardship).not.toHaveBeenCalled();
  });

  // Fails when a refused steward or interval is said in a toast or over the form, where the
  // field it is about does not carry it.
  it("a 422 shows beside its field", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: true, item: item("refund-window") });
    seed("admin");
    dialog();
    const steward = await screen.findByRole("combobox", { name: "Steward" });
    expect(steward).toHaveValue("ana@example.com");
    expect(steward).not.toHaveAttribute("aria-invalid");
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      refused("bob@example.com holds no writer or admin grant on team; grant one with grants.create, or name a group"),
    );
    await userEvent.clear(steward);
    await userEvent.type(steward, "bob@example.com");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const said =
      "bob@example.com holds no writer or admin grant on this namespace. Grant one under Members, or name a group.";
    expect(await screen.findByText(said)).toBeVisible();
    expect(steward).toHaveAttribute("aria-invalid", "true");
    expect(steward).toHaveAccessibleDescription(new RegExp(`^${said}`));
    // Only the changed field was sent.
    expect(assignStewardship).toHaveBeenCalledWith(SCOPE, expect.anything(), { steward: "bob@example.com" });
    // The interval's refusal goes beside the interval, and typing clears the steward's.
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      refused("review_every_days: 30 to 730 days, or 0 to end stewardship"),
    );
    await userEvent.type(steward, "x");
    expect(steward).not.toHaveAttribute("aria-invalid");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const days = screen.getByRole("spinbutton", { name: "Review every (days)" });
    await waitFor(() => expect(days).toHaveAttribute("aria-invalid", "true"));
    expect(days).toHaveAccessibleDescription(/^30 to 730 days, or 0 to end stewardship\./);
    // A number the server would refuse is not sent.
    await userEvent.clear(days);
    await userEvent.type(days, "12");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(days).toHaveAccessibleDescription(/^Enter a whole number from 30 to 730\./);
    expect(assignStewardship).toHaveBeenCalledTimes(2);
  });

  // Fails when a refusal about neither field is dropped, put beside a field, or closes the
  // form it answers.
  it("a memory that is no longer live is said over the form", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      refused("no live memory refund-window in team", 404, "RESOURCE_NOT_FOUND"),
    );
    seed("admin");
    // The dialog is open for as long as its caller renders it: closing is this call.
    const closed = vi.fn();
    dialog(closed);
    const steward = await screen.findByRole("combobox", { name: "Steward" });
    await userEvent.type(steward, "ana@example.com");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This memory is not live any more, so it takes no steward. It may have been deleted, renamed or replaced.",
    );
    expect(steward).not.toHaveAttribute("aria-invalid");
    expect(screen.getByRole("spinbutton", { name: "Review every (days)" })).not.toHaveAttribute("aria-invalid");
    expect(closed).not.toHaveBeenCalled();
  });

  // Fails when a refusal the server can answer reaches the reader as a raw code, names an
  // operation, or lands on the wrong field.
  it("words every refusal of an assignment", () => {
    const at = (message: string, status = 422, code = "VALIDATION_FAILED") =>
      assignRefusal(refused(message, status, code));
    for (const message of [
      "bob@example.com cannot sign in; name another steward",
      "a steward is a Loom account or a group; agent:bot is neither",
      "group ops is not a live group with a member",
      "steward: the fallback steward is a person, not a group",
      "bob@example.com holds no writer or admin grant on team; grant one with grants.create, or name a group",
    ])
      expect(at(message).field, message).toBe("steward");
    expect(at("bob@example.com cannot sign in; name another steward").text).toBe(
      "bob@example.com cannot sign in. Name another steward.",
    );
    expect(at("group ops is not a live group with a member").text).toBe("Group ops is not a live group with a member.");
    // The fallback steward is a person: its line suggests no group.
    const ungranted = refused("bob@example.com holds no writer or admin grant on team; grant one with grants.create");
    expect(assignRefusal(ungranted, false).text).toBe(
      "bob@example.com holds no writer or admin grant on this namespace. Grant one under Members.",
    );
    expect(at("review_every_days: an item not under stewardship needs an interval of 30 days or more")).toEqual({
      field: "interval",
      text: "An item not under stewardship needs an interval of 30 days or more.",
    });
    // What is about neither field goes over the form, in the server's words.
    for (const message of [
      "a sensitive memory takes no steward",
      "a memory over 16384 bytes takes no steward; store it as a document",
      "team has 500 items under stewardship; end one first",
    ]) {
      expect(at(message).field, message).toBeNull();
      expect(at(message).text, message).toContain(message);
    }
    // A memory that is gone is not a deployment without stewardship, though both answer 404.
    expect(at("no live memory refund-window in team", 404, "RESOURCE_NOT_FOUND").text).toMatch(/not live any more/);
    expect(at("Not Found", 404, "").text).toBe(ABSENT);
    expect(at("not every replica records stewardship; retry after the rollout", 503, "OVERLOADED").field).toBeNull();
  });

  // Fails when a reader below admin is shown fields the server would refuse, or two Closes.
  it("a memory with no steward says who can assign one", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    seed("viewer");
    const { baseElement } = dialog();
    expect(await screen.findByText("No steward is assigned. A namespace admin can assign one.")).toBeVisible();
    expect(screen.getByText(NEEDS_ADMIN)).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Steward" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.getByRole("button", { name: "Close" })).toBeVisible();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  // Fails when the dialog shows an error banner in front of a build without the op.
  it("says stewardship is not available when its read finds no op", async () => {
    vi.mocked(getStewardship).mockRejectedValue(new ApiError({ status: 404, message: "Not Found" }));
    seed("admin");
    dialog();
    expect(await screen.findByText(ABSENT)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });
});

describe("the review", () => {
  const HASH_READ = "a".repeat(64);
  const HASH_NOW = "b".repeat(64);
  const memory = (value: string, sha: string, over: Partial<MemoryDetail> = {}): MemoryDetail => ({
    found: true,
    memory_id: "m-1",
    value,
    memory_type: "semantic",
    confidence: 0.9,
    version: 2,
    pinned: false,
    created_at: "2026-09-18T09:00:00Z",
    updated_at: "2026-09-18T09:00:00Z",
    tags: [],
    status: "active",
    agent: "-",
    user_id: "-",
    session_id: "-",
    content_sha256: sha,
    verification: "none",
    ...over,
  });
  const TARGET = { kind: "memory", key: "refund-window", agent: "-" };
  /** The review dialog of refund-window, opened from its row's menu, once it shows `text`. */
  const open = async (text: string) => {
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Review…" }));
    const box = await screen.findByRole("dialog", { name: "Review · refund-window" });
    await within(box).findByText(text);
    return box;
  };
  const choose = (box: HTMLElement, name: string) => userEvent.click(within(box).getByRole("radio", { name }));
  const record = (box: HTMLElement) => within(box).getByRole("button", { name: "Record review" });

  beforeEach(() => {
    vi.mocked(getStewardship).mockResolvedValue({ found: true, item: item("refund-window"), reviews: [] });
    vi.mocked(reviewStewardship).mockResolvedValue({ item: item("refund-window", { state: "current" }) });
  });

  // Fails when the dialog reads the memory again at the click and sends that hash, when it
  // reads another row than the shared one, or when it records before a result is picked.
  it("records only the hash of the text shown", async () => {
    seed("writer");
    vi.mocked(getMemory).mockResolvedValueOnce(memory("Refunds within 30 days", HASH_READ));
    // What a later read would serve: an edit made while the person reads.
    vi.mocked(getMemory).mockResolvedValue(memory("Refunds within 14 days", HASH_NOW));
    const box = await open("Refunds within 30 days");
    expect(vi.mocked(getMemory).mock.calls[0].slice(0, 2)).toEqual([
      { ...SCOPE, agent: "-", user_id: "-", session_id: "-" },
      "refund-window",
    ]);
    const region = within(box).getByRole("region", { name: "Content under review" });
    expect(region).toHaveAttribute("tabindex", "0");
    expect(region).toHaveTextContent("Refunds within 30 days");
    expect(record(box)).toBeDisabled();
    await choose(box, "Needs evidence");
    await userEvent.click(record(box));
    await waitFor(() => expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "needs_evidence", HASH_READ));
    expect(reviewStewardship).toHaveBeenCalledTimes(1);
    // Only a correction request files a report.
    expect(reportCorrection).not.toHaveBeenCalled();
    expect(getMemory).toHaveBeenCalledTimes(1);
    // The register reads again, and the dialog closes.
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when a refused hash leaves the old text on screen, keeps the choice made over it,
  // or retries with the hash the refusal carried.
  it("a 409 shows the changed content and clears the choice", async () => {
    seed("writer");
    vi.mocked(getMemory).mockResolvedValueOnce(memory("Refunds within 30 days", HASH_READ));
    vi.mocked(getMemory).mockResolvedValue(memory("Refunds within 14 days", HASH_NOW));
    vi.mocked(reviewStewardship).mockRejectedValueOnce(
      refused(
        "the content changed since it was read; read it again and review what it says",
        409,
        "PRECONDITION_FAILED",
      ),
    );
    const box = await open("Refunds within 30 days");
    await choose(box, "Still right");
    await userEvent.click(record(box));
    expect(await within(box).findByText("Refunds within 14 days")).toBeVisible();
    expect(within(box).queryByText("Refunds within 30 days")).toBeNull();
    expect(within(box).getByRole("alert")).toHaveTextContent(
      "This content changed while you were reading. Read it again, then record your review.",
    );
    for (const radio of within(box).getAllByRole("radio")) expect(radio).not.toBeChecked();
    expect(record(box)).toBeDisabled();
    expect(reviewStewardship).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("dialog", { name: "Review · refund-window" })).toBeVisible();
    // The person reads the new text and chooses again: that review binds the new hash.
    await choose(box, "Still right");
    await userEvent.click(record(box));
    await waitFor(() => expect(reviewStewardship).toHaveBeenLastCalledWith(SCOPE, TARGET, "confirmed", HASH_NOW));
  });

  // Fails when the refused text stays on screen with a choice to make while the changed
  // content is read: a choice made then is recorded against text nobody read.
  it("after a 409 no choice can be made until the changed content is shown", async () => {
    seed("writer");
    let land: (m: MemoryDetail) => void = () => {};
    vi.mocked(getMemory).mockResolvedValueOnce(memory("Refunds within 30 days", HASH_READ));
    vi.mocked(getMemory).mockImplementationOnce(
      () =>
        new Promise<MemoryDetail>((resolve) => {
          land = resolve;
        }),
    );
    vi.mocked(reviewStewardship).mockRejectedValueOnce(
      refused(
        "the content changed since it was read; read it again and review what it says",
        409,
        "PRECONDITION_FAILED",
      ),
    );
    const box = await open("Refunds within 30 days");
    await choose(box, "Still right");
    await userEvent.click(record(box));
    // The second read is on its way and has not answered.
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(within(box).queryByText("Refunds within 30 days")).toBeNull());
    expect(within(box).getByRole("status")).toBeInTheDocument();
    expect(within(box).queryByRole("radio")).toBeNull();
    expect(within(box).queryByRole("button", { name: "Record review" })).toBeNull();
    await act(async () => land(memory("Refunds within 14 days", HASH_NOW)));
    expect(await within(box).findByText("Refunds within 14 days")).toBeVisible();
    expect(within(box).getByRole("alert")).toHaveTextContent(
      "This content changed while you were reading. Read it again, then record your review.",
    );
    for (const radio of within(box).getAllByRole("radio")) expect(radio).not.toBeChecked();
    expect(record(box)).toBeDisabled();
    expect(reviewStewardship).toHaveBeenCalledTimes(1);
  });

  const PROBLEM = "The window is 14 days since the spring price list.";
  const EARLIER =
    "Records that this content needs a correction and removes its verification. A review holds no text: edit the memory if you know the fix, or tell a writer of this namespace.";
  const problemField = (box: HTMLElement) =>
    within(box).getByRole("textbox", { name: "What needs correcting (required)" });
  /** The correction request of refund-window as it was read, with `words` typed. */
  const requestCorrection = async (words: string) => {
    seed("writer");
    // The number is what a JavaScript client holds of a nanosecond version: rounded.
    vi.mocked(getMemory).mockResolvedValueOnce(
      memory("Refunds within 30 days", HASH_READ, {
        version: 1765000000000000000,
        version_text: "1765000000000000123",
      }),
    );
    vi.mocked(getMemory).mockResolvedValue(
      memory("Refunds within 14 days", HASH_NOW, { version: 1765000000000000000, version_text: "1765000000000000999" }),
    );
    const box = await open("Refunds within 30 days");
    await choose(box, "Needs a correction");
    // A report says what is wrong: nothing is sent without the words.
    expect(record(box)).toBeDisabled();
    await userEvent.click(problemField(box));
    await userEvent.paste(words);
    return box;
  };

  // Fails when the report names another version or hash than the read on screen served (a
  // rounded number, or a later read's), when the review is recorded without the report or
  // before it, or when the report is filed for another result.
  it("a correction request files a report on the reviewed hash", async () => {
    const order: string[] = [];
    vi.mocked(reportCorrection).mockImplementation(async () => {
      order.push("report");
      return { report_id: "r-1", state: "open" };
    });
    vi.mocked(reviewStewardship).mockImplementation(async () => {
      order.push("review");
      return { item: item("refund-window", { state: "correction_requested" }) };
    });
    const box = await requestCorrection(`  ${PROBLEM} `);
    await userEvent.click(record(box));
    await waitFor(() =>
      expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "correction_requested", HASH_READ),
    );
    expect(vi.mocked(reportCorrection).mock.calls).toEqual([
      [SCOPE, TARGET, { kind: "memory", version: "1765000000000000123", sha256: HASH_READ }, PROBLEM],
    ]);
    expect(order).toEqual(["report", "review"]);
    expect(getMemory).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when a review is recorded after its report was refused, when the refusal is not
  // said, or when a report refused because the content changed leaves the old text on screen.
  it("a refused report records no review and shows the refusal", async () => {
    vi.mocked(reportCorrection).mockRejectedValueOnce(
      refused("an erasure is running for this namespace; retry after it finishes", 409, "ERASURE_RUNNING"),
    );
    const box = await requestCorrection(PROBLEM);
    await userEvent.click(record(box));
    expect(await within(box).findByRole("alert")).toHaveTextContent(/an erasure is running for this namespace/i);
    expect(reviewStewardship).not.toHaveBeenCalled();
    // The words stay for the next try. A memory written since the read refuses the report:
    // the dialog reads it again, as after a refused review.
    expect(problemField(box)).toHaveValue(PROBLEM);
    vi.mocked(reportCorrection).mockRejectedValueOnce(
      refused("memory 'refund-window' is not the version you read; read it again", 409, "PRECONDITION_FAILED"),
    );
    await userEvent.click(record(box));
    expect(await within(box).findByText("Refunds within 14 days")).toBeVisible();
    expect(within(box).queryByText("Refunds within 30 days")).toBeNull();
    expect(within(box).getByRole("alert")).toHaveTextContent(
      "This content changed while you were reading. Read it again, then record your review.",
    );
    for (const radio of within(box).getAllByRole("radio")) expect(radio).not.toBeChecked();
    expect(reviewStewardship).not.toHaveBeenCalled();
    // The next request names the write read now.
    vi.mocked(reportCorrection).mockResolvedValue({ report_id: "r-2", state: "open" });
    await choose(box, "Needs a correction");
    await userEvent.click(record(box));
    await waitFor(() =>
      expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "correction_requested", HASH_NOW),
    );
    expect(reportCorrection).toHaveBeenLastCalledWith(
      SCOPE,
      TARGET,
      { kind: "memory", version: "1765000000000000999", sha256: HASH_NOW },
      PROBLEM,
    );
  });

  // Fails when words the reviewer used before, whose report is resolved or dismissed, record
  // a review that has no open report, or when an earlier report that is still open, or
  // other words, stop the review.
  it("a closed earlier report in the same words records no review and asks what is wrong now", async () => {
    const CLOSED =
      "A report you filed in these words before is closed. Nothing was recorded: say what is wrong now in other words to file a new report.";
    vi.mocked(reportCorrection).mockResolvedValueOnce({ report_id: "r-1", state: "resolved" });
    const box = await requestCorrection(PROBLEM);
    await userEvent.click(record(box));
    expect(await within(box).findByRole("alert")).toHaveTextContent(CLOSED);
    expect(reviewStewardship).not.toHaveBeenCalled();
    // The text read and the words stay, for the reviewer to say what is wrong now.
    expect(within(box).getByText("Refunds within 30 days")).toBeVisible();
    expect(problemField(box)).toHaveValue(PROBLEM);
    vi.mocked(reportCorrection).mockResolvedValueOnce({ report_id: "r-1", state: "dismissed" });
    await userEvent.click(record(box));
    await waitFor(() => expect(reportCorrection).toHaveBeenCalledTimes(2));
    expect(await within(box).findByRole("alert")).toHaveTextContent(CLOSED);
    await waitFor(() => expect(record(box)).toBeEnabled());
    expect(reviewStewardship).not.toHaveBeenCalled();
    // Other words name another report. One that is still open, here taken by a maintainer,
    // is the report of this review.
    const NOW = "The window is 14 days, and the price list it names was replaced.";
    vi.mocked(reportCorrection).mockResolvedValueOnce({ report_id: "r-2", state: "taken" });
    await userEvent.clear(problemField(box));
    await userEvent.paste(NOW);
    await userEvent.click(record(box));
    await waitFor(() =>
      expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "correction_requested", HASH_READ),
    );
    expect(reportCorrection).toHaveBeenLastCalledWith(
      SCOPE,
      TARGET,
      { kind: "memory", version: "1765000000000000123", sha256: HASH_READ },
      NOW,
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when the field a correction request adds has no name a screen reader reads.
  it("the field for what needs correcting passes axe", async () => {
    await requestCorrection(PROBLEM);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a server that serves no reports leaves a reviewer with an error and no review
  // to record, records a review in the press that asked for a report, or shows the earlier
  // sentence on a server that files reports.
  it("keeps the earlier wording when the server lacks reports", async () => {
    vi.mocked(reportCorrection).mockRejectedValueOnce(new ApiError({ status: 404, message: "Not Found" }));
    const box = await requestCorrection(PROBLEM);
    const correction = within(box).getByRole("radio", { name: "Needs a correction" });
    expect(correction).not.toHaveAccessibleDescription(EARLIER);
    await userEvent.click(record(box));
    await waitFor(() => expect(correction).toHaveAccessibleDescription(EARLIER));
    expect(within(box).getByRole("status")).toHaveTextContent(
      "Reports are not available on this deployment yet. Nothing was recorded: a review can still be recorded without one.",
    );
    expect(within(box).queryByRole("textbox")).toBeNull();
    expect(reviewStewardship).not.toHaveBeenCalled();
    // The earlier flow: the review alone, of the text on screen.
    expect(correction).toBeChecked();
    await userEvent.click(record(box));
    await waitFor(() =>
      expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "correction_requested", HASH_READ),
    );
    expect(reportCorrection).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when the report's own 404, a memory that is gone or that the caller cannot read,
  // is taken for a server without reports, so the next press records a review with no report.
  it("a memory that is gone is not taken for a server without reports", async () => {
    vi.mocked(reportCorrection).mockRejectedValueOnce(
      refused("memory 'refund-window' was not found", 404, "RESOURCE_NOT_FOUND"),
    );
    const box = await requestCorrection(PROBLEM);
    await userEvent.click(record(box));
    expect(await within(box).findByRole("alert")).toHaveTextContent(/refund-window/);
    expect(within(box).queryByRole("status")).toBeNull();
    expect(problemField(box)).toHaveValue(PROBLEM);
    expect(within(box).getByRole("radio", { name: "Needs a correction" })).not.toHaveAccessibleDescription(EARLIER);
    expect(reviewStewardship).not.toHaveBeenCalled();
  });

  // Fails when a confirm reads as a record only, so a reviewer does not know the memory
  // will read verified by them, or when a non-confirm hides that it removes a verification.
  it("confirm says it also verifies", async () => {
    seed("writer");
    vi.mocked(getMemory).mockResolvedValue(
      memory("Refunds within 30 days", HASH_READ, { verification: "human", verified_by: "human:bo@example.com" }),
    );
    vi.mocked(getStewardship).mockResolvedValue({
      found: true,
      item: item("refund-window"),
      reviews: [
        { reviewed_by: "human:bo@example.com", reviewed_at: "2026-09-18T09:00:00Z", result: "confirmed" },
        {
          reviewed_by: "<erased>",
          reviewed_at: "2026-06-18T09:00:00Z",
          result: "needs_evidence",
          of_current_content: false,
        },
      ],
    });
    const box = await open("Refunds within 30 days");
    expect(within(box).getByRole("radio", { name: "Still right" })).toHaveAccessibleDescription(
      "Records your review of this content and marks the memory verified by you.",
    );
    expect(within(box).getByRole("radio", { name: "Needs a correction" })).toHaveAccessibleDescription(
      /removes its verification\. What you write below is filed as a report/,
    );
    expect(within(box).getByRole("radio", { name: "Needs evidence" })).toHaveAccessibleDescription(
      /removes its verification\. A review holds no text/,
    );
    expect(
      within(box).getByText(
        "Verify attests the content. A review also records the result and sets the next review date.",
      ),
    ).toBeVisible();
    expect(within(box).getByText("Verified by bo@example.com.")).toBeVisible();
    const history = within(within(box).getByRole("list", { name: "Reviews" })).getAllByRole("listitem");
    expect(history[0]).toHaveTextContent(/^Confirmed by bo@example\.com, /);
    expect(history[0]).not.toHaveTextContent("of earlier content");
    expect(history[1]).toHaveTextContent(/^Needs evidence by a removed account, .* · of earlier content$/);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a state reads as a failure or as a pass: overdue is about attention, and a
  // current review says nothing about truth.
  it("no tone is danger or success", async () => {
    for (const state of Object.keys(STATE_LABEL)) expect(["neutral", "info", "warning"]).toContain(stateTone(state));
    expect(stateTone("due")).toBe("info");
    for (const state of ["overdue", "out_of_date", "correction_requested", "needs_evidence"])
      expect(stateTone(state)).toBe("warning");
    for (const state of ["current", "never_reviewed", "missing", "a-state-this-build-lacks"])
      expect(stateTone(state)).toBe("neutral");
    seed("viewer");
    vi.mocked(listStewardship).mockResolvedValue({
      ...LIST,
      items: Object.keys(STATE_LABEL).map((state) => item(`k-${state}`, { state })),
    });
    const { container } = render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(within(table).getByText("Overdue")).toBeVisible();
    expect(within(table).getByText("Up to date")).toBeVisible();
    expect(container.querySelector('[data-state="danger"], [data-state="success"]')).toBeNull();
    expect(container.innerHTML).not.toMatch(/danger|success/);
  });

  // Fails when a token that is no person is offered a review the server answers 403.
  it("a service administrator cannot review", async () => {
    seed("admin");
    act(() => useStore.setState({ whoami: { ...person, is_service_account: true } }));
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    const entry = await screen.findByRole("menuitem", { name: "Review…" });
    expect(entry).toHaveAttribute("aria-disabled", "true");
    expect(entry).toHaveAccessibleDescription("A review needs an authenticated person.");
    await userEvent.click(entry);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(getMemory).not.toHaveBeenCalled();
    expect(reviewStewardship).not.toHaveBeenCalled();
    // An admin's own controls stay theirs.
    expect(screen.getByRole("menuitem", { name: "Change steward…" })).not.toHaveAttribute("aria-disabled");
  });

  // Fails when a deployment with sign-in off offers a review: its calls carry no principal,
  // which the server answers 403 as it does a service account.
  it("with sign-in off nobody can review", async () => {
    act(() => {
      useStore.setState({ identity, whoami: { authenticated: false }, myNamespaces: [], inspectedMemoryKey: null });
    });
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    const entry = await screen.findByRole("menuitem", { name: "Review…" });
    expect(entry).toHaveAttribute("aria-disabled", "true");
    expect(entry).toHaveAccessibleDescription("A review needs an authenticated person.");
    await userEvent.click(entry);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(getMemory).not.toHaveBeenCalled();
    // The operator's other controls stay theirs.
    expect(screen.getByRole("menuitem", { name: "Change steward…" })).not.toHaveAttribute("aria-disabled");
  });

  // Fails when the single user of a server only this machine reaches, whose review the
  // server takes with sign-in off, is not offered one.
  it("with sign-in off the single user of a local server reviews", async () => {
    vi.mocked(isSingleUser).mockReturnValue(true);
    try {
      act(() => {
        useStore.setState({
          identity,
          whoami: { authenticated: false, subject: "you" },
          myNamespaces: [],
          inspectedMemoryKey: null,
        });
      });
      render(<StewardshipPanel />);
      await screen.findByRole("table", { name: "Stewardship" });
      await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
      const entry = await screen.findByRole("menuitem", { name: "Review…" });
      expect(entry).not.toHaveAttribute("aria-disabled");
    } finally {
      vi.mocked(isSingleUser).mockReturnValue(false);
    }
  });

  // Fails when a viewer is offered the review, or an unavailable item is offered one.
  it("a viewer sees what a review needs, and an unavailable item offers none", async () => {
    seed("viewer");
    render(<StewardshipPanel />);
    await screen.findByRole("table", { name: "Stewardship" });
    await userEvent.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    const entry = await screen.findByRole("menuitem", { name: "Review…" });
    expect(entry).toHaveAttribute("aria-disabled", "true");
    expect(entry).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    await userEvent.keyboard("{Escape}");
    await userEvent.click(screen.getByRole("button", { name: "Actions for old-runbook" }));
    await screen.findByRole("menuitem", { name: "End stewardship" });
    expect(screen.queryByRole("menuitem", { name: "Review…" })).toBeNull();
  });

  // Fails when the review columns are dropped, or the State filter runs in the browser.
  it("lists the last and next review, and filters by state on the server", async () => {
    seed("writer");
    vi.mocked(listStewardship).mockResolvedValue({
      ...LIST,
      items: [
        item("refund-window", {
          state: "due",
          next_review_at: "2031-03-05T09:00:00Z",
          last_review: {
            reviewed_by: "human:ana@example.com",
            reviewed_at: "2030-12-05T09:00:00Z",
            result: "confirmed",
          },
        }),
        item("sla-hours"),
      ],
    });
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers.slice(0, 6)).toEqual(["Item", "Steward", "State", "Last review", "Next review", "Problems"]);
    const row = within(table).getByRole("row", { name: /refund-window/ });
    expect(row).toHaveTextContent("Due soon");
    expect(row).toHaveTextContent(/Confirmed, Dec 5, 2030/);
    expect(row).toHaveTextContent("by ana@example.com");
    expect(row).toHaveTextContent(/Mar 5, 2031/);
    const group = screen.getByRole("group", { name: "State" });
    expect(
      within(group)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Changed since review", "Overdue", "Due soon", "Up to date"]);
    await userEvent.click(within(group).getByRole("button", { name: "Overdue" }));
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(2));
    expect(vi.mocked(listStewardship).mock.calls[1][1]).toMatchObject({ states: ["overdue"] });
    await userEvent.click(within(group).getByRole("button", { name: "Due soon" }));
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(3));
    expect(vi.mocked(listStewardship).mock.calls[2][1]).toMatchObject({ states: ["overdue", "due"] });
    expect(within(group).getByRole("button", { name: "Overdue" })).toHaveAttribute("aria-pressed", "true");
  });
});
