import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  type CompareRevisionsResponse,
  type CompareRevisionsSide,
  type CompareRevisionsValues,
  type MyNamespaceEntry,
  type RevisionRunsKind,
  type RevisionRunsListedRun,
  type RevisionRunsResponse,
  type RevisionRunsRevision,
} from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { must } from "../test/must";
import { ServedRevisions, ServedRevisionsSection } from "./ServedRevisions";

// The served revisions of one item: a row for each revision the server lists, with the
// runs behind it. The server words every count and unknown; the section adds its states,
// one standing line and the two lines on the namespaces it read runs from.

const getRevisionRuns = vi.fn<typeof import("../api").getRevisionRuns>();
const compareRevisions = vi.fn<typeof import("../api").compareRevisions>();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getRevisionRuns: (...args: Parameters<typeof actual.getRevisionRuns>) => getRevisionRuns(...args),
    compareRevisions: (...args: Parameters<typeof actual.compareRevisions>) => compareRevisions(...args),
  };
});

// 2026-12-03 14:32:09 UTC and one second later, as epoch nanoseconds.
const V1 = "1796308329123456789";
const V2 = "1796308330123456789";
const WRITTEN = "2026-12-03T14:32:10.123Z";
const FIRST = "2026-12-04T09:00:00.000Z";
const LAST = "2026-12-05T10:00:00.000Z";
const STANDING = "A read with no record here may still have happened.";
const DAY_MS = 86_400_000;

const revision = (over: Partial<RevisionRunsRevision> = {}): RevisionRunsRevision => ({
  versions: [V2],
  written_at: WRITTEN,
  comparable: true,
  revision_recorded: true,
  first_served_at: FIRST,
  last_served_at: LAST,
  receipts: 9,
  unlabelled_receipts: 1,
  runs: 6,
  runs_readable: 6,
  grades: { pass: 3, fail: 1, ungraded: 2 },
  reported: 2,
  retrieved_only: 3,
  reliance_unknown: 1,
  runs_elsewhere: 0,
  runs_ambiguous: 0,
  reports: null,
  resolved_reports: null,
  flags: [],
  runs_listed: [],
  session_runs: 0,
  readers: 4,
  statement: "Written 2026-12-03 14:32:10. The record holds 9 reads of it by 4 readers. 6 runs read it.",
  ...over,
});

const answer = (revisions: RevisionRunsRevision[], over: Partial<RevisionRunsResponse> = {}): RevisionRunsResponse => ({
  found: true,
  kind: "memory",
  key: "deploy_window",
  since: "2026-11-10T00:00:00Z",
  until: "2026-12-10T00:00:00Z",
  revisions,
  revisions_total: revisions.length,
  truncated: false,
  statement: "The record holds reads of 1 revision of this memory from 2026-11-10 to 2026-12-10.",
  ...over,
});

const listed = (over: Partial<RevisionRunsListedRun> = {}): RevisionRunsListedRun => ({
  namespace: "team",
  run_id: "r-1",
  status: "completed",
  grade: "pass",
  grade_source: "ci",
  graded_at: "2026-12-05T11:00:00.000Z",
  duration_ms: 42_000,
  reported: true,
  ...over,
});

/** A namespace row of the signed-in person, as the app holds it. */
const mine = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});
/** `n` other namespaces the person can read, named so they sort as numbered. */
const others = (n: number) => Array.from({ length: n }, (_, i) => mine(`ns-${String(i).padStart(3, "0")}`));

/** Signs in a viewer of `team` who also reads `rows`. */
function signIn(rows: MyNamespaceEntry[] = []) {
  useStore.setState({
    authed: true,
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["viewer"], namespaces: ["team"] },
    myNamespaces: [mine("team"), ...rows],
  });
  resetNamespaceRoleCache();
}

const show = (props: { kind?: RevisionRunsKind; itemKey?: string; note?: string; onAbsent?: () => void } = {}) =>
  render(<ServedRevisions namespace="team" kind="memory" itemKey="deploy_window" {...props} />);

const table = () => screen.findByRole("table", { name: "Served revisions" });
const CUT =
  "The oldest served versions in this window were cut from this read. Choose a shorter window to see every revision in it.";
const EARLIER = "Set an earlier end date to see older ones.";
const moreButton = () => screen.queryByRole("button", { name: "Show more revisions" });
/** `n` revisions, each with a version of its own, the highest first. None can be compared,
 *  so a long table draws no checkbox column. */
const many = (n: number) =>
  Array.from({ length: n }, (_, i) => revision({ versions: [String(BigInt(V2) - BigInt(i))], comparable: false }));
/** The local day `offset` days from today, as a date field holds it. */
function localDay(offset: number): string {
  const at = new Date();
  at.setDate(at.getDate() + offset);
  const two = (n: number) => String(n).padStart(2, "0");
  return `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())}`;
}
/** The table's rows as text: the header, then two rows a revision. */
const rowTexts = async () =>
  within(await table())
    .getAllByRole("row")
    .map((row) => row.textContent ?? "");
/** What the nth read sent. */
const sent = (n: number) => must(getRevisionRuns.mock.calls[n], `read ${n}`)[1];
const refusal = (status: number, message: string) => new ApiError({ status, message });

