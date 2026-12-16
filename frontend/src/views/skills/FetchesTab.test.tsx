import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, getRevisionRuns, skillUsage, type SkillUsageResponse } from "../../api";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { FetchesTab } from "./FetchesTab";
// Loaded with the file: the tab imports the section when it draws, and a test's time
// bound is not for that first load.
import "../../flows/ServedRevisions";

// The Fetches tab: the window its counts cover, the server's sentences for one skill's
// counts, a row for each revision that was fetched, and who fetched it for an administrator
// of the namespace alone.

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  skillUsage: vi.fn(),
  getRevisionRuns: vi.fn(),
}));

const REPORT =
  "Counts cover the last 30 days and are lower bounds: the request ledger can drop a row, so each number reads as at least that many.";
const SKILL = "Revision 2 was fetched by at least 3 sessions of at least 2 principals in the last 30 days.";

/** What the page's read answered: one revision fetched, and one that only inspectors read. */
const ANSWER: SkillUsageResponse = {
  window_days: 30,
  statement: REPORT,
  skills: [
    {
      namespace: "ns",
      name: "deploy-notes",
      published_revision: 2,
      published_at: "2026-01-02 10:00:00",
      fetches: [
        {
          revision: 2,
          content_sha256: "a".repeat(64),
          sessions: 3,
          subjects: 2,
          last_at: "2026-01-05 10:00:00.000",
          inspector_fetches: 4,
        },
        { revision: 1, content_sha256: "b".repeat(64), sessions: 0, subjects: 0, last_at: null, inspector_fetches: 1 },
      ],
      stale: [],
      statement: SKILL,
    },
  ],
};

/** The same skill as the read that names who fetched answers it. */
const WITH_SUBJECTS: SkillUsageResponse = {
  ...ANSWER,
  skills: [
    {
      ...ANSWER.skills[0],
      subjects: [
        {
          subject: "sa:deploy-bot",
          revision: 2,
          transport: "mcp",
          consumer: "agent-host",
          first_at: "2026-01-03 10:00:00.000",
          last_at: "2026-01-05 10:00:00.000",
        },
        {
          subject: "alice",
          revision: 2,
          transport: "http",
          consumer: "loom-cli",
          first_at: "2026-01-04 10:00:00.000",
          last_at: "2026-01-04 11:00:00.000",
        },
      ],
    },
  ],
};

const usage = { answer: ANSWER, error: null };

/** Signs in `alice` with one role on `ns`. */
function signIn(role: "admin" | "viewer") {
  useStore.setState({
    authed: true,
    identity: { org: "dev", namespace: "other", agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "dev", roles: [role], namespaces: ["ns"] },
    myNamespaces: [
      {
        namespace: "ns",
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
        kind: "memory",
      },
    ],
  });
  resetNamespaceRoleCache();
}

