import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import {
  foldReports,
  getReport,
  listReports,
  type ReportFold,
  type ReportList,
  type ReportRow,
  type ReportTarget,
} from "../../api/reports";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ReportsPanel } from "./Reports";

vi.mock("../../api/reports", () => ({
  listReports: vi.fn(),
  foldReports: vi.fn(),
  getReport: vi.fn(),
  submitReport: vi.fn(),
}));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
}));

// The case that draws every row the server answers renders two hundred table rows in jsdom,
// past the 5 s default on a loaded host.
vi.setConfig({ testTimeout: 30_000 });

const TAB = "/admin/review_queue?tab=reports";
const identity = { org: "acme", namespace: "team", agent: "loom-ui" };
const SCOPE = { org: "acme", namespace: "team" };
const OPEN = ["open", "taken", "needs_evidence"];
const CUT = "Showing the 200 revisions reported most recently; narrow the filters to see the rest";
const WAITS = "Not available until the upgrade finishes";
const FILTER_WAITS = "This filter is not available until the upgrade finishes";
const WITHHELD = "A document that is not shown to you";
// A memory version above 2^53, and the time its row was written.
const VERSION = "1765432109876543211";
const WRITTEN = new Date(1765432109876).toISOString();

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
function seed(role: "admin" | "writer") {
  act(() => {
    useStore.setState({ identity, whoami: person, myNamespaces: [member(role)], inspectedMemoryKey: null });
  });
}

const report = (id: string, over: Partial<ReportRow> = {}): ReportRow => ({
  report_id: id,
  version: 1,
  kind: "incorrect",
  state: "open",
  target_kind: "memory",
  target_key: `key-of-${id}`,
  target_version_text: VERSION,
  reporter: "ana@example.com",
  assignee: "",
  created_at: "2026-11-02T10:00:00Z",
  updated_at: "2026-11-03T10:00:00Z",
  ...over,
});
const target = (over: Partial<ReportTarget> = {}): ReportTarget => ({
  target_kind: "memory",
  target_key: "refund-window",
  target_version_text: VERSION,
  target_agent: "docs-bot",
  target_user_id: "-",
  target_session_id: "-",
  report_count: 3,
  reporter_count: 2,
  run_count: 1,
  last_reported_at: "2026-11-03T10:00:00Z",
  ...over,
});
const FOLD: ReportFold = {
  targets: [
    target({ report_count: 7, reporter_count: 5, run_count: 3 }),
    target({
      target_kind: "document",
      target_key: "handbook/refunds.md",
      target_version_text: "4",
      target_agent: "",
      target_user_id: "",
      target_session_id: "",
      report_count: 6,
      reporter_count: 4,
      run_count: 2,
    }),
  ],
  truncated: false,
};
const LIST: ReportList = { reports: [report("rep-1"), report("rep-2")], truncated: false };

const refused = (status: number, code: string, message: string) => new ApiError({ status, code, message });
const lastList = () => vi.mocked(listReports).mock.calls.at(-1)?.[1];
const lastFold = () => vi.mocked(foldReports).mock.calls.at(-1)?.[1];
const button = (name: string) => screen.getByRole("button", { name });
const view = (name: "List" | "By revision") =>
  within(screen.getByRole("group", { name: "Reports view" })).getByRole("button", { name });
const folded = () => screen.findByRole("table", { name: "Reports by revision" });
const listed = () => screen.findByRole("table", { name: "Reports" });
const bodyRows = (table: HTMLElement) => within(table).getAllByRole("row").slice(1);
/** A row's cells under the table's headings, by heading. */
function cells(table: HTMLElement, tr: HTMLElement): Record<string, HTMLElement> {
  const headings = within(table)
    .getAllByRole("columnheader")
    .map((th) => th.textContent ?? "");
  const row = within(tr).getAllByRole("cell");
  return Object.fromEntries(headings.map((heading, i) => [heading, row[i]]));
}
/** What a row says under each heading named: the table repeats a heading inside its cell for a narrow screen. */
const said = (row: Record<string, HTMLElement>, ...headings: string[]) =>
  headings.map((heading) => (row[heading].textContent ?? "").slice(heading.length));