describe("ServedRevisions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    signIn();
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, myNamespaces: null, whoami: null });
  });

  // Fails when a revision's row lacks its versions, its write time, a served time, its
  // runs, a grade count or its readers, or a document shows a Written column.
  it("lists revisions with their runs, grades and write time", async () => {
    getRevisionRuns.mockResolvedValue(answer([revision({ versions: [V1, V2] })]));
    const { container } = show();
    const rows = within(await table()).getAllByRole("row");
    expect(rows[0].textContent).toBe("VersionsWrittenFirst servedLast servedRunsGradesRelianceReaders");
    const cells = within(rows[1]).getAllByRole("cell");
    expect(within(rows[1]).getByRole("rowheader").textContent).toBe(`${V1}, ${V2}`);
    const times = [...rows[1].querySelectorAll("time")].map((t) => t.dateTime);
    expect(times).toEqual([WRITTEN, FIRST, LAST]);
    expect(cells.map((c) => c.textContent).slice(3)).toEqual([
      "6",
      "Pass 3Fail 1Ungraded 2",
      "Reported 2Retrieved only 3Unknown 1",
      "4",
    ]);
    // One read, of the item in its namespace, over the 30 days the control opens on.
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    expect(getRevisionRuns.mock.calls[0][0]).toEqual({ org: "dev", namespace: "team" });
    expect(sent(0)).toMatchObject({ kind: "memory", key: "deploy_window", runNamespaces: [] });
    expect(Date.now() - Date.parse(sent(0).since)).toBeGreaterThanOrEqual(30 * DAY_MS);
    expect(Date.now() - Date.parse(sent(0).since)).toBeLessThan(30 * DAY_MS + 60_000);
    expect(screen.getByText(STANDING)).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    // A document's version is a revision number: no write time, so no column for one.
    getRevisionRuns.mockResolvedValue(
      answer([revision({ versions: ["3"], written_at: null, reported: null, retrieved_only: null })], {
        kind: "document",
      }),
    );
    show({ kind: "document", itemKey: "docs://runbook" });
    expect((await rowTexts())[0]).toBe("VersionsFirst servedLast servedRunsGradesReaders");
    expect(sent(1)).toMatchObject({ kind: "document", key: "docs://runbook" });
  });

  // Fails when a sentence the server sent is not on the page, or the entry that holds the
  // reads with no recorded revision has no row.
  it("prints the server's statement for every unknown", async () => {
    const ELSEWHERE = "2 runs are not shown: their rows are in a namespace this call did not read.";
    const AMBIGUOUS = "1 run label matched a run in more than one namespace read.";
    const SESSIONS = "3 MCP sessions read it under the session's own run, which holds no grade.";
    const UNKNOWN = "1 run stored in another namespace cannot report relying on it.";
    const ANSWER = "The record holds reads of 1 revision of this memory. Some reads recorded no revision.";
    getRevisionRuns.mockResolvedValue(
      answer(
        [
          revision({ runs_elsewhere: 2, runs_ambiguous: 1, statement: `${ELSEWHERE} ${AMBIGUOUS}` }),
          revision({
            versions: [],
            written_at: null,
            comparable: false,
            revision_recorded: false,
            session_runs: 3,
            statement: `Reads whose revision was not recorded. ${SESSIONS} ${UNKNOWN}`,
          }),
        ],
        { statement: ANSWER },
      ),
    );
    show();
    const rows = await rowTexts();
    expect(screen.getByText(ANSWER)).toBeVisible();
    expect(rows[2]).toBe(`${ELSEWHERE} ${AMBIGUOUS}`);
    expect(rows[3]).toMatch(/^Revision not recorded—/);
    expect(rows[4]).toBe(`Reads whose revision was not recorded. ${SESSIONS} ${UNKNOWN}`);
    // The unrecorded entry is no revision a comparison could name, and says nothing of one.
    expect(screen.queryByText("It cannot be named in a comparison.")).toBeNull();
  });

  // Fails when a revision held by its content alone reads as a version, or lacks the hint.
  it("marks a revision that cannot be compared", async () => {
    getRevisionRuns.mockResolvedValue(
      answer([revision(), revision({ versions: [], written_at: null, comparable: false })]),
    );
    show();
    const rows = within(await table()).getAllByRole("row");
    expect(within(rows[1]).getByRole("rowheader").textContent).toBe(V2);
    expect(within(rows[3]).getByRole("rowheader").textContent).toBe(
      "No version recordedIt cannot be named in a comparison.",
    );
  });

  // Fails when a flag renders as a button or shows its code.
  it("shows flags as chips with the server's titles", async () => {
    const TITLE = "2 or more runs that read this revision were graded fail";
    getRevisionRuns.mockResolvedValue(answer([revision({ flags: [{ code: "repeated_failures", title: TITLE }] })]));
    const { container } = show();
    await table();
    const chip = screen.getByText(TITLE);
    expect(chip.closest("button, a")).toBeNull();
    expect(container.textContent).not.toContain("repeated_failures");
  });

  // Fails when a listed run is not a link to the run in the namespace that holds it, or
  // an id of the reports that name the revision or that it resolved is missing.
  it("links readable runs and shows report ids to an administrator", async () => {
    getRevisionRuns.mockResolvedValue(
      answer([
        revision({
          runs_listed: [
            listed(),
            listed({
              namespace: "platform",
              run_id: "r-2",
              grade: "",
              grade_source: "",
              graded_at: "",
              reported: null,
            }),
          ],
          reports: { open: 1, closed: 1, ids: ["rep-1", "rep-2"] },
          resolved_reports: ["rep-3"],
        }),
      ]),
    );
    show();
    fireEvent.click(await screen.findByRole("button", { name: V2 }));
    const runs = within(screen.getByRole("list", { name: "Runs" })).getAllByRole("listitem");
    expect(within(runs[0]).getByRole("link", { name: "r-1" })).toHaveAttribute("href", "/runs?namespace=team&run=r-1");
    expect(runs[0].textContent).toMatch(/^r-1completedpass by ci.+42sReported$/);
    expect(within(runs[1]).getByRole("link", { name: "r-2" })).toHaveAttribute(
      "href",
      "/runs?namespace=platform&run=r-2",
    );
    // A run stored elsewhere names where; it holds no report of the key.
    expect(runs[1].textContent).toBe("r-2platformcompletedUngraded42sUnknown");
    expect(screen.getByText("Problem reports: 1 open, 1 closed")).toBeVisible();
    const named = within(screen.getByRole("list", { name: "Problem reports" })).getAllByRole("link");
    expect(named.map((a) => a.textContent)).toEqual(["rep-1", "rep-2"]);
    expect(named[0]).toHaveAttribute("href", "/admin/review_queue?namespace=team&tab=reports&report=rep-1");
    expect(screen.getByText("Resolved by this revision:")).toBeVisible();
    const resolved = within(screen.getByRole("list", { name: "Resolved by this revision" })).getAllByRole("link");
    expect(resolved.map((a) => a.textContent)).toEqual(["rep-3"]);
  });

  // Fails when a person who does not administer the namespace sees a line about reports.
  it("hides report counts when the server sent null", async () => {
    getRevisionRuns.mockResolvedValue(answer([revision({ runs_listed: [listed()] })]));
    const { container } = show();
    fireEvent.click(await screen.findByRole("button", { name: V2 }));
    expect(screen.getByRole("list", { name: "Runs" })).toBeVisible();
    expect(container.textContent).not.toMatch(/problem report|resolved by/i);
  });

  // Fails when a revision whose runs are all stored elsewhere unfolds to nothing, or
  // the line lacks the link to what that means.
  it("says where the runs are when none is readable", async () => {
    getRevisionRuns.mockResolvedValue(answer([revision({ runs: 3, runs_readable: 0, runs_elsewhere: 3 })]));
    show();
    fireEvent.click(await screen.findByRole("button", { name: V2 }));
    expect(screen.getByText(/^The runs of this revision are stored where this read did not look\./)).toBeVisible();
    const link = screen.getByRole("link", { name: /^Runs stored where the call did not read/ });
    expect(link.getAttribute("href")).toMatch(/\/features\/runs#runs-stored-where-the-call-did-not-read$/);
    expect(screen.queryByRole("list", { name: "Runs" })).toBeNull();
  });

  // Fails when a skill's table shows a column the read record does not fill for a skill,
  // or the sentence that tells its counts from the fetch counts is missing.
  it("shows runs and grades only for a skill, with the sentence on fetch counts", async () => {
    const SKILL = "Revision 2. The record holds 5 reads of it by 2 readers. 3 runs read it.";
    getRevisionRuns.mockResolvedValue(
      answer(
        [
          revision({
            versions: ["2"],
            written_at: null,
            runs: 3,
            reported: null,
            retrieved_only: null,
            reliance_unknown: null,
            statement: SKILL,
            flags: [{ code: "repeated_failures", title: "2 or more runs were graded fail" }],
          }),
        ],
        { kind: "skill", key: "deploy-notes" },
      ),
    );
    show({ kind: "skill", itemKey: "deploy-notes" });
    expect(await rowTexts()).toEqual([
      "VersionsRunsGrades",
      "23Pass 3Fail 1Ungraded 2",
      `${SKILL}2 or more runs were graded fail`,
    ]);
    expect(
      screen.getByText(
        "The fetch counts above come from the skill's own fetch record; this table comes from the read record, so the two can differ.",
      ),
    ).toBeVisible();
  });

  // Fails when the read names more namespaces than the server takes, names the item's
  // own, or does not say how many it left out.
  it("sends at most a hundred run namespaces and says how many it left out", async () => {
    signIn(others(112));
    getRevisionRuns.mockResolvedValue(answer([revision()]));
    show();
    await table();
    expect(sent(0).runNamespaces).toHaveLength(100);
    expect(sent(0).runNamespaces).not.toContain("team");
    expect(sent(0).runNamespaces[0]).toBe("ns-000");
    expect(screen.getByText("Runs stored in 12 more namespaces you can read were not looked for.")).toBeVisible();
  });

  // Fails when the second read still names a namespace, or the line with the count and
  // the server's words is missing.
  it("reads without run namespaces after a refusal and says so", async () => {
    signIn(others(37));
    const DENIED = "the caller may not read namespace ns-003";
    getRevisionRuns.mockRejectedValueOnce(refusal(403, DENIED)).mockResolvedValue(answer([revision()]));
    show();
    await table();
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
    expect(sent(0).runNamespaces).toHaveLength(37);
    expect(sent(1).runNamespaces).toEqual([]);
    expect(sent(1).since).toBe(sent(0).since);
    expect(screen.getByText(`Runs stored in 37 other namespaces were not read: ${DENIED}`)).toBeVisible();
    cleanup();

    // The run rows of the namespaces named are more than one request reads.
    vi.clearAllMocks();
    const CEILING =
      "the query needs more rows, time or memory than this deployment allows one request; narrow it (fewer run namespaces or a shorter window)";
    getRevisionRuns.mockRejectedValueOnce(refusal(422, CEILING)).mockResolvedValue(answer([revision()]));
    show();
    await table();
    expect(sent(1).runNamespaces).toEqual([]);
    expect(screen.getByText(`Runs stored in 37 other namespaces were not read: ${CEILING}`)).toBeVisible();
    cleanup();

    // A refusal of the second read is shown as any refusal: no third read.
    vi.clearAllMocks();
    getRevisionRuns.mockRejectedValue(refusal(403, DENIED));
    show();
    expect((await screen.findByRole("alert")).textContent).toMatch(/^Couldn't load served revisions: /);
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
  });

  // Fails when the control is gone after the refusal, or choosing 7 days does not read again.
  it("keeps the window control after a too-wide read", async () => {
    const CEILING =
      "the query needs more rows, time or memory than this deployment allows one request; narrow it (a shorter window)";
    getRevisionRuns.mockRejectedValueOnce(refusal(422, CEILING)).mockResolvedValue(answer([revision()]));
    show();
    expect((await screen.findByRole("alert")).textContent).toBe(CEILING);
    // The same read answers the same: the window is what there is to change.
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    fireEvent.click(within(screen.getByRole("group", { name: "Window" })).getByRole("button", { name: "7 days" }));
    await table();
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
    expect(Date.now() - Date.parse(sent(1).since)).toBeGreaterThanOrEqual(7 * DAY_MS);
    expect(Date.now() - Date.parse(sent(1).since)).toBeLessThan(7 * DAY_MS + 60_000);
    expect(screen.getByRole("group", { name: "Window" })).toBeVisible();
  });

  // Fails when a list with more revisions than rows reads as the whole of it, offers no way
  // to the rest, or tells the person to shorten a window that a larger page reads in full.
  it("says how many revisions the window holds beside the way to the rest", async () => {
    const REPORTS = "Only the newest 500 problem reports on this item were read.";
    getRevisionRuns.mockResolvedValue(
      answer(many(10), {
        truncated: true,
        revisions_total: 14,
        reports_truncated: true,
        statement: `The record holds reads of 14 revisions of this memory. ${REPORTS}`,
      }),
    );
    show();
    await table();
    expect(screen.getByText("Showing the 10 most recently served of 14 revisions.")).toBeVisible();
    expect(moreButton()).toBeVisible();
    expect(screen.queryByText(CUT)).toBeNull();
    expect(screen.getByText(new RegExp(`${REPORTS}$`))).toBeVisible();
    expect(sent(0).limit).toBe(10);
  });

  // Fails when the cut the server made before it counted, which no larger page reaches
  // past, is not said, or is said with a button that reads nothing more.
  it("says when the oldest served versions were cut from the read", async () => {
    getRevisionRuns.mockResolvedValue(
      answer([revision(), revision({ versions: [V1] })], { truncated: true, revisions_total: null }),
    );
    show();
    await table();
    expect(screen.getByText(CUT)).toBeVisible();
    expect(screen.queryByText(/most recently served of/)).toBeNull();
    expect(moreButton()).toBeNull();
  });

  // Fails when a press reads the same page again, blanks the rows while it reads, leaves
  // the button once no larger page can be asked, or drops the focus with it.
  it("Show more revisions asks for ten more, keeps the rows while it reads, and leaves at fifty with focus on the first row added", async () => {
    getRevisionRuns.mockImplementation(async (_id, item) => answer(many(item.limit), { revisions_total: 60 }));
    show();
    await table();
    for (const limit of [20, 30, 40]) {
      fireEvent.click(must(moreButton(), "Show more revisions"));
      await waitFor(() => expect(screen.getAllByRole("rowheader")).toHaveLength(limit));
      expect(moreButton()).not.toHaveAttribute("aria-busy");
    }
    // The press that asks for the op's largest page, held while it reads.
    let land: (a: RevisionRunsResponse) => void = () => {};
    getRevisionRuns.mockReturnValueOnce(
      new Promise((resolve) => {
        land = resolve;
      }),
    );
    const button = must(moreButton(), "Show more revisions");
    button.focus();
    fireEvent.click(button);
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(5));
    expect(getRevisionRuns.mock.calls.map(([, item]) => item.limit)).toEqual([10, 20, 30, 40, 50]);
    // The rows stay under a busy button: no loading line stands in their place, and
    // nothing is said of a page that has not answered.
    expect(screen.getAllByRole("rowheader")).toHaveLength(40);
    expect(moreButton()).toHaveAttribute("aria-busy", "true");
    expect(moreButton()).toHaveFocus();
    expect(screen.queryByText("Loading served revisions")).toBeNull();
    expect(screen.queryByText(EARLIER)).toBeNull();
    land(answer(many(50), { revisions_total: 60 }));
    await waitFor(() => expect(screen.getAllByRole("rowheader")).toHaveLength(50));
    // The op lists no more than fifty: the button leaves, and the first row it added holds the focus.
    expect(moreButton()).toBeNull();
    expect(screen.getAllByRole("rowheader")[40]).toHaveFocus();
    // A new window starts again from the first page.
    fireEvent.click(within(screen.getByRole("group", { name: "Window" })).getByRole("button", { name: "7 days" }));
    await waitFor(() => expect(sent(5).limit).toBe(10));
    // Five reads draw 150 revisions between them.
  }, 20_000);

  // Fails when a page of unknown total that came back full offers no more, or a failed
  // larger page leaves the rows of the last one, or the focus on the page.
  it("a full page with no total offers more, and a failed larger page is the failed state with focus on Try again", async () => {
    getRevisionRuns.mockResolvedValueOnce(answer(many(10), { revisions_total: null, truncated: true }));
    show();
    await table();
    expect(screen.queryByText(/most recently served of/)).toBeNull();
    getRevisionRuns.mockRejectedValueOnce(refusal(500, "the store did not answer"));
    const button = must(moreButton(), "Show more revisions");
    button.focus();
    fireEvent.click(button);
    expect((await screen.findByRole("alert")).textContent).toMatch(/^Couldn't load served revisions: /);
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toHaveFocus();
    // A refusal of the read as asked offers no second try: the window is what there is to change.
    cleanup();
    getRevisionRuns.mockReset();
    getRevisionRuns.mockResolvedValueOnce(answer(many(10), { revisions_total: 14 }));
    show();
    await table();
    getRevisionRuns.mockRejectedValueOnce(refusal(422, "narrow it (a shorter window)"));
    const again = must(moreButton(), "Show more revisions");
    again.focus();
    fireEvent.click(again);
    await screen.findByRole("alert");
    expect(
      within(screen.getByRole("group", { name: "Window" })).getByRole("button", { name: "30 days" }),
    ).toHaveFocus();
  });

  // Fails when the largest page with more left offers no way to the older revisions, when
  // the date does not move the window, when the window changes its length with it, or when
  // a day that is no date starts the list again from its first ten.
  it("at fifty with more left it says to set an earlier end date, and the date sends until and a since one window before it", async () => {
    getRevisionRuns.mockImplementation(async (_id, item) => answer(many(item.limit), { revisions_total: 60 }));
    show();
    await table();
    expect(screen.queryByLabelText("Served before")).toBeNull();
    for (const limit of [20, 30, 40, 50]) {
      fireEvent.click(must(moreButton(), "Show more revisions"));
      await waitFor(() => expect(screen.getAllByRole("rowheader")).toHaveLength(limit));
    }
    expect(screen.getByText("Showing the 50 most recently served of 60 revisions.")).toBeVisible();
    expect(screen.getByText(EARLIER)).toBeVisible();
    const field = screen.getByLabelText("Served before");
    expect(field).toHaveAttribute("max", localDay(0));
    // A later day than today is no date: nothing is read and the fifty rows stay.
    fireEvent.change(field, { target: { value: localDay(1) } });
    expect(getRevisionRuns).toHaveBeenCalledTimes(5);
    expect(screen.getAllByRole("rowheader")).toHaveLength(50);
    expect(moreButton()).toBeNull();
    // An empty record under the date: the server's statement names the window it read.
    const STATEMENT = "The record holds no read of this memory in the window asked.";
    getRevisionRuns.mockResolvedValue(answer([], { found: false, statement: STATEMENT }));
    fireEvent.change(field, { target: { value: localDay(-5) } });
    expect(await screen.findByText(STATEMENT)).toBeVisible();
    const read = sent(5);
    const [year, month, date] = localDay(-5).split("-").map(Number);
    const until = new Date(year, month - 1, date).toISOString();
    expect(read.until).toBe(until);
    expect(read.since).toBe(new Date(new Date(until).getTime() - 30 * DAY_MS).toISOString());
    expect(read.limit).toBe(10);
    expect(screen.queryByText(/No served read recorded/)).toBeNull();
    // The field stays, so the date that led to an empty window can be changed.
    expect(screen.getByLabelText("Served before")).toHaveValue(localDay(-5));
    expect(screen.queryByText(EARLIER)).toBeNull();
    // Five reads draw 150 revisions between them.
  }, 20_000);

  // Fails when an empty record draws a table, or the line names another window than the one chosen.
  it("says no served read was recorded in the chosen window", async () => {
    getRevisionRuns.mockResolvedValue(answer([], { found: false, statement: "" }));
    show({ note: "Harm labels are counted against the key, not a version, and are not in this table." });
    expect(await screen.findByText("No served read recorded in the last 30 days.")).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText(STANDING)).toBeVisible();
    expect(
      screen.getByText("Harm labels are counted against the key, not a version, and are not in this table."),
    ).toBeVisible();
    fireEvent.click(within(screen.getByRole("group", { name: "Window" })).getByRole("button", { name: "90 days" }));
    expect(await screen.findByText("No served read recorded in the last 90 days.")).toBeVisible();
  });

  // Fails when a server a release behind leaves a heading, a line or an error where the
  // section would be, or the folded section reads before it is opened.
  it("shows no section for a server that does not know the op", async () => {
    getRevisionRuns.mockRejectedValue(refusal(404, "Not Found"));
    const { container } = render(<ServedRevisionsSection namespace="team" kind="document" itemKey="docs://runbook" />);
    const fold = screen.getByRole("button", { name: "Served revisions" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(getRevisionRuns).not.toHaveBeenCalled();
    fireEvent.click(fold);
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    cleanup();

    // The body alone tells its mount, which draws its own heading.
    const onAbsent = vi.fn();
    const body = show({ onAbsent });
    await waitFor(() => expect(onAbsent).toHaveBeenCalledTimes(1));
    expect(body.container).toBeEmptyDOMElement();
  });

  // Fails when the wait has no words, a failed read reads as an empty record, or Try
  // again does not read once more.
  it("shows the loading and the error state", async () => {
    let fail: (e: unknown) => void = () => {};
    getRevisionRuns.mockReturnValueOnce(
      new Promise((_, reject) => {
        fail = reject;
      }),
    );
    show();
    expect(await screen.findByText("Loading served revisions")).toBeVisible();
    // Nothing to narrow before the first answer.
    expect(screen.queryByRole("group", { name: "Window" })).toBeNull();
    fail(refusal(500, "the store did not answer"));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/^Couldn't load served revisions: .*the store did not answer/);
    expect(screen.queryByText(/No served read recorded/)).toBeNull();
    getRevisionRuns.mockResolvedValue(answer([revision()]));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await table();
    expect(getRevisionRuns).toHaveBeenCalledTimes(2);
  });

  // Fails when a person the server would refuse makes the read, or sees no reason.
  it("prints why the read is not made in place of it", async () => {
    useStore.setState({ myNamespaces: [] });
    resetNamespaceRoleCache();
    show();
    expect(await screen.findByText(/^Needs viewer on team/)).toBeVisible();
    expect(getRevisionRuns).not.toHaveBeenCalled();
  });
});

// The panel opened by a problem report: the read names the report, the server finds the item,
// and the revision the report names and the one that resolved it are marked.
describe("ServedRevisions opened by a report", () => {
  const REPORT = "0123456789abcdef0123456789abcdef";
  const report = (over: Partial<NonNullable<RevisionRunsResponse["report"]>> = {}) => ({
    report_id: REPORT,
    state: "resolved",
    target_version: "3",
    resolution_revision: "4",
    ...over,
  });
  const document = (revisions: RevisionRunsRevision[], over: Partial<RevisionRunsResponse> = {}) =>
    answer(revisions, { kind: "document", key: "docs://runbook", report: report(), ...over });
  const showReport = () => render(<ServedRevisions namespace="team" reportId={REPORT} />);
  /** The words of the badges in the row header that names `versions`. */
  const badges = (versions: string) => {
    const header = must(
      screen.getAllByRole("rowheader").find((cell) => cell.textContent?.startsWith(versions)),
      `row ${versions}`,
    );
    return ["Reported", "Resolved here"].filter((word) => within(header).queryByText(word) !== null);
  };

  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    signIn();
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, myNamespaces: null, whoami: null });
  });

  // Fails when the read names a kind or a key beside the report (the server refuses it),
  // when the table is drawn as a memory's, or when a row the answer ties to the report
  // carries no mark.
  it("opened by a report it sends report_id, and marks the reported and the resolving revision", async () => {
    getRevisionRuns.mockResolvedValue(
      document([
        revision({
          versions: ["4"],
          written_at: null,
          reports: { open: 0, closed: 0, ids: [] },
          resolved_reports: [REPORT],
        }),
        revision({
          versions: ["7"],
          written_at: null,
          reports: { open: 0, closed: 1, ids: [REPORT] },
          resolved_reports: [],
        }),
      ]),
    );
    showReport();
    const rows = within(await table()).getAllByRole("row");
    expect(sent(0)).toEqual({ reportId: REPORT, since: expect.any(String), limit: 10, runNamespaces: [] });
    // The columns are the answer's kind: a document has no Written and no Reliance.
    expect(rows[0].textContent).toBe("CompareVersionsFirst servedLast servedRunsGradesReaders");
    // The ids tie the rows, whatever the versions say.
    expect(badges("7")).toEqual(["Reported"]);
    expect(badges("4")).toEqual(["Resolved here"]);
    // The reported revision starts unfolded.
    expect(screen.getByRole("button", { name: "7" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: "4" })).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("Served before")).toBeNull();
    cleanup();

    // A reader the server sends no report ids: the one row that holds each version.
    getRevisionRuns.mockResolvedValue(
      document([revision({ versions: ["4"], written_at: null }), revision({ versions: ["3"], written_at: null })]),
    );
    showReport();
    await table();
    expect(badges("3")).toEqual(["Reported"]);
    expect(badges("4")).toEqual(["Resolved here"]);
  });

  // Fails when a version that does not name one row marks a row: the server ties a report
  // by content too, and a guess would mark the wrong revision.
  it("a version two rows hold marks neither", async () => {
    getRevisionRuns.mockResolvedValue(
      document(
        [revision({ versions: ["3", "4"], written_at: null }), revision({ versions: ["3"], written_at: null })],
        { report: report({ resolution_revision: "" }) },
      ),
    );
    showReport();
    await table();
    expect(badges("3, 4")).toEqual([]);
    expect(badges("3")).toEqual([]);
  });

  // Fails when a report older than the window opens a panel with no way to its revision.
  it("a report whose version is not listed offers Served before", async () => {
    getRevisionRuns.mockResolvedValue(
      document([revision({ versions: ["4"], written_at: null })], { report: report({ target_version: "2" }) }),
    );
    showReport();
    await table();
    expect(badges("4")).toEqual(["Resolved here"]);
    expect(screen.getByLabelText("Served before")).toBeVisible();
    // The sentence is about a list at the op's bound, which this one is not.
    expect(screen.queryByText(EARLIER)).toBeNull();
  });

  // Fails when a day after today moves the window: the op's window ends now at the latest.
  it("a later day than today sends no until", async () => {
    getRevisionRuns.mockResolvedValue(
      document([revision({ versions: ["4"], written_at: null })], { report: report({ target_version: "2" }) }),
    );
    showReport();
    await table();
    fireEvent.change(screen.getByLabelText("Served before"), { target: { value: localDay(1) } });
    fireEvent.change(screen.getByLabelText("Served before"), { target: { value: localDay(-1) } });
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(2));
    // The later day read nothing: the one read after the first is the earlier day's.
    expect(sent(0)).not.toHaveProperty("until");
    expect(sent(1).until).toBeDefined();
    fireEvent.change(screen.getByLabelText("Served before"), { target: { value: localDay(1) } });
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(3));
    expect(sent(2)).not.toHaveProperty("until");
  });

  // Fails when a report with no item draws an empty table or the panel's own line about a
  // window: the server's sentence is the whole answer.
  it("a report that names no item shows the server's sentence and no table", async () => {
    const SENTENCE = "This report names no item, so there is no revision to list.";
    getRevisionRuns.mockResolvedValue(
      answer([], {
        found: false,
        kind: "",
        key: "",
        report: report({ target_version: "", resolution_revision: "" }),
        reason: "report_names_no_item",
        statement: SENTENCE,
      }),
    );
    showReport();
    expect(await screen.findByText(SENTENCE)).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText(/No served read recorded/)).toBeNull();
    expect(screen.queryByLabelText("Served before")).toBeNull();
    // Fails when the panel says what a comparison needs where there is no item to compare.
    expect(screen.queryByText(NEEDS_TWO)).toBeNull();
  });

  // Fails when Compare, the count of revisions or the way to more of them stands over rows
  // the panel does not draw: an answer of a kind this build does not know lists no revision.
  it("a report's item of a kind the panel does not know offers no comparison", async () => {
    const SENTENCE = "The record holds reads of 14 revisions of this bundle.";
    getRevisionRuns.mockResolvedValue(
      answer([revision({ versions: ["4"] }), revision({ versions: ["3"] })], {
        kind: "bundle",
        revisions_total: 14,
        report: report({ target_version: "", resolution_revision: "" }),
        statement: SENTENCE,
      }),
    );
    showReport();
    expect(await screen.findByText(SENTENCE)).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("button", { name: "Compare" })).toBeNull();
    expect(screen.queryByText(NEEDS_TWO)).toBeNull();
    expect(screen.queryByText(/most recently served of/)).toBeNull();
    expect(moreButton()).toBeNull();
  });

  // Fails on a badge with no text, a date field with no label, or a focusable cell axe refuses.
  it("passes the accessibility check with a report's badges and the date field", async () => {
    const rows = [
      revision({ versions: ["4"], written_at: null, resolved_reports: [REPORT] }),
      revision({ versions: ["3"], written_at: null, reports: { open: 1, closed: 0, ids: [REPORT] } }),
    ];
    getRevisionRuns.mockResolvedValue(document(rows));
    const marked = showReport();
    await table();
    expect(badges("3")).toEqual(["Reported"]);
    expect(badges("4")).toEqual(["Resolved here"]);
    expect(await axeViolations(marked.container)).toEqual([]);
    cleanup();
    // The reported version is not listed: the date field stands beside the window.
    getRevisionRuns.mockResolvedValue(document(rows.slice(0, 1), { report: report({ target_version: "2" }) }));
    const dated = showReport();
    await table();
    expect(screen.getByLabelText("Served before")).toBeVisible();
    expect(await axeViolations(dated.container)).toEqual([]);
  });
});

