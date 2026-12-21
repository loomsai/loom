import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getRevisionRuns, type MyNamespaceEntry, type RevisionRunsResponse, type WhoAmI } from "../../api";
import { listCorrections } from "../../api/corrections";
import { getReport, listReports, updateReport, type ReportDetail } from "../../api/reports";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { ReportDrawer } from "./ReportDrawer";
import { ReportsPanel } from "./Reports";

vi.mock("../../api/reports", () => ({
  listReports: vi.fn(),
  getReport: vi.fn(),
  submitReport: vi.fn(),
  updateReport: vi.fn(),
}));
// The opened report lists its corrections: none, unless a case says otherwise.
vi.mock("../../api/corrections", () => ({ listCorrections: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
  // The read of the panel "Runs of this revision" loads when its fold first opens.
  getRevisionRuns: vi.fn(),
}));

const TAB = "/admin/review_queue?tab=reports";
const query = (key: string) => new URLSearchParams(window.location.search).get(key);
const SCOPE = { org: "acme", namespace: "team" };
const MISSING = "This report does not exist, or it is not yours.";
const CHANGED = "This item changed after the report was filed.";
const UNREADABLE = "This item was deleted, or you cannot read it.";
const WORDS_UNREADABLE =
  "The reporter's words and the maintainer's reason are not shown while the item cannot be read.";
const WORDS_CHANGED =
  "The reporter's words and the maintainer's reason are not shown: the document changed since the report was filed.";