const COUNTS = ["Reports", "Reporters", "Runs"];

/** The panel on its list, then "By revision" pressed. */
async function openFold() {
  render(
    <main id="main">
      <h1>Review queue</h1>
      <ReportsPanel />
    </main>,
  );
  await listed();
  await userEvent.click(view("By revision"));
}

beforeEach(() => {
  window.history.replaceState(null, "", TAB);
  resetNamespaceRoleCache();
  for (const call of [listReports, foldReports, getReport]) vi.mocked(call).mockReset();
  vi.mocked(listReports).mockResolvedValue(LIST);
  vi.mocked(foldReports).mockResolvedValue(FOLD);
  seed("admin");
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
});

describe("the Reports tab by revision", () => {
  // Fails when a count is under the wrong heading, a row is reordered, or the view asks
  // for less than the server's 200.
  it("shows the counts of each reported revision", async () => {
    await openFold();
    const table = await folded();
    const [memory, document] = bodyRows(table).map((tr) => cells(table, tr));
    expect(vi.mocked(foldReports).mock.calls[0][0]).toEqual(SCOPE);
    expect(lastFold()).toMatchObject({ states: OPEN, kinds: [], limit: 200, assignedToMe: false });
    expect(within(memory.Item).getByRole("button")).toHaveTextContent("refund-window");
    // The memory row the reports are about: its agent, and no user or session of "-".
    expect(memory.Item).toHaveTextContent("docs-bot");
    expect(memory.Item).not.toHaveTextContent(/user|session/);
    expect(said(memory, ...COUNTS)).toEqual(["7", "5", "3"]);
    expect(within(document.Item).getByRole("button")).toHaveTextContent("handbook/refunds.md");
    expect(document.Revision).toHaveTextContent("Revision 4");
    expect(said(document, ...COUNTS)).toEqual(["6", "4", "2"]);
    expect(within(memory["Last report"]).getByText(/./, { selector: "time" })).toHaveAttribute(
      "dateTime",
      "2026-11-03T10:00:00.000Z",
    );
    expect(view("By revision")).toHaveAttribute("aria-pressed", "true");
    expect(view("List")).toHaveAttribute("aria-pressed", "false");
  });

  // Fails when a user or a session the server names is not shown beside the key.
  it("names the memory row the reports are about", async () => {
    vi.mocked(foldReports).mockResolvedValue({
      targets: [target({ target_user_id: "ana", target_session_id: "s-7" })],
    });
    await openFold();
    const table = await folded();
    const [row] = bodyRows(table).map((tr) => cells(table, tr));
    expect(row.Item).toHaveTextContent("docs-bot");
    expect(row.Item).toHaveTextContent("user ana");
    expect(row.Item).toHaveTextContent("session s-7");
  });

  // Fails when the kind, the key or the revision is not sent, when a filter in force is
  // dropped from the call, when the opened list holds another number of reports than the
  // row said, or when Clear filters leaves the revision in force.
  it("opens the reports of one revision", async () => {
    vi.mocked(foldReports).mockResolvedValue({ targets: [target({ report_count: 3 })] });
    vi.mocked(listReports).mockImplementation(async (_id, opts) =>
      opts.targetVersion ? { reports: ["a", "b", "c"].map((id) => report(id)) } : LIST,
    );
    render(
      <main id="main">
        <h1>Review queue</h1>
        <ReportsPanel />
      </main>,
    );
    await listed();
    await userEvent.click(button("Resolved"));
    await userEvent.click(button("Outdated"));
    await userEvent.click(view("By revision"));
    const table = await folded();
    expect(cells(table, bodyRows(table)[0]).Reports).toHaveTextContent("3");
    await userEvent.click(within(table).getByRole("button", { name: "refund-window" }));
    expect(bodyRows(await listed())).toHaveLength(3);
    expect(lastList()).toMatchObject({
      states: [...OPEN, "resolved"],
      kinds: ["outdated"],
      targetKind: "memory",
      targetKey: "refund-window",
      targetVersion: VERSION,
      limit: 200,
    });
    expect(view("List")).toHaveAttribute("aria-pressed", "true");
    // The chip names the item and the revision; removing it returns the other filters.
    const remove = button("Remove the revision filter");
    expect(remove.parentElement).toHaveTextContent(/^refund-window, /);
    // The button pressed left with its table: the focus is on the page's heading.
    expect(screen.getByRole("heading", { name: "Review queue" })).toHaveFocus();
    await userEvent.click(remove);
    await waitFor(() => expect(lastList()?.targetVersion).toBeUndefined());
    expect(lastList()).toMatchObject({ states: [...OPEN, "resolved"], kinds: ["outdated"] });
    expect(lastList()?.targetKind).toBeUndefined();
    expect(lastList()?.targetKey).toBeUndefined();
    expect(screen.queryByRole("button", { name: "Remove the revision filter" })).toBeNull();
    // Clear filters drops the revision too: opened again, its list holds no report.
    vi.mocked(listReports).mockImplementation(async (_id, opts) => (opts.targetVersion ? { reports: [] } : LIST));
    await userEvent.click(view("By revision"));
    await userEvent.click(within(await folded()).getByRole("button", { name: "refund-window" }));
    await userEvent.click(await screen.findByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(lastList()?.targetVersion).toBeUndefined());
    expect(lastList()).toMatchObject({ states: OPEN, kinds: [] });
    expect(screen.queryByRole("button", { name: "Remove the revision filter" })).toBeNull();
  });

  // Fails when an address that names another item leaves the opened revision in force.
  it("drops the opened revision when the address names another item", async () => {
    await openFold();
    await userEvent.click(within(await folded()).getByRole("button", { name: "refund-window" }));
    await listed();
    expect(lastList()?.targetVersion).toBe(VERSION);
    act(() => {
      window.history.pushState(null, "", `${TAB}&key=other-item`);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() => expect(lastList()).toMatchObject({ targetKey: "other-item" }));
    expect(lastList()?.targetVersion).toBeUndefined();
    expect(lastList()?.targetKind).toBeUndefined();
    expect(screen.queryByRole("button", { name: "Remove the revision filter" })).toBeNull();
  });

  // Fails when the fold is sent other filters than the list was.
  it("reads the fold under the filters in force", async () => {
    window.history.replaceState(null, "", `${TAB}&key=refund-window`);
    render(<ReportsPanel />);
    await listed();
    await userEvent.click(button("Resolved"));
    await userEvent.click(button("Missing"));
    await userEvent.click(button("Assigned to me"));
    await waitFor(() => expect(lastList()).toMatchObject({ assignedToMe: true, kinds: ["missing"] }));
    const lists = vi.mocked(listReports).mock.calls.length;
    await userEvent.click(view("By revision"));
    await folded();
    const { signal: _list, ...list } = lastList() ?? {};
    const { signal: _fold, ...fold } = lastFold() ?? {};
    expect(fold).toEqual({
      states: [...OPEN, "resolved"],
      kinds: ["missing"],
      targetKey: "refund-window",
      assignedToMe: true,
      filedByMe: false,
      limit: 200,
    });
    expect(fold).toEqual(Object.fromEntries(Object.entries(list).filter(([, value]) => value !== undefined)));
    // A filter changed under the view reads the fold again, and not the list it replaces.
    await userEvent.click(button("Missing"));
    await waitFor(() => expect(lastFold()).toMatchObject({ kinds: [] }));
    expect(foldReports).toHaveBeenCalledTimes(2);
    expect(listReports).toHaveBeenCalledTimes(lists);
  });

  // Fails when the fold counts every report under a chip that says it counts the caller's
  // own, or keeps the filter after the chip went off.
  it("the fold is asked under Filed by me", async () => {
    render(<ReportsPanel />);
    await listed();
    await userEvent.click(button("Filed by me"));
    await waitFor(() => expect(lastList()).toMatchObject({ filedByMe: true }));
    await userEvent.click(view("By revision"));
    await folded();
    expect(lastFold()).toMatchObject({ filedByMe: true, assignedToMe: false });
    await userEvent.click(button("Filed by me"));
    await waitFor(() => expect(lastFold()).toMatchObject({ filedByMe: false }));
  });

  // Fails when the row does not show the time the version was written, or the list is
  // asked for a version a number rounded.
  it("keeps a memory version exact", async () => {
    await openFold();
    const table = await folded();
    const memory = cells(table, bodyRows(table)[0]);
    expect(within(memory.Revision).getByText(/./, { selector: "time" })).toHaveAttribute("dateTime", WRITTEN);
    expect(memory.Revision).not.toHaveTextContent(VERSION);
    await userEvent.click(within(table).getByRole("button", { name: "refund-window" }));
    await listed();
    expect(lastList()?.targetVersion).toBe(VERSION);
    expect(String(Number(VERSION))).not.toBe(VERSION);
  });

  // Fails when a cut fold shows no line, or a whole fold shows one.
  it("says when the fold was cut", async () => {
    vi.mocked(foldReports).mockResolvedValue({ ...FOLD, truncated: true });
    await openFold();
    await folded();
    expect(screen.getByText(CUT)).toBeVisible();
    cleanup();
    vi.mocked(foldReports).mockResolvedValue(FOLD);
    await openFold();
    await folded();
    expect(screen.queryByText(CUT)).toBeNull();
  });

  // Fails when the row is a button, shows an address or a revision, or a press reads the
  // list.
  it("opens no list for a row with no address", async () => {
    vi.mocked(foldReports).mockResolvedValue({
      targets: [
        target({
          target_kind: "document",
          target_key: "",
          target_version_text: "0",
          target_agent: "",
          report_count: 2,
          reporter_count: 2,
          run_count: 0,
        }),
      ],
    });
    await openFold();
    const table = await folded();
    const [tr] = bodyRows(table);
    const row = cells(table, tr);
    expect(row.Item).toHaveTextContent(WITHHELD);
    expect(within(tr).queryByRole("button")).toBeNull();
    expect(said(row, "Revision")).toEqual(["—"]);
    // Its counts are shown: no report names a run, which reads 0.
    expect(said(row, ...COUNTS)).toEqual(["2", "2", "0"]);
    const lists = vi.mocked(listReports).mock.calls.length;
    await userEvent.click(within(row.Item).getByText(WITHHELD));
    expect(listReports).toHaveBeenCalledTimes(lists);
    expect(view("By revision")).toHaveAttribute("aria-pressed", "true");
  });

  // Fails when one of two rows the server answered apart is dropped or merged.
  it("shows two rows that share an item and a revision", async () => {
    // Two copies of one document, which the server folds apart and addresses alike.
    const copy = target({
      target_kind: "document",
      target_key: "handbook/refunds.md",
      target_version_text: "4",
      target_agent: "",
      target_user_id: "",
      target_session_id: "",
    });
    vi.mocked(foldReports).mockResolvedValue({
      targets: [
        { ...copy, report_count: 5 },
        { ...copy, report_count: 1 },
      ],
    });
    await openFold();
    const table = await folded();
    const rows = bodyRows(table).map((tr) => cells(table, tr));
    expect(rows.map((row) => said(row, "Item", "Revision", "Reports"))).toEqual([
      ["handbook/refunds.md", "Revision 4", "5"],
      ["handbook/refunds.md", "Revision 4", "1"],
    ]);
  });

  // Fails when the list a server one release behind answered is drawn as a fold, or the
  // switch goes away.
  it("says the view waits for the upgrade", async () => {
    vi.mocked(foldReports).mockResolvedValue({
      targets: [],
      ignored_args: ["group_by"],
      // What that server answered in the fold's place.
      ...{ reports: [report("flat-1")] },
    });
    await openFold();
    expect(await screen.findByText(WAITS)).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText("key-of-flat-1")).toBeNull();
    expect(screen.queryByText("No reported revisions")).toBeNull();
    await userEvent.click(view("List"));
    expect(bodyRows(await listed())).toHaveLength(2);
  });

  // Fails when the reports of every revision are drawn under the revision's chip, or no
  // line says why the filter went.
  it("says the revision filter waits for the upgrade", async () => {
    vi.mocked(listReports).mockImplementation(async (_id, opts) =>
      opts.targetVersion
        ? { reports: [report("unfiltered")], ignored_args: ["target_version"] }
        : { reports: [report("rep-3")] },
    );
    await openFold();
    await userEvent.click(within(await folded()).getByRole("button", { name: "refund-window" }));
    expect(await screen.findByText(FILTER_WAITS)).toHaveAttribute("role", "status");
    expect(await screen.findByText("key-of-rep-3")).toBeVisible();
    expect(screen.queryByText("key-of-unfiltered")).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove the revision filter" })).toBeNull();
    expect(lastList()?.targetVersion).toBeUndefined();
  });

  // Fails when the opened revision still filters the fold, or the list after it.
  it("returns to every revision when By revision is chosen again", async () => {
    await openFold();
    await userEvent.click(within(await folded()).getByRole("button", { name: "refund-window" }));
    await listed();
    expect(button("Remove the revision filter")).toBeVisible();
    await userEvent.click(view("By revision"));
    await folded();
    expect(foldReports).toHaveBeenCalledTimes(2);
    expect(lastFold()).not.toHaveProperty("targetVersion");
    expect(lastFold()).not.toHaveProperty("targetKind");
    expect(lastFold()?.targetKey).toBeUndefined();
    expect(screen.queryByRole("button", { name: "Remove the revision filter" })).toBeNull();
    // Pressed again on the view itself, it reads the fold again.
    await userEvent.click(view("By revision"));
    await waitFor(() => expect(foldReports).toHaveBeenCalledTimes(3));
    await userEvent.click(view("List"));
    await listed();
    expect(lastList()?.targetVersion).toBeUndefined();
  });

  // Fails when either state is a blank table, or the two read the same.
  it("tells an empty fold from a filtered one", async () => {
    vi.mocked(foldReports).mockResolvedValue({ targets: [] });
    await openFold();
    expect(await screen.findByText("No reported revisions")).toBeVisible();
    expect(screen.getByText(/A report of missing knowledge names no item and is in the list\./)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    await userEvent.click(button("Resolved"));
    const clear = await screen.findByRole("button", { name: "Clear filters" });
    expect(screen.queryByText("No reported revisions")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    await userEvent.click(clear);
    expect(await screen.findByText("No reported revisions")).toBeVisible();
    expect(lastFold()).toMatchObject({ states: OPEN, kinds: [] });
    expect(view("By revision")).toHaveAttribute("aria-pressed", "true");
  });

  // Fails when a caller the list is offered to is not offered the view, or the view checks
  // a role of its own: the server folds a caller's own reports.
  it.each<["admin" | "writer", boolean]>([
    ["admin", false],
    ["writer", true],
  ])("is offered to every caller the list is offered to: %s", async (role, heading) => {
    seed(role);
    await openFold();
    expect(bodyRows(await folded())).toHaveLength(2);
    expect(foldReports).toHaveBeenCalledTimes(1);
    expect(screen.queryAllByRole("heading", { name: "Reports you filed" })).toHaveLength(heading ? 1 : 0);
  });

  // Fails on any violation, such as a switch with no name or a row button with none.
  it("has no accessibility violation", async () => {
    const { container } = render(<ReportsPanel />);
    await listed();
    await userEvent.click(view("By revision"));
    await folded();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Chaos. Fails when no failure and Retry are shown, when a zero or an empty state is
  // shown, when "List" no longer opens the list, or when Retry does not read once more.
  it("keeps the list usable when the fold cannot be read", async () => {
    vi.mocked(foldReports).mockRejectedValue(refused(503, "BACKEND_UNAVAILABLE", "the store is away"));
    await openFold();
    expect(await screen.findByText("Couldn't load reports by revision")).toBeVisible();
    expect(screen.queryByText("No reported revisions")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText("0")).toBeNull();
    expect(screen.getByRole("group", { name: "Report filters" })).toBeVisible();
    await userEvent.click(view("List"));
    expect(bodyRows(await listed())).toHaveLength(2);
    await userEvent.click(view("By revision"));
    expect(await screen.findByText("Couldn't load reports by revision")).toBeVisible();
    const reads = vi.mocked(foldReports).mock.calls.length;
    vi.mocked(foldReports).mockResolvedValue(FOLD);
    await userEvent.click(button("Retry"));
    expect(bodyRows(await folded())).toHaveLength(2);
    expect(foldReports).toHaveBeenCalledTimes(reads + 1);
  });

  // Fails when a refusal that "Assigned to me" caused stays on screen with the filter on,
  // where Retry is refused again: the server resolves the caller's person only for that
  // filter, and the fold read without it is still the caller's.
  it("turns the assignment filter off when the server refuses the fold with it", async () => {
    const words = "the token names no person";
    vi.mocked(foldReports).mockImplementation(async (_id, opts) => {
      if (opts.assignedToMe) throw refused(403, "AUTH_INSUFFICIENT", words);
      return FOLD;
    });
    await openFold();
    await folded();
    await userEvent.click(button("Assigned to me"));
    expect(await screen.findByText(new RegExp(words))).toHaveAttribute("role", "status");
    expect(bodyRows(await folded())).toHaveLength(2);
    expect(button("Assigned to me")).toHaveAttribute("aria-pressed", "false");
    expect(lastFold()).toMatchObject({ assignedToMe: false });
    expect(screen.queryByText("Couldn't load reports by revision")).toBeNull();
    expect(view("By revision")).toHaveAttribute("aria-pressed", "true");
    // As in the list: the person's next filter clears the line.
    await userEvent.click(button("Missing"));
    await waitFor(() => expect(screen.queryByText(new RegExp(words))).toBeNull());
  });

  // Stress. Fails when a row is missing, a count differs from the one served, or the fold
  // is read more than once.
  it("renders two hundred folded rows", async () => {
    const targets = Array.from({ length: 200 }, (_, i) =>
      target({ target_key: `item-${i}`, report_count: 1000 + i, reporter_count: 400 + i, run_count: i }),
    );
    vi.mocked(foldReports).mockResolvedValue({ targets, truncated: true });
    const { container } = render(<ReportsPanel />);
    await listed();
    await userEvent.click(view("By revision"));
    await folded();
    // The rows are counted by their open buttons: a query by role walks every element of
    // the table for each match.
    const opens = () => container.querySelectorAll<HTMLElement>("[data-row-open]");
    expect(opens()).toHaveLength(50);
    for (const shown of [100, 150, 200]) {
      await userEvent.click(screen.getByText("Show 50 more"));
      await waitFor(() => expect(opens()).toHaveLength(shown));
    }
    expect(screen.queryByText("Show 50 more")).toBeNull();
    const rows = [...container.querySelectorAll("tbody tr")].map((tr) =>
      [...tr.querySelectorAll("td")].map((td) => td.textContent ?? ""),
    );
    expect(rows).toHaveLength(200);
    rows.forEach((row, i) => {
      expect(row[0]).toContain(`item-${i}`);
      expect(row.slice(2, 5)).toEqual([
        `Reports${(1000 + i).toLocaleString("en-US")}`,
        `Reporters${400 + i}`,
        `Runs${i}`,
      ]);
    });
    expect(screen.getByText(CUT)).toBeVisible();
    expect(foldReports).toHaveBeenCalledTimes(1);
  });
});