// The comparison of two served revisions: a checkbox on each row, the Compare button and
// the panel under the table. The page orders the two versions and formats numbers; every
// figure, sentence and suite count on the panel is the server's.

// One nanosecond apart: as JavaScript numbers the two are equal.
const OLDER = "1796308329123456789";
const NEWER = "1796308329123456790";
const NOTE =
  "The counts describe the runs listed. A difference between the two sides is an association, not a cause: the runs differ in more than the revision they were served.";
const STATEMENT = "Baseline: 10 runs, 6 passed and 2 failed. Compared: 5 runs, 4 passed and 1 failed.";
const NOT_COMPARABLE = "This revision has no recorded version, so it cannot be compared.";
const SHARED_VERSIONS = "Another revision in this window holds each version of this one, so it cannot be compared.";
const MORE_SUITES = "More suite revisions hold a result set than are listed here.";
const TWO_SELECTED = "Two revisions are selected. Clear one to pick another.";
const SELECT_TWO = "Select two revisions to compare.";
const NEEDS_TWO = "A comparison needs two revisions with a recorded version.";
const CANNOT_COMPARE = "This server cannot compare revisions.";
const DIFFERS = "Differs between the sides";
const NO_SET = "no set under this revision's stored hash";
const TOO_WIDE =
  "the query needs more rows, time or memory than this deployment allows one request; narrow it (a shorter window or a narrower task set)";