describe("The Fetches tab", () => {
  beforeEach(() => {
    vi.mocked(skillUsage).mockResolvedValue(WITH_SUBJECTS);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if the tab writes a sentence of its own for the counts, drops the server's
  // statement of what they cannot see, or words a fetch as an install or a use.
  it("says fetched, never installed", async () => {
    signIn("viewer");
    const { container } = render(
      <FetchesTab namespace="ns" name="deploy-notes" usage={usage} days={30} onDays={() => {}} onRetry={() => {}} />,
    );
    expect(screen.getByText(SKILL)).toBeVisible();
    expect(screen.getByText(REPORT)).toBeVisible();
    const table = screen.getByRole("table", { name: "Fetches of each revision" });
    const rows = within(table).getAllByRole("row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "RevisionSessionsPrincipalsLast fetchedLooks",
      expect.stringMatching(/^2at least 3at least 2.+4$/),
      "1at least 0at least 0—1",
    ]);
    expect(container.textContent).toMatch(/fetch/i);
    expect(container.textContent).not.toMatch(/install|in use|active|adopt/i);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the read that names who fetched is made for a caller the server refuses it
  // to, or if an administrator's tab does not make it or draws its rows in other words.
  it("shows who fetched only to an administrator", async () => {
    signIn("viewer");
    render(
      <FetchesTab namespace="ns" name="deploy-notes" usage={usage} days={30} onDays={() => {}} onRetry={() => {}} />,
    );
    expect(screen.getByText(SKILL)).toBeVisible();
    expect(screen.queryByRole("heading", { name: "Who fetched" })).toBeNull();
    expect(vi.mocked(skillUsage)).not.toHaveBeenCalled();
    cleanup();

    signIn("admin");
    render(
      <FetchesTab namespace="ns" name="deploy-notes" usage={usage} days={30} onDays={() => {}} onRetry={() => {}} />,
    );
    const who = await screen.findByRole("list", { name: "Who fetched" });
    const lines = within(who)
      .getAllByRole("listitem")
      .map((li) => li.textContent ?? "");
    expect(lines[0]).toMatch(/^sa:deploy-botfetched revision 2 between.+and.+, over MCP, as agent-host$/);
    expect(lines[1]).toMatch(
      /^alicefetched revision 2 between.+, over HTTP \(the command, an SDK or a job\), as loom-cli$/,
    );
    // One read, in the skill's namespace, that asks who fetched this skill.
    expect(vi.mocked(skillUsage)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(skillUsage).mock.calls[0][0]).toEqual({ org: "dev", namespace: "ns" });
    expect(vi.mocked(skillUsage).mock.calls[0][1]).toMatchObject({ name: "deploy-notes", bySubject: true });
  });

  // Fails if the tab reads the runs before the section is opened, reads them for another
  // skill, namespace or kind, or draws a column the read record does not fill for a skill.
  it("shows runs and grades under the fetch counts", async () => {
    signIn("viewer");
    const STATEMENT = "The record holds reads of 1 revision of this skill.";
    vi.mocked(getRevisionRuns).mockResolvedValue({
      found: true,
      kind: "skill",
      key: "deploy-notes",
      since: "2026-11-10T00:00:00Z",
      until: "2026-12-10T00:00:00Z",
      revisions: [
        {
          versions: ["2"],
          written_at: null,
          comparable: true,
          revision_recorded: true,
          first_served_at: "2026-12-04T09:00:00.000Z",
          last_served_at: "2026-12-05T10:00:00.000Z",
          receipts: 5,
          unlabelled_receipts: 0,
          runs: 3,
          runs_readable: 3,
          grades: { pass: 2, fail: 1, ungraded: 0 },
          runs_elsewhere: 0,
          runs_ambiguous: 0,
          flags: [],
          runs_listed: [],
          session_runs: 0,
          readers: 2,
          statement: "Revision 2. 3 runs read it.",
        },
      ],
      revisions_total: 1,
      truncated: false,
      statement: STATEMENT,
    });
    render(
      <FetchesTab namespace="ns" name="deploy-notes" usage={usage} days={30} onDays={() => {}} onRetry={() => {}} />,
    );
    const fold = await screen.findByRole("button", { name: "Served revisions" });
    // Under the counts: the fetch table stands before the section's heading.
    const fetches = screen.getByRole("table", { name: "Fetches of each revision" });
    expect(fetches.compareDocumentPosition(fold) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(vi.mocked(getRevisionRuns)).not.toHaveBeenCalled();
    fireEvent.click(fold);
    expect(await screen.findByText(STATEMENT)).toBeVisible();
    const rows = within(screen.getByRole("table", { name: "Served revisions" })).getAllByRole("row");
    expect(rows.map((row) => row.textContent)).toEqual([
      "VersionsRunsGrades",
      "23Pass 2Fail 1Ungraded 0",
      "Revision 2. 3 runs read it.",
    ]);
    expect(vi.mocked(getRevisionRuns)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getRevisionRuns).mock.calls[0][0]).toEqual({ org: "dev", namespace: "ns" });
    expect(vi.mocked(getRevisionRuns).mock.calls[0][1]).toMatchObject({ kind: "skill", key: "deploy-notes" });
  });

  // Fails if a server that does not serve the read draws an error with a Retry.
  it("says one line on a server without the read", async () => {
    signIn("admin");
    const absent = { answer: null, error: new ApiError({ status: 404, message: "no such op" }) };
    render(
      <FetchesTab namespace="ns" name="deploy-notes" usage={absent} days={30} onDays={() => {}} onRetry={() => {}} />,
    );
    expect(screen.getByText("Fetch counts are not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
    await waitFor(() => expect(vi.mocked(skillUsage)).not.toHaveBeenCalled());
  });

  const windowGroup = () => screen.getByRole("group", { name: "Time window" });
  const option = (label: string) => within(windowGroup()).getByRole("button", { name: label });
  const follows = (first: Element, second: Element) =>
    (first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;

  // Fails if the tab offers another window than the three, marks another option than the
  // window its counts cover, or hands the page anything but the days of the one pressed.
  it("offers 7, 30 and 90 days and hands the page the one pressed", async () => {
    signIn("viewer");
    const onDays = vi.fn();
    const { container } = render(
      <FetchesTab namespace="ns" name="deploy-notes" usage={usage} days={90} onDays={onDays} onRetry={() => {}} />,
    );
    expect(
      within(windowGroup())
        .getAllByRole("button")
        .map((b) => [b.textContent, b.getAttribute("aria-pressed")]),
    ).toEqual([
      ["7 days", "false"],
      ["30 days", "false"],
      ["90 days", "true"],
    ]);
    // First in the tab: above the counts it sets the window of.
    expect(follows(windowGroup(), screen.getByText(SKILL))).toBe(true);
    fireEvent.click(option("7 days"));
    expect(onDays).toHaveBeenCalledTimes(1);
    expect(onDays).toHaveBeenCalledWith(7);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the read of who fetched covers another window than the counts above it, or is
  // not made again when the window changes.
  it("asks who fetched over the window given, and again when it changes", async () => {
    signIn("admin");
    const tab = (days: number) => (
      <FetchesTab namespace="ns" name="deploy-notes" usage={usage} days={days} onDays={() => {}} onRetry={() => {}} />
    );
    const { rerender } = render(tab(90));
    await screen.findByRole("list", { name: "Who fetched" });
    expect(vi.mocked(skillUsage)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(skillUsage).mock.calls[0][1]).toMatchObject({ name: "deploy-notes", days: 90, bySubject: true });
    rerender(tab(7));
    await waitFor(() => expect(vi.mocked(skillUsage)).toHaveBeenCalledTimes(2));
    expect(vi.mocked(skillUsage).mock.calls[1][1]).toMatchObject({ name: "deploy-notes", days: 7, bySubject: true });
  });

  // Fails if the control leaves while the counts load or after a failed read (the option
  // pressed would lose the focus), if a failed read draws no error under it, or if a server
  // without the read is offered a window.
  it("keeps the window in view while the counts load and on a failed read, and draws none without the read", async () => {
    signIn("viewer");
    const tab = (read: Parameters<typeof FetchesTab>[0]["usage"], onRetry = () => {}) => (
      <FetchesTab namespace="ns" name="deploy-notes" usage={read} days={7} onDays={() => {}} onRetry={onRetry} />
    );
    const { rerender } = render(tab(usage));
    const pressed = option("7 days");
    pressed.focus();

    rerender(tab(null));
    expect(option("7 days")).toBe(pressed);
    expect(pressed).toHaveFocus();
    // The counts of the window before are not drawn under this one.
    expect(screen.queryByText(SKILL)).toBeNull();
    expect(screen.queryByText(REPORT)).toBeNull();
    expect(screen.queryByRole("table", { name: "Fetches of each revision" })).toBeNull();
    expect(follows(windowGroup(), await screen.findByText("Loading fetches"))).toBe(true);
    expect(pressed).toHaveFocus();

    const retry = vi.fn();
    rerender(tab({ answer: null, error: new ApiError({ status: 500, message: "boom" }) }, retry));
    expect(option("7 days")).toBe(pressed);
    expect(pressed).toHaveFocus();
    const again = screen.getByRole("button", { name: /retry/i });
    expect(follows(windowGroup(), again)).toBe(true);
    expect(screen.queryByText(SKILL)).toBeNull();
    fireEvent.click(again);
    expect(retry).toHaveBeenCalledTimes(1);

    rerender(tab({ answer: null, error: new ApiError({ status: 404, message: "no such op" }) }));
    expect(screen.getByText("Fetch counts are not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByRole("group", { name: "Time window" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Served revisions" })).toBeNull();
  });

  // Fails if a change of window unmounts the served revisions: its fold is remembered, so
  // a remount would read the runs again for a window the section does not read.
  it("keeps the served revisions open through a change of window", async () => {
    signIn("viewer");
    const STATEMENT = "The record holds reads of 1 revision of this skill.";
    vi.mocked(getRevisionRuns).mockResolvedValue({
      found: true,
      kind: "skill",
      key: "deploy-notes",
      since: "2026-11-10T00:00:00Z",
      until: "2026-12-10T00:00:00Z",
      revisions: [],
      revisions_total: 0,
      truncated: false,
      statement: STATEMENT,
    });
    const tab = (read: Parameters<typeof FetchesTab>[0]["usage"], days: number) => (
      <FetchesTab namespace="ns" name="deploy-notes" usage={read} days={days} onDays={() => {}} onRetry={() => {}} />
    );
    const { rerender } = render(tab(usage, 30));
    const fold = await screen.findByRole("button", { name: "Served revisions" });
    if (fold.getAttribute("aria-expanded") !== "true") fireEvent.click(fold);
    expect(await screen.findByText(STATEMENT)).toBeVisible();
    expect(vi.mocked(getRevisionRuns)).toHaveBeenCalledTimes(1);

    rerender(tab(null, 7));
    expect(screen.getByText(STATEMENT)).toBeVisible();
    const SEVEN = "Revision 2 was fetched by at least 1 session of at least 1 principal in the last 7 days.";
    rerender(tab({ answer: { ...ANSWER, skills: [{ ...ANSWER.skills[0], statement: SEVEN }] }, error: null }, 7));
    expect(screen.getByText(SEVEN)).toBeVisible();
    expect(screen.getByText(STATEMENT)).toBeVisible();
    expect(screen.getByRole("button", { name: "Served revisions" })).toBe(fold);
    expect(vi.mocked(getRevisionRuns)).toHaveBeenCalledTimes(1);
  });
});