const REASON_UNREADABLE = "The maintainer's reason is not shown while the item cannot be read.";
/** A memory version: its row's write time in nanoseconds, above what a number holds. */
const VERSION = "1765000000000000123";
const WRITTEN = new Date(1765000000000).toISOString();

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const admin: MyNamespaceEntry = {
  namespace: "team",
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

const report = (id: string, over: Partial<ReportDetail> = {}): ReportDetail => ({
  report_id: id,
  version: 1,
  kind: "incorrect",
  state: "open",
  target_kind: "memory",
  target_key: "refund-window",
  target_version_text: VERSION,
  reporter: "ana@example.com",
  assignee: "",
  created_at: "2026-11-02T10:00:00Z",
  updated_at: "2026-11-03T10:00:00Z",
  target_changed: false,
  problem: "The window is 14 days.",
  target_readable: true,
  target_agent: "support",
  target_user_id: "u-7",
  target_session_id: "s-1",
  ...over,
});
const DOCUMENT: Partial<ReportDetail> = {
  target_kind: "document",
  target_key: "handbook/refunds.md",
  target_version_text: "3",
  target_agent: "",
  target_user_id: "",
  target_session_id: "",
};
const GONE: Partial<ReportDetail> = { target_readable: false, target_changed: true, target_agent: "" };

const onClose = vi.fn();
const onOpen = vi.fn();
/** The dialog of one report as the server answers it, read and drawn. */
async function open(over: Partial<ReportDetail> = {}): Promise<HTMLElement> {
  vi.mocked(getReport).mockResolvedValue({ found: true, report: report("rep-1", over) });
  render(<ReportDrawer {...SCOPE} reportId="rep-1" onClose={onClose} onOpen={onOpen} />);
  const dialog = await screen.findByRole("dialog", { name: "Problem report" });
  await within(dialog).findByText("rep-1");
  return dialog;
}
/** The Reports tab at an address, for what the address opens. */
function tab(at: string) {
  window.history.replaceState(null, "", at);
  return render(<ReportsPanel />);
}
/** What stands under a label of the dialog. */
const under = (dialog: HTMLElement, label: string) => within(dialog).getByText(label).nextElementSibling;

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(listReports).mockReset();
  vi.mocked(getReport).mockReset();
  vi.mocked(listCorrections).mockReset();
  vi.mocked(listCorrections).mockResolvedValue({ items: [] });
  vi.mocked(getRevisionRuns).mockReset();
  vi.mocked(updateReport).mockReset();
  onClose.mockReset();
  onOpen.mockReset();
  vi.mocked(listReports).mockResolvedValue({ reports: [report("rep-1"), report("rep-2")] });
  vi.mocked(getReport).mockImplementation(async (_id, reportId) => ({ found: true, report: report(reportId) }));
  act(() => {
    useStore.setState({
      identity: { ...SCOPE, agent: "loom-ui" },
      whoami: person,
      myNamespaces: [admin],
      inspectedMemoryKey: null,
    });
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
});

describe("one problem report", () => {
  // Fails when the report in the address is ignored on load, or after Back or Forward.
  it("opens the report named in the address", async () => {
    tab(`${TAB}&report=rep-2`);
    const dialog = await screen.findByRole("dialog", { name: "Problem report" });
    expect(await within(dialog).findByText("rep-2")).toBeVisible();
    expect(vi.mocked(getReport).mock.calls.map(([id, reportId]) => [id, reportId])).toEqual([[SCOPE, "rep-2"]]);
    act(() => {
      window.history.replaceState(null, "", `${TAB}&report=rep-5`);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(await within(await screen.findByRole("dialog")).findByText("rep-5")).toBeVisible();
    act(() => {
      window.history.replaceState(null, "", TAB);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // The list under the dialog was read once, whatever was opened.
    expect(listReports).toHaveBeenCalledTimes(1);
  });

  // Fails when a reason asked of the reporter is under "Reason", a dismissal is not under
  // "Dismissed because", or a resolution is missing or drawn as a raw version.
  it.each<[string, Partial<ReportDetail>, string, string]>([
    ["needs evidence", { state: "needs_evidence", reason: "Which run showed it?" }, "Evidence asked for", "Which run"],
    ["dismissed", { state: "dismissed", reason: "The window is right." }, "Dismissed because", "The window is right."],
    ["reopened", { state: "open", reason: "Still wrong after the fix." }, "Reason", "Still wrong after the fix."],
    ["a memory's revision", { state: "resolved", resolution_revision: "1765000000000000456" }, "Resolved with", ""],
    ["a document's", { ...DOCUMENT, state: "resolved", resolution_revision: "4" }, "Resolved with", "Revision 4"],
    [
      "words, with no target",
      {
        state: "resolved",
        kind: "missing",
        target_kind: "",
        target_key: "",
        resolution_revision: "Added the runbook.",
      },
      "Resolved with",
      "Added the runbook.",
    ],
  ])("shows what was decided under a label that follows the state: %s", async (_case, over, label, words) => {
    const dialog = await open(over);
    expect(within(dialog).getByRole("heading", { name: "What was decided" })).toBeVisible();
    if (words) expect(under(dialog, label)).toHaveTextContent(words);
    for (const other of ["Evidence asked for", "Dismissed because", "Reason", "Resolved with"])
      if (other !== label) expect(within(dialog).queryByText(other)).toBeNull();
    // A memory revision is its written time, never the version's digits.
    if (!words) expect(under(dialog, label)?.querySelector("time")).toHaveAttribute("datetime", WRITTEN);
  });

  // Fails when a reference is drawn as the bare digits of its revision, without the item
  // it names, a memory's revision is not its written time, or a memory row's agent is not
  // the agent badge every page draws an agent as.
  it.each<[string, Partial<ReportDetail>, string[], boolean, string?]>([
    [
      "a memory row",
      { resolution_kind: "memory", resolution_key: "policy/refunds", resolution_agent: "docs-bot" },
      ["Memory", "policy/refunds"],
      true,
      "docs-bot",
    ],
    [
      "a memory row under no agent",
      { resolution_kind: "memory", resolution_key: "policy/refunds", resolution_agent: "-" },
      ["Memory", "policy/refunds"],
      true,
      "No agent (admin / me)",
    ],
    ["the shared copy", { resolution_kind: "shared", resolution_key: "policy/refunds" }, ["Shared memory"], true],
    [
      "a document",
      { resolution_kind: "document", resolution_key: "handbook/refunds.md", resolution_revision: "4" },
      ["Document", "handbook/refunds.md", "Revision 4"],
      false,
    ],
  ])("shows the item a report with no target was resolved with: %s", async (_case, over, words, timed, agent) => {
    const dialog = await open({
      state: "resolved",
      kind: "missing",
      target_kind: "",
      target_key: "",
      resolution_revision: "1765000000000000456",
      ...over,
    });
    const shown = under(dialog, "Resolved with");
    for (const word of words) expect(shown).toHaveTextContent(word);
    expect(shown).not.toHaveTextContent("1765000000000000456");
    if (timed) expect(shown?.querySelector("time")).toHaveAttribute("datetime", WRITTEN);
    else expect(shown?.querySelector("time")).toBeNull();
    const badge = shown?.querySelector(".agent-badge") ?? null;
    expect(badge?.textContent ?? null).toBe(agent ?? null);
  });

  // Fails when either banner is missing or stands for the other, or an item the caller
  // cannot read still has a link.
  it.each<[string, Partial<ReportDetail>, string, string, boolean]>([
    ["a changed item", { target_changed: true }, CHANGED, UNREADABLE, true],
    ["an unreadable item", GONE, UNREADABLE, CHANGED, false],
    ["an unreadable document", { ...DOCUMENT, ...GONE }, UNREADABLE, CHANGED, false],
  ])("shows that the target changed: %s", async (_case, over, banner, other, linked) => {
    const dialog = await open(over);
    expect(within(dialog).getByText(banner)).toBeVisible();
    expect(within(dialog).queryByText(other)).toBeNull();
    const key = over.target_key ?? "refund-window";
    expect(under(dialog, "Item")).toHaveTextContent(key);
    expect(within(dialog).queryAllByRole("button", { name: key })).toHaveLength(linked ? 1 : 0);
  });

  // Fails when withheld words render as a blank report, a changed document is said to be
  // unreadable, the reporter loses their own words or the line for a reason that must exist,
  // or a report with no reason shows a reason line.
  it.each<[string, Partial<ReportDetail>, string[], string[]]>([
    [
      "an item that cannot be read",
      { ...GONE, state: "dismissed", problem: "", reason: "" },
      [WORDS_UNREADABLE],
      ["Dismissed because", REASON_UNREADABLE, "What was decided"],
    ],
    [
      "a document that changed",
      { ...DOCUMENT, target_changed: true, problem: "" },
      [WORDS_CHANGED, CHANGED],
      [WORDS_UNREADABLE, UNREADABLE],
    ],
    [
      "the reporter's own words",
      { ...GONE, state: "dismissed", reason: "", filed_by_me: true },
      ["The window is 14 days.", "Dismissed because", REASON_UNREADABLE],
      [WORDS_UNREADABLE],
    ],
    [
      "an open report with no reason",
      {},
      ["The window is 14 days."],
      ["Reason", "What was decided", REASON_UNREADABLE],
    ],
  ])(
    "says the words and the reason are withheld when the target cannot be read: %s",
    async (_case, over, shown, not) => {
      const dialog = await open(over);
      for (const text of shown) expect(within(dialog).getByText(text)).toBeVisible();
      for (const text of not) expect(within(dialog).queryByText(text)).toBeNull();
    },
  );

  // Fails when the memory opens without the agent, user and session the server served or
  // without `exact`, which would open another holder of the key; or when a report whose
  // answer carries no identity shows a link.
  it("opens the memory row the report is about", async () => {
    const inspect = vi.fn();
    const held = useStore.getState().inspect;
    useStore.setState({ inspect });
    try {
      const dialog = await open();
      await userEvent.click(within(dialog).getByRole("button", { name: "refund-window" }));
      expect(inspect.mock.calls).toEqual([
        ["refund-window", { agent: "support", userId: "u-7", sessionId: "s-1", namespace: "team", exact: true }],
      ]);
      cleanup();
      // A server one release behind sends no identity: the key is text.
      const plain = await open({ target_agent: undefined, target_user_id: undefined, target_session_id: undefined });
      expect(under(plain, "Item")).toHaveTextContent("refund-window");
      expect(within(plain).queryByRole("button", { name: "refund-window" })).toBeNull();
    } finally {
      useStore.setState({ inspect: held });
    }
  });

  // Fails when a memory reference opens without its agent, under a user or a session, or
  // without `exact`, which would open another holder of the key; when a shared reference
  // opens under one agent; or when a document opens as a memory.
  it.each<[string, Partial<ReportDetail>, string, unknown[] | null]>([
    [
      "a memory row",
      { resolution_kind: "memory", resolution_key: "policy/refunds", resolution_agent: "docs-bot" },
      "policy/refunds",
      ["policy/refunds", { agent: "docs-bot", userId: "-", sessionId: "-", namespace: "team", exact: true }],
    ],
    [
      "a memory row under no agent",
      { resolution_kind: "memory", resolution_key: "policy/refunds", resolution_agent: "-" },
      "policy/refunds",
      ["policy/refunds", { agent: "-", userId: "-", sessionId: "-", namespace: "team", exact: true }],
    ],
    [
      "the shared copy",
      { resolution_kind: "shared", resolution_key: "policy/refunds" },
      "policy/refunds",
      ["policy/refunds", { agent: "*", namespace: "team" }],
    ],
    [
      "a document",
      { resolution_kind: "document", resolution_key: "handbook/refunds.md", resolution_revision: "4" },
      "handbook/refunds.md",
      null,
    ],
  ])("links the item a resolved report names: %s", async (_case, over, key, inspected) => {
    const inspect = vi.fn();
    const openDocument = vi.fn();
    const held = useStore.getState();
    useStore.setState({ inspect, openDocument });
    try {
      const dialog = await open({
        state: "resolved",
        kind: "missing",
        target_kind: "",
        target_key: "",
        resolution_revision: "1765000000000000456",
        ...over,
      });
      const link = within(dialog).getByRole("button", { name: key });
      expect(under(dialog, "Resolved with")).toContainElement(link);
      // What opens for a shared reference is the memory at the key, which the link says to
      // the keyboard too.
      act(() => link.focus());
      if (over.resolution_kind === "shared")
        expect(await screen.findByRole("tooltip")).toHaveTextContent("Open the memory at this key");
      else expect(screen.queryByRole("tooltip")).toBeNull();
      await userEvent.click(link);
      expect(inspect.mock.calls).toEqual(inspected ? [inspected] : []);
      expect(openDocument.mock.calls).toEqual(inspected ? [] : [[key]]);
    } finally {
      useStore.setState({ inspect: held.inspect, openDocument: held.openDocument });
    }
  });

  // Fails when a resolution that names no reference, a revision of the reported item or
  // words stored by an earlier resolve, is drawn as a link, or loses what was stored.
  it.each<[string, Partial<ReportDetail>, string]>([
    ["the revision of a document", { ...DOCUMENT, state: "resolved", resolution_revision: "4" }, "Revision 4"],
    [
      "words, with no target",
      {
        state: "resolved",
        kind: "missing",
        target_kind: "",
        target_key: "",
        resolution_revision: "Added the runbook.",
      },
      "Added the runbook.",
    ],
    [
      "a reference of a kind this build does not know",
      {
        state: "resolved",
        kind: "missing",
        target_kind: "",
        target_key: "",
        resolution_kind: "skill" as ReportDetail["resolution_kind"],
        resolution_key: "refund-playbook",
      },
      "refund-playbook",
    ],
  ])("shows an earlier resolution as before: %s", async (_case, over, words) => {
    const dialog = await open(over);
    const shown = under(dialog, "Resolved with") as HTMLElement;
    expect(shown).toHaveTextContent(words);
    expect(within(shown).queryByRole("button")).toBeNull();
  });

  // Fails when the dialog stays over the memory drawer, the report leaves the address, or a
  // write from the drawer leaves the report as it was read before.
  it("closes while the memory is inspected and opens again after", async () => {
    tab(`${TAB}&report=rep-1`);
    await screen.findByRole("dialog", { name: "Problem report" });
    act(() => useStore.setState({ inspectedMemoryKey: "refund-window" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(query("report")).toBe("rep-1");
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(getReport).toHaveBeenCalledTimes(2));
    act(() => useStore.setState({ inspectedMemoryKey: null }));
    expect(await screen.findByRole("dialog", { name: "Problem report" })).toBeVisible();
    expect(query("report")).toBe("rep-1");
    expect(listReports).toHaveBeenCalledTimes(1);
  });

  // Fails when closing a report that no row opened leaves the focus on the body.
  it("gives the focus to the page's heading when a report opened from the address is closed", async () => {
    window.history.replaceState(null, "", `${TAB}&report=rep-2`);
    // In <main> under the page's heading, as App draws the tab.
    render(
      <main id="main">
        <h1>Review queue</h1>
        <ReportsPanel />
      </main>,
    );
    const dialog = await screen.findByRole("dialog", { name: "Problem report" });
    await within(dialog).findByText("rep-2");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(screen.getByRole("heading", { name: "Review queue" })).toHaveFocus());
  });

  // Fails when the revision is read from the number, which JSON parsing rounds: the answer
  // here carries a number that is not the version.
  it("shows a memory revision as its written time", async () => {
    const dialog = await open({ target_version: 0 } as Partial<ReportDetail>);
    const revision = under(dialog, "Reported revision");
    expect(revision?.querySelector("time")).toHaveAttribute("datetime", WRITTEN);
    expect(revision).not.toHaveTextContent(VERSION);
    cleanup();
    // A document's revision is its number.
    expect(under(await open(DOCUMENT), "Reported revision")).toHaveTextContent("Revision 3");
  });

  // Fails when the search a report names is not drawn under the reporter's words, or when a
  // report that names none shows the block.
  it("shows the search a report names under its words", async () => {
    const heading = "What the search answered, as the caller reported it";
    const named = { kind: "missing", target_kind: "", target_key: "", target_agent: "" } as const;
    const dialog = await open({
      ...named,
      search: { request_id: "req-7", op: "memory.search", abstain_code: "no_match", hits: [] },
    });
    const block = within(dialog).getByRole("heading", { name: heading });
    const problem = within(dialog).getByRole("heading", { name: "Problem" });
    expect(problem.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(dialog).getByText("req-7")).toBeVisible();
    expect(under(dialog, "Abstain code")).toHaveTextContent("no_match");
    cleanup();
    for (const search of [null, undefined]) {
      expect(within(await open({ ...named, search })).queryByRole("heading", { name: heading })).toBeNull();
      cleanup();
    }
  });

  // Fails when a related report does not open in place, opening it adds a history entry, or
  // its link is named by its id in place of what it is about.
  it("opens a related report in the same dialog", async () => {
    vi.mocked(listReports).mockResolvedValue({
      reports: [report("rep-1"), report("rep-2", { kind: "outdated", target_key: "returns-label" })],
    });
    vi.mocked(getReport).mockImplementation(async (_id, reportId) => ({
      found: true,
      report: report(
        reportId,
        reportId === "rep-1" ? { related: ["rep-2"] } : { problem: "The same, on another page." },
      ),
    }));
    tab(`${TAB}&report=rep-1`);
    const entries = window.history.length;
    const dialog = await screen.findByRole("dialog", { name: "Problem report" });
    const related = await within(dialog).findByRole("button", { name: "Outdated: returns-label" });
    expect(within(dialog).queryByRole("button", { name: "rep-2" })).toBeNull();
    // The names are one read of the report queue: every state and kind.
    const namesReads = () => vi.mocked(listReports).mock.calls.filter(([, opts]) => opts.states.length === 0);
    expect(namesReads().map(([, opts]) => opts)).toEqual([
      expect.objectContaining({ states: [], kinds: [], limit: 200 }),
    ]);
    await userEvent.click(related);
    expect(await screen.findByText("The same, on another page.")).toBeVisible();
    // rep-2 has no related report: it reads no names.
    expect(namesReads()).toHaveLength(1);
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(query("report")).toBe("rep-2");
    expect(window.history.length).toBe(entries);
    expect(vi.mocked(getReport).mock.calls.map(([, reportId]) => reportId)).toEqual(["rep-1", "rep-2"]);
  });

  // Fails when the section is missing, sits elsewhere in the report, is not read for the
  // report on screen, or asks for more than its 20 rows.
  it("shows the corrections section between the related reports and the decision", async () => {
    const dialog = await open({ state: "dismissed", reason: "The window is right.", related: ["rep-2"] });
    const headings = within(dialog)
      .getAllByRole("heading", { level: 3 })
      .map((heading) => heading.textContent);
    const at = headings.indexOf("Corrections");
    expect(headings.slice(at - 1, at + 2)).toEqual(["Related reports", "Corrections", "What was decided"]);
    expect(await within(dialog).findByText("No correction was opened on this report.")).toBeVisible();
    expect(vi.mocked(listCorrections).mock.calls.map(([scope, opts]) => [scope, opts.ask, opts.limit])).toEqual([
      [SCOPE, { report_id: "rep-1" }, 20],
    ]);
  });

  // Fails when the run or a run reference is text, links elsewhere than the run in this
  // namespace, or a reference no page opens becomes a link.
  it("links the run and a run reference to the Runs page", async () => {
    const dialog = await open({ run_id: "r-7", evidence: ["run:r-9", "gap:g-1", "reflection:r-9"] });
    const runs = within(dialog)
      .getAllByRole("link")
      .map((link) => [link.textContent, new URL(link.getAttribute("href") ?? "", window.location.origin)] as const)
      .filter(([, to]) => to.searchParams.has("run"));
    expect(
      runs.map(([text, to]) => [text, to.pathname, to.searchParams.get("run"), to.searchParams.get("namespace")]),
    ).toEqual([
      ["run:r-9", "/runs", "r-9", "team"],
      ["r-7", "/runs", "r-7", "team"],
    ]);
    for (const reference of ["gap:g-1", "reflection:r-9"])
      expect(within(dialog).getByText(reference).closest("a")).toBeNull();
  });

  describe("the runs of the reported revision", () => {
    const FOLD = "Runs of this revision";
    const served: RevisionRunsResponse = {
      found: true,
      kind: "document",
      key: "handbook/refunds.md",
      since: "2026-10-10T00:00:00Z",
      until: "2026-11-10T00:00:00Z",
      revisions: [
        {
          versions: ["3"],
          written_at: null,
          comparable: true,
          revision_recorded: true,
          first_served_at: "2026-11-01T09:00:00Z",
          last_served_at: "2026-11-02T09:00:00Z",
          receipts: 2,
          unlabelled_receipts: 0,
          runs: 1,
          runs_readable: 1,
          grades: { pass: 1, fail: 0, ungraded: 0 },
          runs_elsewhere: 0,
          runs_ambiguous: 0,
          reports: { open: 1, closed: 0, ids: ["rep-1"] },
          resolved_reports: [],
          flags: [],
          runs_listed: [],
          session_runs: 0,
          readers: 1,
          statement: "The record holds 2 reads of it by 1 reader. 1 run read it.",
        },
      ],
      revisions_total: 1,
      truncated: false,
      statement: "This report names revision 3 of the document.",
      report: { report_id: "rep-1", state: "open", target_version: "3", resolution_revision: "" },
    };

    // Fails when the section is missing or out of place, reads before it is opened, names
    // the item instead of the report, or stays open under the next report.
    it("a report with a reported revision folds Runs of this revision; opening it reads by the report's id", async () => {
      vi.mocked(getRevisionRuns).mockResolvedValue(served);
      vi.mocked(getReport).mockImplementation(async (_id, reportId) => ({
        found: true,
        report: report(reportId, { ...DOCUMENT, run_id: "r-7", related: [reportId === "rep-1" ? "rep-2" : "rep-1"] }),
      }));
      tab(`${TAB}&report=rep-1`);
      const dialog = await screen.findByRole("dialog", { name: "Problem report" });
      const fold = await within(dialog).findByRole("button", { name: FOLD });
      const headings = within(dialog)
        .getAllByRole("heading", { level: 3 })
        .map((heading) => heading.textContent);
      const at = headings.indexOf(FOLD);
      expect(headings.slice(at - 1, at + 2)).toEqual(["Evidence", FOLD, "Related reports"]);
      expect(fold).toHaveAttribute("aria-expanded", "false");
      expect(getRevisionRuns).not.toHaveBeenCalled();
      await userEvent.click(fold);
      const table = await within(dialog).findByRole("table", { name: "Served revisions" });
      expect(within(within(table).getByRole("rowheader")).getByText("Reported")).toBeVisible();
      expect(vi.mocked(getRevisionRuns).mock.calls).toEqual([
        [SCOPE, { reportId: "rep-1", since: expect.any(String), limit: 10, runNamespaces: [] }],
      ]);
      // Another report opened in this one's place starts folded and reads nothing.
      await userEvent.click(await within(dialog).findByRole("button", { name: "Incorrect: refund-window" }));
      await waitFor(() => expect(query("report")).toBe("rep-2"));
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: FOLD })).toHaveAttribute("aria-expanded", "false"),
      );
      expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    });

    // Fails when an open section keeps the answer it read before an act changed the report:
    // its marks, its report counts and the server's sentence are the report's as it was.
    it("an act on the report folds the section, and opening it reads again", async () => {
      vi.mocked(getRevisionRuns).mockResolvedValue(served);
      let held = report("rep-1", DOCUMENT);
      vi.mocked(getReport).mockImplementation(async () => ({ found: true, report: held }));
      vi.mocked(updateReport).mockImplementation(async () => {
        held = { ...held, state: "taken", version: 2, assignee: "o@example.com", updated_at: "2026-11-04T10:00:00Z" };
        return { report_id: "rep-1", state: "taken", version: 2 };
      });
      render(<ReportDrawer {...SCOPE} reportId="rep-1" onClose={onClose} onOpen={onOpen} />);
      const dialog = await screen.findByRole("dialog", { name: "Problem report" });
      await userEvent.click(await within(dialog).findByRole("button", { name: FOLD }));
      await within(dialog).findByRole("table", { name: "Served revisions" });
      await userEvent.click(within(dialog).getByRole("button", { name: "Take" }));
      await waitFor(() =>
        expect(within(dialog).getByRole("button", { name: FOLD })).toHaveAttribute("aria-expanded", "false"),
      );
      expect(within(dialog).queryByRole("table", { name: "Served revisions" })).toBeNull();
      expect(getRevisionRuns).toHaveBeenCalledTimes(1);
      await userEvent.click(within(dialog).getByRole("button", { name: FOLD }));
      await within(dialog).findByRole("table", { name: "Served revisions" });
      expect(getRevisionRuns).toHaveBeenCalledTimes(2);
    });

    // Fails when a report with no revision to list offers the section: the read would
    // answer that the report names none.
    it("a report that names no revision has no such section", async () => {
      const noItem = await open({ kind: "missing", target_kind: "", target_key: "", target_agent: "" });
      expect(within(noItem).queryByRole("button", { name: FOLD })).toBeNull();
      cleanup();
      const noRevision = await open({ target_version_text: "" });
      expect(within(noRevision).queryByRole("button", { name: FOLD })).toBeNull();
      expect(getRevisionRuns).not.toHaveBeenCalled();
    });

    // Fails when a server that lacks the read leaves an open heading over nothing, or the
    // heading the person pressed goes away.
    it("a server that does not know the read says so under the heading", async () => {
      vi.mocked(getRevisionRuns).mockRejectedValue(new ApiError({ status: 404, message: "Not Found" }));
      const dialog = await open(DOCUMENT);
      await userEvent.click(within(dialog).getByRole("button", { name: FOLD }));
      expect(
        await within(dialog).findByText(
          "This server is a release behind and cannot list the runs of a revision yet. Try again after the upgrade.",
        ),
      ).toBeVisible();
      expect(within(dialog).getByRole("button", { name: FOLD })).toHaveAttribute("aria-expanded", "true");
      expect(within(dialog).queryByRole("alert")).toBeNull();
    });
  });

  // Fails when a report that is not there, or not the caller's, opens a dialog or says which
  // of the two it is, or its dismissed notice comes back on a reload.
  it("says a report does not exist or is not yours", async () => {
    vi.mocked(getReport).mockResolvedValue({ found: false });
    const page = tab(`${TAB}&report=rep-gone`);
    const notice = (await screen.findByText(MISSING)).closest<HTMLElement>("[role='status']");
    expect(notice).not.toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(page.container.textContent).not.toContain("rep-gone");
    // The list under the notice is the caller's own.
    expect(await screen.findByRole("table", { name: "Reports" })).toBeVisible();
    await userEvent.click(within(notice as HTMLElement).getByRole("button", { name: "close" }));
    expect(screen.queryByText(MISSING)).toBeNull();
    expect(query("report")).toBeNull();
    expect(query("tab")).toBe("reports");
  });

  // Fails when the rows under the notice cannot be reached with the arrow keys: a report
  // that was not found is not open, and no dialog owns the keys.
  it("leaves the rows to the keyboard under the notice", async () => {
    vi.mocked(getReport).mockResolvedValue({ found: false });
    const page = tab(`${TAB}&report=rep-gone`);
    await screen.findByText(MISSING);
    await screen.findByRole("table", { name: "Reports" });
    const row = (id: string) => page.container.querySelector<HTMLElement>(`[data-focus-key="report:${id}"]`);
    await userEvent.keyboard("{ArrowDown}");
    expect(row("rep-1")).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    expect(row("rep-2")).toHaveFocus();
  });

  // Fails when a report that cannot be read replaces the list, reads as an empty report or
  // as one that does not exist, offers no Retry, or Retry does not read again.
  it("keeps the list usable when one report cannot be read", async () => {
    vi.mocked(getReport).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the role could not be verified" }),
    );
    tab(`${TAB}&report=rep-1`);
    const dialog = await screen.findByRole("dialog", { name: "Problem report" });
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent(/^Couldn't load this report: .*the role could not be verified/);
    expect(screen.queryByText(MISSING)).toBeNull();
    expect(within(dialog).queryByText("Kind")).toBeNull();
    // The rows stay behind the dialog, which hides them from assistive technology meanwhile.
    expect(await screen.findByRole("table", { name: "Reports", hidden: true })).toBeInTheDocument();
    expect(listReports).toHaveBeenCalledTimes(1);
    await userEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    expect(await within(dialog).findByText("The window is 14 days.")).toBeVisible();
    expect(getReport).toHaveBeenCalledTimes(2);
    expect(listReports).toHaveBeenCalledTimes(1);
  });
});