const NO_FILTER = { agent: [], environment: [], model: [], consumer: [] };

const values = (top: [string, number][] = [], other = 0): CompareRevisionsValues => ({
  top: top.map(([value, runs]) => ({ value, runs })),
  other,
});

const side = (over: Partial<CompareRevisionsSide> = {}): CompareRevisionsSide => ({
  versions: [OLDER],
  runs: 10,
  grades: { pass: 6, fail: 2, ungraded: 2 },
  pass_share: 0.75,
  pass_share_interval: { low: 0.4093, high: 0.9285 },
  reported: 4,
  retrieved_only: 5,
  reliance_unknown: 1,
  duration_ms_p50: 42_000,
  duration_ms_p90: 95_000,
  runs_without_duration: 1,
  values: {
    agent: values([["coder", 10]]),
    environment: values(),
    model: values([
      ["m-large", 7],
      ["m-small", 3],
    ]),
    consumer: values(),
  },
  runs_examined: 10,
  runs_elsewhere: 0,
  runs_ambiguous: 0,
  session_runs: 0,
  cost: { agent_execution_usd: 1.25, turns: 40, runs_with_cost: 8, runs_cost_unknown: 2 },
  ...over,
});

/** The compared side: the newer revision, with fewer runs. */
const newer = (over: Partial<CompareRevisionsSide> = {}): CompareRevisionsSide =>
  side({
    versions: [NEWER],
    runs: 5,
    grades: { pass: 4, fail: 1, ungraded: 0 },
    pass_share: 0.8,
    pass_share_interval: { low: 0.3755, high: 0.9638 },
    reported: 3,
    retrieved_only: 2,
    reliance_unknown: 0,
    duration_ms_p50: 30_000,
    duration_ms_p90: 61_000,
    runs_without_duration: 0,
    values: {
      agent: values([["coder", 5]]),
      environment: values(),
      model: values([
        ["m-large", 4],
        ["m-tiny", 1],
      ]),
      consumer: values(),
    },
    runs_examined: 5,
    cost: { agent_execution_usd: 0.5, turns: 12, runs_with_cost: 5, runs_cost_unknown: 0 },
    ...over,
  });

const comparison = (over: Partial<CompareRevisionsResponse> = {}): CompareRevisionsResponse => ({
  found: true,
  kind: "memory",
  key: "deploy_window",
  since: "2026-11-10T00:00:00Z",
  until: "2026-12-10T00:00:00Z",
  baseline: side(),
  compared: newer(),
  missing: [],
  truncated: false,
  served_both: 3,
  outside_task_set: 0,
  differs: [],
  cost_not_included: ["capture", "extraction", "curation", "embedding", "indexing", "serving"],
  shared_preparation: "not attributed",
  suites: null,
  suites_note: "",
  suites_truncated: false,
  statement: STATEMENT,
  note: NOTE,
  ...over,
});

const box = (versions: string) => screen.getByRole("checkbox", { name: `Compare the revision at ${versions}` });
const compareButton = () => screen.getByRole("button", { name: "Compare" });
const windowButton = (label: string) =>
  within(screen.getByRole("group", { name: "Window" })).getByRole("button", { name: label });
const panel = () => screen.findByRole("table", { name: "Comparison" });
/** What the nth comparison sent. */
const asked = (n: number) => must(compareRevisions.mock.calls[n], `comparison ${n}`)[1];
/** The cells of the comparison's row `name`: the baseline's, then the compared side's. */
const figure = (name: string) => {
  const head = within(screen.getByRole("table", { name: "Comparison" })).getByRole("rowheader", { name });
  return within(must(head.closest("tr"), `the row ${name}`))
    .getAllByRole("cell")
    .map((cell) => cell.textContent);
};
/** The chips of one filter group, as text. */
const chips = (group: string) =>
  within(screen.getByRole("group", { name: group }))
    .getAllByRole("button")
    .map((chip) => chip.textContent);

/** Fails unless `control` is unavailable as the design guide has it: marked, described by
 *  `reason`, still focusable and never natively disabled. */
function expectUnavailable(control: HTMLElement, reason: string) {
  expect(control).toHaveAttribute("aria-disabled", "true");
  expect(control).toHaveAccessibleDescription(reason);
  expect(control).not.toBeDisabled();
  control.focus();
  expect(control).toHaveFocus();
}

/** Lists the newer revision over the older, ticks both and presses Compare. */
async function openComparison(props: Partial<Parameters<typeof ServedRevisions>[0]> = {}) {
  getRevisionRuns.mockResolvedValue(
    answer([revision({ versions: [NEWER] }), revision({ versions: [OLDER] })], { kind: props.kind ?? "memory" }),
  );
  const view = show(props);
  await table();
  fireEvent.click(box(NEWER));
  fireEvent.click(box(OLDER));
  fireEvent.click(compareButton());
  return view;
}

describe("ServedRevisions comparison", () => {
  beforeEach(() => {
    getRevisionRuns.mockReset();
    compareRevisions.mockReset();
    localStorage.clear();
    signIn();
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, myNamespaces: null, whoami: null });
  });

  // Fails when `baseline` is not the lower version, when a version is sent as a number,
  // when `since`, `until` or the run namespaces differ from the listing's, or when a
  // revision is named by a version another listed revision holds.
  it("compares two selected revisions with the older as baseline", async () => {
    signIn(others(2));
    compareRevisions.mockResolvedValue(comparison());
    await openComparison();
    await panel();
    expect(compareRevisions).toHaveBeenCalledTimes(1);
    expect(compareRevisions.mock.calls[0][0]).toEqual({ org: "dev", namespace: "team" });
    expect(asked(0)).toEqual({
      kind: "memory",
      key: "deploy_window",
      baseline: OLDER,
      compared: NEWER,
      taskSet: NO_FILTER,
      runNamespaces: ["ns-000", "ns-001"],
      since: "2026-11-10T00:00:00Z",
      until: "2026-12-10T00:00:00Z",
    });
    expect(asked(0).runNamespaces).toEqual(sent(0).runNamespaces);
    // The sides are named as the section prints a revision.
    expect(screen.getByText("Baseline:").parentElement?.textContent).toBe(`Baseline: ${OLDER}`);
    expect(screen.getByText("Compared:").parentElement?.textContent).toBe(`Compared: ${NEWER}`);
    cleanup();

    // The older revision listed and ticked first: the order on the page decides nothing.
    compareRevisions.mockClear();
    getRevisionRuns.mockResolvedValue(answer([revision({ versions: [OLDER] }), revision({ versions: [NEWER] })]));
    show();
    await table();
    fireEvent.click(box(OLDER));
    fireEvent.click(box(NEWER));
    fireEvent.click(compareButton());
    await panel();
    expect(asked(0)).toMatchObject({ baseline: OLDER, compared: NEWER });
    cleanup();

    // A revision of several versions is named by its lowest. After the listing fell back to
    // the item's namespace alone, the comparison names no other namespace either.
    const EARLIER = "1796308320000000000";
    compareRevisions.mockClear();
    getRevisionRuns.mockReset();
    getRevisionRuns
      .mockRejectedValueOnce(refusal(403, "the caller may not read namespace ns-001"))
      .mockResolvedValue(answer([revision({ versions: [OLDER, NEWER] }), revision({ versions: [EARLIER] })]));
    show();
    await table();
    fireEvent.click(box(`${OLDER}, ${NEWER}`));
    fireEvent.click(box(EARLIER));
    fireEvent.click(compareButton());
    await panel();
    expect(asked(0)).toMatchObject({ baseline: EARLIER, compared: OLDER, runNamespaces: [] });
    cleanup();

    // Two revisions that share their lowest version: each is named by the lowest version
    // it alone holds, since the server refuses a version that two revisions hold.
    compareRevisions.mockClear();
    getRevisionRuns.mockReset();
    getRevisionRuns.mockResolvedValue(
      answer([revision({ versions: [EARLIER, NEWER] }), revision({ versions: [EARLIER, OLDER] })]),
    );
    show();
    await table();
    fireEvent.click(box(`${EARLIER}, ${NEWER}`));
    expect(box(`${EARLIER}, ${NEWER}`)).toBeChecked();
    expect(box(`${EARLIER}, ${OLDER}`)).not.toBeChecked();
    fireEvent.click(box(`${EARLIER}, ${OLDER}`));
    fireEvent.click(compareButton());
    await panel();
    expect(asked(0)).toMatchObject({ baseline: OLDER, compared: NEWER });
    expect(screen.getByText("Baseline:").parentElement?.textContent).toBe(`Baseline: ${EARLIER}, ${OLDER}`);
    cleanup();

    // Two revisions that hold one version and no other: no version names either.
    compareRevisions.mockClear();
    getRevisionRuns.mockResolvedValue(answer([revision({ versions: [OLDER] }), revision({ versions: [OLDER] })]));
    show();
    await table();
    const twins = screen.getAllByRole("checkbox", { name: `Compare the revision at ${OLDER}` });
    expect(twins).toHaveLength(2);
    for (const twin of twins) {
      expectUnavailable(twin, SHARED_VERSIONS);
      fireEvent.click(twin);
    }
    for (const twin of twins) expect(twin).not.toBeChecked();
    expectUnavailable(compareButton(), SELECT_TWO);
    fireEvent.click(compareButton());
    expect(compareRevisions).not.toHaveBeenCalled();
  });

  // Fails when the checkbox of a revision with no version can be pressed, is natively
  // disabled or carries no reason; the same for a third row once two are selected and for
  // the button before two are.
  it("disables the control of a revision that cannot be compared", async () => {
    const THIRD = "1796308320000000000";
    getRevisionRuns.mockResolvedValue(
      answer([
        revision({ versions: [NEWER] }),
        revision({ versions: [OLDER] }),
        revision({ versions: [THIRD] }),
        revision({ versions: [], written_at: null, comparable: false }),
        revision({ versions: [], written_at: null, comparable: false, revision_recorded: false }),
      ]),
    );
    show();
    const rows = within(await table()).getAllByRole("row");
    expect(rows[0].textContent).toMatch(/^CompareVersions/);
    const hashOnly = screen.getByRole("checkbox", { name: "Compare the revision with no recorded version" });
    expectUnavailable(hashOnly, NOT_COMPARABLE);
    // The focused checkbox shows its reason: a keyboard reaches it.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(NOT_COMPARABLE);
    fireEvent.click(hashOnly);
    expect(hashOnly).not.toBeChecked();
    expectUnavailable(
      screen.getByRole("checkbox", { name: "Compare the reads with no recorded revision" }),
      NOT_COMPARABLE,
    );

    // The button before two are selected.
    expectUnavailable(compareButton(), SELECT_TWO);
    fireEvent.click(box(NEWER));
    expect(box(NEWER)).toBeChecked();
    expectUnavailable(compareButton(), SELECT_TWO);
    fireEvent.click(compareButton());
    expect(compareRevisions).not.toHaveBeenCalled();
    fireEvent.click(box(OLDER));
    expect(compareButton()).not.toHaveAttribute("aria-disabled");

    // A third row once two are selected.
    expectUnavailable(box(THIRD), TWO_SELECTED);
    fireEvent.click(box(THIRD));
    expect(box(THIRD)).not.toBeChecked();
    expect(box(NEWER)).toBeChecked();
    expect(box(OLDER)).toBeChecked();
    // Clearing one frees it.
    fireEvent.click(box(OLDER));
    expect(box(THIRD)).not.toHaveAttribute("aria-disabled");
    fireEvent.click(box(THIRD));
    expect(box(THIRD)).toBeChecked();
    expect(screen.queryByText(NEEDS_TWO)).toBeNull();
    cleanup();

    // Fewer than two revisions with a version: no checkbox, no button, one line.
    getRevisionRuns.mockResolvedValue(
      answer([revision(), revision({ versions: [], written_at: null, comparable: false })]),
    );
    show();
    expect((await rowTexts())[0]).toMatch(/^Versions/);
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Compare" })).toBeNull();
    expect(screen.getByText(NEEDS_TWO)).toBeVisible();
  });

  // Fails when a side with no known cost shows an amount.
  it("shows unknown cost as unknown, never as zero", async () => {
    compareRevisions.mockResolvedValue(
      comparison({
        compared: newer({ cost: { agent_execution_usd: null, turns: 0, runs_with_cost: 0, runs_cost_unknown: 5 } }),
      }),
    );
    await openComparison();
    const shown = await panel();
    expect(figure("Agent execution cost")).toEqual(["$1.25", "unknown"]);
    expect(figure("Turns")).toEqual(["40", "0"]);
    expect(figure("Runs with a cost")).toEqual(["8", "0"]);
    expect(figure("Runs with unknown cost")).toEqual(["2", "5"]);
    expect(shown.textContent).not.toContain("$0");
  });

  // Fails on "0%" or on an interval for a side whose share is null.
  it("shows no share for a side with no graded run", async () => {
    compareRevisions.mockResolvedValue(
      comparison({
        compared: newer({ grades: { pass: 0, fail: 0, ungraded: 5 }, pass_share: null, pass_share_interval: null }),
      }),
    );
    await openComparison();
    await panel();
    expect(figure("Runs")).toEqual(["10", "5"]);
    expect(figure("Passed")).toEqual(["6", "0"]);
    expect(figure("Failed")).toEqual(["2", "0"]);
    expect(figure("Ungraded")).toEqual(["2", "5"]);
    expect(figure("Pass share")).toEqual(["75% (40.93% to 92.85%)", "no graded run"]);
    cleanup();

    // A side with no duration says so, where the other prints the Runs page's durations.
    compareRevisions.mockResolvedValue(
      comparison({ compared: newer({ duration_ms_p50: null, duration_ms_p90: null, runs_without_duration: 5 }) }),
    );
    await openComparison();
    await panel();
    expect(figure("Median duration")).toEqual(["42s", "no duration recorded"]);
    expect(figure("90th percentile duration")).toEqual(["1m 35s", "no duration recorded"]);
    expect(figure("Runs with no duration")).toEqual(["1", "5"]);
  });

  // Fails when a sentence of the server's is reworded or missing, a figure that belongs to
  // neither column is, or the table gains a column that ranks the sides.
  it("shows the server's note and statement verbatim", async () => {
    compareRevisions.mockResolvedValue(comparison({ outside_task_set: 2 }));
    await openComparison();
    const shown = await panel();
    expect(screen.getByText(NOTE)).toBeVisible();
    expect(screen.getByText(STATEMENT)).toBeVisible();
    expect(screen.getByText("Runs served both revisions: 3")).toBeVisible();
    expect(screen.getByText("Runs outside the filters: 2")).toBeVisible();
    expect(
      screen.getByText("Not in the cost: capture, extraction, curation, embedding, indexing, serving"),
    ).toBeVisible();
    expect(screen.getByText("Shared preparation: not attributed")).toBeVisible();
    const head = within(shown).getAllByRole("row")[0];
    expect(
      within(head)
        .getAllByRole("columnheader")
        .map((th) => th.textContent),
    ).toEqual(["Baseline", "Compared"]);
  });

  // Fails when the second request's task set lacks the value, when the chip is gone after
  // the filtered answer, or when a field the answer says differs carries no badge.
  it("filters by a task-set value and reads again", async () => {
    const MODELS = [
      "m-large · Baseline 7 · Compared 4",
      "m-small · Baseline 3 · Compared —",
      "m-tiny · Baseline — · Compared 1",
    ];
    const none = { agent: values(), environment: values(), model: values(), consumer: values() };
    const unfiltered = comparison({
      baseline: side({
        values: {
          ...none,
          agent: values([["coder", 10]]),
          model: values(
            [
              ["m-large", 7],
              ["m-small", 3],
            ],
            2,
          ),
        },
      }),
      differs: ["model"],
    });
    const filtered = comparison({
      baseline: side({ runs: 7, values: { ...none, agent: values([["coder", 7]]), model: values([["m-large", 7]]) } }),
      compared: newer({ runs: 4, values: { ...none, agent: values([["coder", 4]]), model: values([["m-large", 4]]) } }),
      outside_task_set: 4,
    });
    compareRevisions.mockResolvedValueOnce(unfiltered).mockResolvedValueOnce(filtered).mockResolvedValue(unfiltered);
    await openComparison();
    await panel();
    expect(chips("Model")).toEqual(MODELS);
    expect(chips("Agent")).toEqual(["coder · Baseline 10 · Compared 5"]);
    const models = () => screen.getByRole("group", { name: "Model" });
    // The runs past the ten values listed are text, not a chip.
    expect(within(models()).getByText("Other values: Baseline 2, Compared 0")).toBeVisible();
    expect(within(models()).getByText(DIFFERS)).toBeVisible();
    expect(within(screen.getByRole("group", { name: "Agent" })).queryByText(DIFFERS)).toBeNull();
    // A field with no value on either side draws no group.
    expect(screen.queryByRole("group", { name: "Environment" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Client" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();

    const chip = (value: string) => screen.getByRole("button", { name: new RegExp(`^${value} `) });
    expect(chip("m-large")).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(chip("m-large"));
    await waitFor(() => expect(compareRevisions).toHaveBeenCalledTimes(2));
    expect(asked(1)).toEqual({ ...asked(0), taskSet: { ...NO_FILTER, model: ["m-large"] } });
    await waitFor(() => expect(figure("Runs")).toEqual(["7", "4"]));
    // The filtered answer lists one model; the chips stay the unfiltered answer's.
    expect(chips("Model")).toEqual(MODELS);
    expect(chip("m-large")).toHaveAttribute("aria-pressed", "true");
    expect(chip("m-small")).toHaveAttribute("aria-pressed", "false");
    // The filtered sides hold the same model, as their answer says.
    expect(within(models()).queryByText(DIFFERS)).toBeNull();
    expect(screen.getByText("Runs outside the filters: 4")).toBeVisible();

    // A second value joins the field's list; Clear filters empties all four.
    fireEvent.click(chip("m-tiny"));
    await waitFor(() => expect(compareRevisions).toHaveBeenCalledTimes(3));
    expect(asked(2).taskSet).toEqual({ ...NO_FILTER, model: ["m-large", "m-tiny"] });
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(compareRevisions).toHaveBeenCalledTimes(4));
    expect(asked(3).taskSet).toEqual(NO_FILTER);
    expect(chip("m-large")).toHaveAttribute("aria-pressed", "false");
    // The button left with the filters: the focus is on the panel's heading.
    expect(screen.getByRole("heading", { name: "Comparison" })).toHaveFocus();
  });

  // Fails when a side with no result set reads as a row of zeros or as nothing recorded,
  // or when a list the server cut reads as every suite revision that holds a set.
  it("says no set under the stored hash, not none recorded", async () => {
    const SUITES_NOTE =
      "Result sets are matched by the content hash the read record stored, so a set recorded under another hash of the same value is not shown.";
    const held = comparison({
      suites: [
        {
          suite: "finance",
          revision: 2,
          baseline: { sets: 3, passed: 5, failed: 1, unavailable: 0 },
          compared: null,
        },
      ],
      suites_note: SUITES_NOTE,
    });
    // More suite revisions hold a set than the answer lists: a line under the table says so.
    compareRevisions.mockResolvedValue({ ...held, suites_truncated: true });
    await openComparison();
    await screen.findByRole("table", { name: "Regression suites" });
    expect(screen.getByText(MORE_SUITES)).toBeVisible();
    cleanup();

    compareRevisions.mockResolvedValue(held);
    await openComparison();
    const suites = await screen.findByRole("table", { name: "Regression suites" });
    expect(screen.getByRole("heading", { name: "Regression suites" })).toBeVisible();
    expect(screen.getByText(SUITES_NOTE)).toBeVisible();
    const row = within(suites).getAllByRole("row")[1];
    expect(within(row).getByRole("link", { name: "finance" })).toHaveAttribute(
      "href",
      "/admin/suites?namespace=team&suite=finance&revision=2",
    );
    expect(
      within(row)
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual(["2", "Sets 3Passed 5Failed 1Unavailable 0", NO_SET]);
    // The whole list: no line says more exist.
    expect(screen.queryByText(MORE_SUITES)).toBeNull();
    cleanup();

    // No suite holds a set for either content: the block says so, with no table.
    compareRevisions.mockResolvedValue(comparison({ suites: [], suites_note: SUITES_NOTE }));
    await openComparison();
    expect(await screen.findByText("No suite has a result set for either revision.")).toBeVisible();
    expect(screen.queryByRole("table", { name: "Regression suites" })).toBeNull();
  });

  // Fails when a caller the server sent no suites to sees the block.
  it("shows suite sets only when the server sent them", async () => {
    compareRevisions.mockResolvedValue(comparison({ suites: null }));
    const { container } = await openComparison();
    await panel();
    expect(screen.queryByRole("heading", { name: "Regression suites" })).toBeNull();
    expect(container.textContent).not.toMatch(/suite/i);
  });

  // Fails when a version the record does not hold reads as a side with no runs.
  it("names the side the record does not hold", async () => {
    const missing = (sides: string[]) =>
      comparison({ found: false, baseline: null, compared: null, missing: sides, served_both: 0, statement: "" });
    compareRevisions.mockResolvedValue(missing(["compared"]));
    await openComparison();
    expect(await screen.findByText("The record holds no read of the compared revision in this window.")).toBeVisible();
    expect(screen.queryByText(/of the baseline revision/)).toBeNull();
    expect(screen.queryByRole("table", { name: "Comparison" })).toBeNull();
    cleanup();

    compareRevisions.mockResolvedValue(missing(["baseline", "compared"]));
    await openComparison();
    expect(await screen.findByText("The record holds no read of the baseline revision in this window.")).toBeVisible();
    expect(screen.getByText("The record holds no read of the compared revision in this window.")).toBeVisible();
  });

  // Fails when a refused read takes the chips or the window control with it, or reads as
  // a failure to try again.
  it("keeps the window and the filters usable after a refusal", async () => {
    compareRevisions
      .mockResolvedValueOnce(comparison())
      .mockRejectedValueOnce(refusal(422, TOO_WIDE))
      .mockResolvedValue(comparison());
    await openComparison();
    await panel();
    const large = () => screen.getByRole("button", { name: /^m-large / });
    fireEvent.click(large());
    expect((await screen.findByRole("alert")).textContent).toBe(TOO_WIDE);
    expect(screen.queryByRole("table", { name: "Comparison" })).toBeNull();
    // The same read answers the same: narrowing it is what there is to do.
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(large()).toHaveAttribute("aria-pressed", "true");
    expect(large()).not.toHaveAttribute("aria-disabled");
    fireEvent.click(large());
    await panel();
    expect(compareRevisions).toHaveBeenCalledTimes(3);
    expect(asked(2).taskSet).toEqual(NO_FILTER);
    fireEvent.click(windowButton("7 days"));
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(2));
    cleanup();

    // A first read that is refused: its words, under a window control that still reads.
    getRevisionRuns.mockReset();
    compareRevisions.mockReset();
    compareRevisions.mockRejectedValue(refusal(422, TOO_WIDE));
    await openComparison();
    expect((await screen.findByRole("alert")).textContent).toBe(TOO_WIDE);
    fireEvent.click(windowButton("7 days"));
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(2));
    cleanup();

    // Any other failure is the read's to try again.
    getRevisionRuns.mockReset();
    compareRevisions.mockReset();
    compareRevisions.mockRejectedValueOnce(refusal(500, "the store did not answer")).mockResolvedValue(comparison());
    await openComparison();
    expect((await screen.findByRole("alert")).textContent).toMatch(
      /^Couldn't load the comparison: .*the store did not answer/,
    );
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await panel();
    expect(compareRevisions).toHaveBeenCalledTimes(2);
  });

  // Fails when a server a release behind shows an error, keeps a control that cannot
  // answer, or brings it back with the next listing.
  it("withdraws the control on a server that cannot compare", async () => {
    compareRevisions.mockRejectedValue(refusal(404, "Not Found"));
    await openComparison();
    expect(await screen.findByText(CANNOT_COMPARE)).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("heading", { name: "Comparison" })).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Compare" })).toBeNull();
    // The listing stays, and the next one does not bring the control back.
    expect((await rowTexts())[0]).toMatch(/^Versions/);
    fireEvent.click(windowButton("7 days"));
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(2));
    await table();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Compare" })).toBeNull();
    expect(screen.getByText(CANNOT_COMPARE)).toBeVisible();
    expect(compareRevisions).toHaveBeenCalledTimes(1);
  });

  // Fails when a document's comparison draws rows the server answers null for.
  it("hides the reliance rows for a document", async () => {
    const document = { reported: null, retrieved_only: null, reliance_unknown: null };
    compareRevisions.mockResolvedValue(
      comparison({ kind: "document", key: "docs://runbook", baseline: side(document), compared: newer(document) }),
    );
    await openComparison({ kind: "document", itemKey: "docs://runbook" });
    const shown = await panel();
    expect(asked(0)).toMatchObject({ kind: "document", key: "docs://runbook" });
    expect(within(shown).queryByRole("rowheader", { name: "Reported as relied on" })).toBeNull();
    expect(within(shown).queryByRole("rowheader", { name: "Retrieved only" })).toBeNull();
    expect(within(shown).queryByRole("rowheader", { name: "Reliance unknown" })).toBeNull();
    expect(figure("Runs")).toEqual(["10", "5"]);
    cleanup();

    // A memory's comparison has the three.
    compareRevisions.mockResolvedValue(comparison());
    await openComparison();
    await panel();
    expect(figure("Reported as relied on")).toEqual(["4", "3"]);
    expect(figure("Retrieved only")).toEqual(["5", "2"]);
    expect(figure("Reliance unknown")).toEqual(["1", "0"]);
  });

  // Fails when another window keeps the panel of the earlier one, drops a selected
  // revision it still lists, or keeps one it no longer does.
  it("keeps a selected revision the new listing still holds", async () => {
    const LATER = "1796308331000000000";
    compareRevisions.mockResolvedValue(comparison());
    await openComparison();
    await panel();
    // Seven days hold the newer revision and one served since; the older is gone.
    getRevisionRuns.mockResolvedValue(answer([revision({ versions: [LATER] }), revision({ versions: [NEWER] })]));
    fireEvent.click(windowButton("7 days"));
    await table();
    expect(screen.queryByRole("heading", { name: "Comparison" })).toBeNull();
    expect(box(NEWER)).toBeChecked();
    expect(box(LATER)).not.toBeChecked();
    expect(box(LATER)).not.toHaveAttribute("aria-disabled");
    expectUnavailable(compareButton(), SELECT_TWO);
    expect(compareRevisions).toHaveBeenCalledTimes(1);
    // The pair is made up again, in the new window.
    fireEvent.click(box(LATER));
    fireEvent.click(compareButton());
    await panel();
    expect(asked(1)).toMatchObject({ baseline: NEWER, compared: LATER });
  });

  // Fails on an unnamed checkbox or chip, an unavailable control with no description, or
  // a table without headers.
  it("passes the accessibility check with the comparison open", async () => {
    compareRevisions.mockResolvedValue(
      comparison({
        differs: ["model"],
        suites: [
          {
            suite: "finance",
            revision: 2,
            baseline: { sets: 3, passed: 5, failed: 1, unavailable: 0 },
            compared: null,
          },
        ],
        suites_note: "Result sets are matched by the content hash the read record stored.",
      }),
    );
    getRevisionRuns.mockResolvedValue(
      answer([
        revision({ versions: [NEWER] }),
        revision({ versions: [OLDER] }),
        revision({ versions: ["1796308320000000000"] }),
        revision({ versions: [], written_at: null, comparable: false }),
      ]),
    );
    const { container } = show();
    await table();
    fireEvent.click(box(NEWER));
    fireEvent.click(box(OLDER));
    fireEvent.click(compareButton());
    await panel();
    fireEvent.click(screen.getByRole("button", { name: /^m-large / }));
    await waitFor(() => expect(compareRevisions).toHaveBeenCalledTimes(2));
    await panel();
    expect(await axeViolations(container)).toEqual([]);
  });
});
