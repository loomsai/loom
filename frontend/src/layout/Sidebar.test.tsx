import { useState } from "react";
import { act, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";

/** The badge reads leave after paint + idle. This wait goes through the same `afterPaint`,
 *  behind them: it ends once every read scheduled before it has left and the answers that
 *  were ready are drawn, however late the runner is. */
async function painted(): Promise<void> {
  await act(async () => {
    await new Promise<void>((resolve) => {
      afterPaint(resolve);
    });
  });
}
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { afterPaint } from "../lib/afterPaint";
import { DOCS_URL } from "../lib/docsLinks";
import { readReviewCounts, reviewDecided, useStore, viewHref } from "../lib/state";
import { SourcesList } from "../views/SourcesList";
import { Sidebar } from "./Sidebar";
import { MobileNav } from "./MobileNav";
import { invalidateShared, resetReviewWork } from "../lib/sharedReads";

// The Admin drawer — and the cost.budget_status / agents.connected polls that badge it —
// exist only for an admin of the current namespace, so a viewer-only token sees no admin
// entry and draws no AUTH_INSUFFICIENT 403s. The Review queue is a rail entry for every
// role, with the count of the decisions a writer or an admin settles.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    // The membership read the rail falls back to when the store holds none: it fails.
    listMine: vi.fn(async () => Promise.reject(new Error("offline"))),
    getBudgetStatus: vi.fn(async () => ({ over_cap: false })),
    countNewAgents: vi.fn(async () => 0), // The badge asks for a number
  };
});
// The Review queue's count: nothing waits unless a test says so.
vi.mock("../api/reviewWork", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/reviewWork")>()),
  readReviewWork: vi.fn(async () => ({ counts: {}, hidden: [], unknown: [] })),
}));
// The Review queue's count of pending suggestions, which the page reads and the badge does
// not: some wait.
vi.mock("../api/suggestionCount", () => ({ countSuggestions: vi.fn(async () => 5) }));
// The probe of whether the namespace holds a watched edge: none.
vi.mock("../api/upstreamProbe", () => ({
  readUpstreamProbe: vi.fn(async () => ({ flagged: 0, lowerBound: false, edges: false })),
}));
// The Runs badge's read: no run needs the viewer unless a test says so.
vi.mock("../api/runsNeedYou", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/runsNeedYou")>()),
  runsNeedingYou: vi.fn(async () => 0),
}));
// The Library's Sources section beside the rail: one source, and no worker account.
const SOURCE = vi.hoisted(() => ({
  name: "design-docs",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "alice",
  created_at: "2026-01-01T00:00:00Z",
  sync: {
    requested_at: "",
    last_synced_at: "2026-01-01T00:10:00Z",
    status: "ok",
    documents_seen: 1,
    changed: 1,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(async () => ({ enabled: true, sources: [SOURCE] })),
  listWorkerAccounts: vi.fn(async () => ({ status: "unavailable" })),
}));
import { getBudgetStatus, countNewAgents, listMine } from "../api";
import { readReviewWork, type ReviewWork } from "../api/reviewWork";
import { runsNeedingYou } from "../api/runsNeedYou";
import { countSuggestions } from "../api/suggestionCount";
import { ApiError } from "../lib/errors";

/** A worklist answer: each kind's decisions and the role that settles them. */
const counted = (counts: Record<string, [number, string]>): ReviewWork => ({
  counts: Object.fromEntries(
    Object.entries(counts).map(([kind, [n, settleRole]]) => [kind, { n, capped: false, settleRole }]),
  ),
  hidden: [],
  unknown: [],
});
const team = { org: "dev", namespace: "team-a" };

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

function seed(whoami: WhoAmI, mine: MyNamespaceEntry[] | null) {
  useStore.setState({
    authed: true,
    whoami,
    myNamespaces: mine,
    identity: { org: "dev", namespace: "team-a", agent: "loom-ui" },
    view: "memories",
    sidebarCollapsed: false,
  });
}

const viewer: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["team-a"],
};

describe("Sidebar admin drawer", () => {
  beforeEach(() => {
    useStore.setState({ reviewWork: {} });
    resetReviewWork();
    invalidateShared(); // the budget read is shared with the Usage page
    // The store's sidebar state reads localStorage at module load; the
    // matchMedia-free jsdom renders the desktop rail (`hidden md:flex` is a
    // class, not a media query in jsdom).
    vi.clearAllMocks();
  });
  afterEach(() => {
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  // Fails if a viewer gets the drawer, or makes a read that badges only the drawer's
  // entries or counts decisions it cannot make.
  it("is hidden for a viewer, and nothing is counted", async () => {
    seed(viewer, [row("team-a", "viewer")]);
    render(<Sidebar />);
    expect(screen.getByText("Memories")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Admin/ })).not.toBeInTheDocument();
    // Let any effect that would have polled run.
    await painted();
    expect(readReviewWork).not.toHaveBeenCalled();
    expect(getBudgetStatus).not.toHaveBeenCalled();
    expect(countNewAgents).not.toHaveBeenCalled();
  });

  // Fails if a viewer has no rail entry, if it carries a count of decisions a viewer cannot
  // make, or if the entry opens a tab instead of the page.
  it("a viewer's entry shows no count", async () => {
    sessionStorage.clear();
    seed(viewer, [row("team-a", "viewer")]);
    render(<Sidebar />);
    await painted();
    const entry = screen.getByRole("link", { name: "Review queue" });
    expect(entry).not.toHaveTextContent(/\d/);
    expect(entry).toHaveAttribute("href", viewHref("admin:review_queue"));
    // A new tab loads Documents as /library, which every build serves.
    expect(screen.getByRole("link", { name: /^Documents/ })).toHaveAttribute("href", "/library");
    expect(entry).toHaveAccessibleDescription(/picked above/);
    await userEvent.setup().click(entry);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(entry).toHaveAttribute("aria-current", "page");
    // Opening the page opens no drawer: a viewer has none.
    expect(screen.queryByRole("button", { name: /Admin/ })).not.toBeInTheDocument();
  });

  // Fails if a writer keeps a second entry, if the one entry sits outside Context, or if its
  // count holds decisions only an admin makes.
  it("a writer has one entry, in Context, counting what a writer decides", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(
      counted({
        conflict: [2, "admin"],
        proposal: [1, "admin"],
        document_draft: [3, "writer"],
        question: [1, "writer"],
      }),
    );
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "writer")]);
    render(<Sidebar />);
    await painted();
    expect(readReviewWork).toHaveBeenCalledWith(team, { fresh: false });
    const entries = screen.getAllByRole("link", { name: /Review queue/ });
    expect(entries).toHaveLength(1);
    expect(entries[0]).toHaveTextContent("4");
    // The entry follows Memories in the rail's first group.
    const links = within(screen.getByRole("navigation", { name: "Sections" })).getAllByRole("link");
    expect(links.slice(0, 2).map((a) => a.getAttribute("href"))).toEqual([
      viewHref("memories"),
      viewHref("admin:review_queue"),
    ]);
    expect(screen.queryByText("Review")).not.toBeInTheDocument();
    expect(getBudgetStatus).not.toHaveBeenCalled();
  });

  // Fails if an admin's count leaves a kind out, or counts conflicted rows where the server
  // counts the conflicts.
  it("an admin's entry counts every decision", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(
      counted({ conflict: [3, "admin"], definition_dispute: [1, "writer"], skill_draft: [4, "admin"] }),
    );
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("8");
    expect(useStore.getState().adminBadges).toMatchObject({ review: 8, conflicts: true });
  });

  // Fails if a role that could not be read loses the way to the page, or if the rail reads
  // a count for it: a token-only principal would draw a 403 every minute.
  it.each([
    ["a failed membership read", null],
    ["no grant on the namespace", []],
  ] as const)("a role that could not be read shows the entry, no badge, and polls no count: %s", async (_why, mine) => {
    sessionStorage.setItem(
      "loom_badge_v1:admin-badges:dev/team-a",
      JSON.stringify({ at: Date.now(), v: { review: 3, overCap: false, newAgents: 0 } }),
    );
    seed(viewer, mine === null ? null : [...mine]);
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: "Review queue" })).not.toHaveTextContent(/\d/);
    expect(readReviewWork).not.toHaveBeenCalled();
    expect(getBudgetStatus).not.toHaveBeenCalled();
  });

  // Fails if the rail draws the entry before the role is read: on a code namespace it
  // would then take the entry away.
  it("a role still loading shows no entry", async () => {
    let answer: (rows: MyNamespaceEntry[]) => void = () => {};
    vi.mocked(listMine).mockReturnValueOnce(new Promise<MyNamespaceEntry[]>((r) => (answer = r)));
    seed(viewer, null);
    render(<Sidebar />);
    await painted();
    expect(screen.queryByRole("link", { name: /Review queue/ })).not.toBeInTheDocument();
    expect(readReviewWork).not.toHaveBeenCalled();
    await act(async () => answer([{ ...row("team-a", "viewer"), kind: "code" }]));
    await painted();
    expect(screen.queryByRole("link", { name: /Review queue/ })).not.toBeInTheDocument();
    expect(readReviewWork).not.toHaveBeenCalled();
  });

  // Fails if a count that could not be read hides the entry or draws a number.
  it("a failed count shows no badge and keeps the entry", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockRejectedValueOnce(new Error("offline"));
    seed(viewer, [row("team-a", "writer")]);
    render(<Sidebar />);
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("link", { name: "Review queue" })).not.toHaveTextContent(/\d/);
  });

  // The collapsed rail shows icons only: the count is part of the link's name.
  it("names the count in the collapsed rail's entry", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ document_draft: [3, "writer"] }));
    seed(viewer, [row("team-a", "writer")]);
    useStore.setState({ sidebarCollapsed: true });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: "Review queue, 3 items you can decide" })).toBeInTheDocument();
  });

  // The badge counts the kinds the caller's role settles, where the page's tabs count every
  // kind: fails when the badge is a bare number, or when only a screen reader is told what
  // it counts.
  it("says the badge counts what the caller can decide, in its name and in a tooltip", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ proposal: [1, "writer"], document_draft: [1, "admin"] }));
    seed(viewer, [row("team-a", "writer")]);
    render(<Sidebar />);
    await painted();
    const entry = screen.getByRole("link", { name: /^Review queue/ });
    expect(within(entry).getByRole("img", { name: "1 item you can decide" })).toHaveTextContent("1");
    act(() => entry.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent("1 item you can decide");
  });

  // Fails if the badge counts the pending suggestions: its worklist read leaves them out,
  // and reading them on every page would be one more request for every page load.
  it("leaves the pending suggestions out of the badge", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ proposal: [2, "writer"] }));
    seed(viewer, [row("team-a", "writer")]);
    render(<Sidebar />);
    await painted();
    const entry = screen.getByRole("link", { name: /^Review queue/ });
    expect(within(entry).getByRole("img", { name: "2 items you can decide" })).toHaveTextContent("2");
    expect(countSuggestions).not.toHaveBeenCalled();
  });

  it("is shown for an admin grant on the current namespace, and the polls run", async () => {
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    render(<Sidebar />);
    expect(screen.getByRole("button", { name: /Admin/ })).toBeInTheDocument();
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(1);
    expect(getBudgetStatus).toHaveBeenCalledTimes(1);
  });

  it("is hidden when the admin grant is on a different namespace", () => {
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-b", "admin"), row("team-a", "writer")]);
    render(<Sidebar />);
    expect(screen.queryByRole("button", { name: /Admin/ })).not.toBeInTheDocument();
  });

  // A token-only principal (jwt-only namespace access, no user row) has an empty or
  // failed list_mine. The drawer gate is fail-open on "unknown", so the polls need their
  // own positive admin signal or that principal fires conflicts.list + cost.budget_status
  // every 30 s and draws AUTH_INSUFFICIENT each time.
  it("a viewer whose list_mine is empty polls nothing", async () => {
    seed(viewer, []);
    render(<Sidebar />);
    await painted();
    expect(readReviewWork).not.toHaveBeenCalled();
    expect(getBudgetStatus).not.toHaveBeenCalled();
    expect(countNewAgents).not.toHaveBeenCalled();
  });

  it("a viewer whose list_mine failed (unknown role) polls nothing", async () => {
    seed(viewer, null);
    render(<Sidebar />);
    await painted();
    expect(readReviewWork).not.toHaveBeenCalled();
    expect(getBudgetStatus).not.toHaveBeenCalled();
    expect(countNewAgents).not.toHaveBeenCalled();
  });

  // Fails if the poll stops reading the deployment's policy mode: Policies would keep the
  // listing the sign-in read gave it after an operator turns policies on or off.
  it("lists Policies by the policy mode each poll reads, and keeps it when no answer comes", async () => {
    let mode = "shadow";
    let up = true;
    let reads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (!String(url).endsWith("/v1/health")) return new Response("{}", { status: 500 });
        reads += 1;
        return up
          ? new Response(JSON.stringify({ policy_mode: mode }), { status: 200 })
          : new Response("{}", { status: 500 });
      }),
    );
    try {
      seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
      useStore.setState({ view: "admin:health", policiesOn: false });
      render(<Sidebar />);
      await painted();
      await waitFor(() => expect(screen.getByRole("link", { name: "Policies" })).toBeInTheDocument());
      // The next poll after the shared minute reads the mode again.
      mode = "off";
      invalidateShared("health");
      act(() => useStore.setState({ whoami: { ...viewer, roles: ["WRITER"] } }));
      await painted();
      await waitFor(() => expect(screen.queryByRole("link", { name: "Policies" })).toBeNull());
      // A failed read keeps the mode as it was.
      up = false;
      mode = "enforce";
      useStore.setState({ policiesOn: true });
      invalidateShared("health");
      act(() => useStore.setState({ whoami: { ...viewer, roles: ["WRITER"] } }));
      await painted();
      await waitFor(() => expect(reads).toBe(3));
      await act(async () => {});
      expect(useStore.getState().policiesOn).toBe(true);
    } finally {
      vi.unstubAllGlobals();
      useStore.setState({ policiesOn: false });
    }
  });

  // Fails when the badges wait on the health read, which feeds none of them.
  it("draws the badges while the health read has not answered", async () => {
    sessionStorage.clear();
    invalidateShared("health");
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ conflict: [1, "admin"] }));
    try {
      seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
      useStore.setState({ view: "admin:health" });
      render(<Sidebar />);
      await painted();
      await waitFor(() => expect(useStore.getState().adminBadges).toMatchObject({ review: 1, conflicts: true }));
    } finally {
      vi.unstubAllGlobals();
      invalidateShared("health");
    }
  });

  it("an admin claim polls even when list_mine failed", async () => {
    seed({ ...viewer, roles: ["ADMIN"] }, null);
    render(<Sidebar />);
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(1);
    expect(getBudgetStatus).toHaveBeenCalledTimes(1);
    expect(countNewAgents).toHaveBeenCalledTimes(1);
  });

  // A badge belongs to the namespace it was read for: a switch must not carry the previous
  // namespace's numbers onto the new one's entries, nor into its session cache.
  it("a namespace switch reads the new namespace's new-clients count on its first read", async () => {
    sessionStorage.clear();
    vi.mocked(countNewAgents).mockResolvedValueOnce(3).mockResolvedValueOnce(1);
    const admin: WhoAmI = { ...viewer, roles: ["WRITER"] };
    seed(admin, [row("team-a", "admin"), row("team-b", "admin")]);
    useStore.setState({ view: "admin:usage" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Usage/ })).toHaveTextContent("3");
    // Two more reads in team-a; the new-clients count is asked only every fifth one.
    for (let i = 0; i < 2; i++) {
      act(() => useStore.setState({ whoami: { ...admin } }));
      await painted();
    }
    expect(countNewAgents).toHaveBeenCalledTimes(1);
    act(() => useStore.setState({ identity: { org: "dev", namespace: "team-b", agent: "loom-ui" } }));
    await painted();
    expect(countNewAgents).toHaveBeenCalledTimes(2);
    expect(countNewAgents).toHaveBeenLastCalledWith(expect.objectContaining({ namespace: "team-b" }));
    expect(screen.getByRole("link", { name: /Usage/ })).toHaveTextContent("1");
    const cached: unknown = JSON.parse(sessionStorage.getItem("loom_badge_v1:admin-badges:dev/team-b") ?? "null");
    expect(cached).toMatchObject({ v: { newAgents: 1 } });
  });

  it("a switch to a namespace that is not polled clears the previous namespace's badges", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ conflict: [4, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("4");
    // team-b's role is unknown (list_mine failed): the drawer stays (fail-open) but nothing
    // is polled, so nothing from team-a may stay on it.
    act(() =>
      useStore.setState({ identity: { org: "dev", namespace: "team-b", agent: "loom-ui" }, myNamespaces: null }),
    );
    await painted();
    expect(screen.getByRole("button", { name: /Admin/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Review queue/ })).not.toHaveTextContent(/\d/);
    expect(readReviewWork).toHaveBeenCalledTimes(1);
  });

  // An empty queue stays reachable: the entry is listed with no number.
  it("lists the Review queue with nothing pending, with no count", async () => {
    sessionStorage.clear();
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: "Review queue" })).not.toHaveTextContent(/\d/);
  });

  // A decision on a skill's page changes how many drafts wait. Fails if the badge keeps the
  // number it held: the read after a decision goes past the answer the sidebar and the
  // Review queue page share.
  it("reads the count again after a decision", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork)
      .mockResolvedValueOnce(counted({ skill_draft: [2, "admin"] }))
      .mockResolvedValueOnce(counted({ skill_draft: [1, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("2");
    act(() => reviewDecided());
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("1");
  });

  // An answer read before a decision is dropped, even when it lands after the new one.
  it("drops an answer read before a decision", async () => {
    sessionStorage.clear();
    let before: (r: ReviewWork) => void = () => {};
    vi.mocked(readReviewWork)
      .mockReturnValueOnce(new Promise<ReviewWork>((r) => (before = r)))
      .mockResolvedValueOnce(counted({ proposal: [1, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    act(() => reviewDecided());
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("1");
    await act(async () => before(counted({ proposal: [2, "admin"] })));
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("1");
  });

  // A decision made in team-a that lands after a switch to team-b reads team-b's count
  // again and shows it as read.
  it("reads the namespace shown again after a decision made in another one", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork)
      .mockResolvedValueOnce(counted({ proposal: [3, "admin"] }))
      .mockResolvedValueOnce(counted({ proposal: [2, "admin"] }))
      .mockResolvedValueOnce(counted({ proposal: [2, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin"), row("team-b", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    act(() => useStore.setState({ identity: { org: "dev", namespace: "team-b", agent: "loom-ui" } }));
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("2");
    act(() => reviewDecided());
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(3);
    expect(readReviewWork).toHaveBeenLastCalledWith({ org: "dev", namespace: "team-b" }, { fresh: true });
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("2");
  });

  // The count reads a kind each: it is asked on load, at once after a decision, and on every
  // fifth minute tick, where the other ticks keep the count held.
  it("counts on load, after a decision, and every fifth minute", async () => {
    const intervals = vi.spyOn(globalThis, "setInterval");
    try {
      sessionStorage.clear();
      vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: [1, "admin"] }));
      seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
      useStore.setState({ view: "admin:health" });
      render(<Sidebar />);
      await painted();
      act(() => reviewDecided());
      await painted();
      expect(readReviewWork).toHaveBeenCalledTimes(2);
      const [minute] = intervals.mock.calls.filter(([, ms]) => ms === 60_000).pop() ?? [];
      // Minutes later: the count the decision's read shared has expired.
      const now = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 300_000);
      for (let tick = 0; tick < 3; tick++) {
        act(() => (minute as () => void)());
        await painted();
      }
      expect(readReviewWork).toHaveBeenCalledTimes(2);
      expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("1");
      act(() => (minute as () => void)());
      await painted();
      now.mockRestore();
      expect(readReviewWork).toHaveBeenCalledTimes(3);
    } finally {
      intervals.mockRestore();
      vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    }
  });

  // A re-run while the read after a decision is out joins that read and shows its answer.
  it("joins the read after a decision that a re-run cut off", async () => {
    sessionStorage.clear();
    let cutOff: (r: ReviewWork) => void = () => {};
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    vi.mocked(readReviewWork).mockReturnValueOnce(new Promise<ReviewWork>((r) => (cutOff = r)));
    act(() => reviewDecided());
    await painted();
    act(() => useStore.setState((s) => ({ whoami: { ...(s.whoami as WhoAmI) } })));
    await painted();
    await act(async () => cutOff(counted({ report: [2, "admin"] })));
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("2");
  });

  // A refused read after a decision shows no count, so the next draw reads again.
  it("reads again after a refused read until a count is shown", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ proposal: [1, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("1");
    vi.mocked(readReviewWork).mockRejectedValueOnce(new Error("refused"));
    act(() => reviewDecided());
    await painted();
    expect(screen.getByRole("link", { name: "Review queue" })).not.toHaveTextContent(/\d/);
    act(() => useStore.setState((s) => ({ whoami: { ...(s.whoami as WhoAmI) } })));
    await painted();
    // Counted: the draw after it keeps the count held.
    act(() => useStore.setState((s) => ({ whoami: { ...(s.whoami as WhoAmI) } })));
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(3);
  });

  // The count is on the rail's entry. Fails if the Admin button repeats it, in its name or
  // as a badge, or if opening the page opens the drawer.
  it("the Admin button shows no count while its drawer is closed", async () => {
    sessionStorage.clear();
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ proposal: [2, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    render(<Sidebar />);
    await painted();
    const button = screen.getByRole("button", { name: "Admin" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(button).not.toHaveTextContent(/\d/);
    const entry = screen.getByRole("link", { name: /Review queue/ });
    expect(entry).toHaveTextContent("2");
    await userEvent.setup().click(entry);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("is shown for a platform admin regardless of grants, with the Users entry", async () => {
    seed({ ...viewer, roles: ["PLATFORM_ADMIN"] }, []);
    render(<Sidebar />);
    expect(screen.getByRole("button", { name: /Admin/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Admin/ })).toHaveAttribute("aria-expanded", "false");
  });
});

describe("the admin list on every width", () => {
  beforeEach(() => {
    useStore.setState({ reviewWork: {} });
    resetReviewWork();
    sessionStorage.clear();
    invalidateShared();
    vi.clearAllMocks();
  });
  afterEach(() => {
    vi.restoreAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, adminBadges: null });
  });

  it("names the audit feed Audit log, apart from the rail's Activity group", () => {
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    expect(screen.getByRole("link", { name: "Audit log" })).toHaveAttribute("href", viewHref("admin:activity"));
    expect(screen.queryByRole("link", { name: "Activity" })).toBeNull();
  });

  it("is the same on the phone's More sheet: the drawer's entries in its order, and the rail's Review queue with its count", async () => {
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ conflict: [3, "admin"] }));
    seed({ ...viewer, roles: ["PLATFORM_ADMIN"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    const drawer = screen.getByRole("button", { name: /Admin/ }).parentElement as HTMLElement;
    const hrefs = (el: HTMLElement) =>
      within(el)
        .getAllByRole("link")
        .map((a) => a.getAttribute("href"));
    const sidebar = hrefs(drawer);
    expect(sidebar[0]).toBe(viewHref("admin:guardrails"));
    expect(sidebar).not.toContain(viewHref("admin:review_queue"));
    expect(sidebar).toContain(viewHref("admin:settings"));
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    render(<MobileNav />);
    await userEvent.setup().click(screen.getByRole("button", { name: "More" }));
    const sheet = await screen.findByRole("dialog", { name: "More" });
    const admin = within(sheet).getAllByRole("navigation", { name: /^(Rules|Observe|Access|Deployment)$/ });
    expect(admin.flatMap(hrefs)).toEqual(sidebar);
    const context = within(sheet).getByRole("navigation", { name: "Context" });
    expect(within(context).getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    // A draw of the sidebar and of the phone's More sheet, and the links of both read by role.
  }, 15_000);

  it("keeps the sheet's Review queue past the badge cache's minute: the sheet reads the store", async () => {
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ conflict: [3, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    render(<Sidebar />);
    await painted();
    const later = Date.now() + 61_000;
    vi.spyOn(Date, "now").mockReturnValue(later);
    render(<MobileNav />);
    await userEvent.setup().click(screen.getByRole("button", { name: "More" }));
    const sheet = await screen.findByRole("dialog", { name: "More" });
    const context = within(sheet).getByRole("navigation", { name: "Context" });
    expect(within(context).getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
  });

  it("redraws the open sheet when a new badge answer lands", async () => {
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ adminBadges: { review: 3, overCap: false, newAgents: 0 } });
    render(<MobileNav />);
    await userEvent.setup().click(screen.getByRole("button", { name: "More" }));
    const sheet = await screen.findByRole("dialog", { name: "More" });
    const review = () => within(sheet).getByRole("link", { name: /Review queue/ });
    expect(review()).toHaveTextContent("3");
    act(() => useStore.setState({ adminBadges: { review: 5, overCap: false, newAgents: 0 } }));
    expect(review()).toHaveTextContent("5");
  });

  it("drops the previous namespace's Review queue from the open sheet on a namespace switch", async () => {
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ conflict: [3, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin"), row("team-b", "admin")]);
    render(<Sidebar />);
    await painted();
    render(<MobileNav />);
    await userEvent.setup().click(screen.getByRole("button", { name: "More" }));
    const sheet = await screen.findByRole("dialog", { name: "More" });
    const context = () => within(sheet).getByRole("navigation", { name: "Context" });
    expect(within(context()).getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    act(() => useStore.setState({ identity: { org: "dev", namespace: "team-b", agent: "loom-ui" } }));
    expect(within(context()).getByRole("link", { name: /Review queue/ })).not.toHaveTextContent("3");
    await painted();
    expect(within(context()).getByRole("link", { name: /Review queue/ })).not.toHaveTextContent("3");
  });

  it("shows no badge from the other org after an org switch", async () => {
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ conflict: [3, "admin"] }));
    seed({ ...viewer, roles: ["PLATFORM_ADMIN"] }, null);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    act(() => useStore.setState({ identity: { org: "other", namespace: "team-a", agent: "loom-ui" } }));
    expect(screen.getByRole("link", { name: /Review queue/ })).not.toHaveTextContent("3");
    await painted();
    expect(readReviewWork).toHaveBeenLastCalledWith({ org: "other", namespace: "team-a" }, { fresh: false });
    expect(screen.getByRole("link", { name: /Review queue/ })).not.toHaveTextContent("3");
  });

  // Over the cap, Usage draws the warning dot; under it, the count of the clients new in the
  // last 24 hours, with the count's name.
  it("draws Usage's warning dot or its new-clients count on the More sheet", async () => {
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ adminBadges: { overCap: true, newAgents: 2 } });
    const { unmount } = render(<MobileNav />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "More" }));
    const observe = async () =>
      within(await screen.findByRole("dialog", { name: "More" })).getByRole("navigation", { name: "Observe" });
    const usage = within(await observe()).getByRole("link", { name: /Usage/ });
    expect(within(usage).getByRole("img", { name: "Attention required" })).toBeInTheDocument();
    unmount();
    useStore.setState({ adminBadges: { overCap: false, newAgents: 2 } });
    render(<MobileNav />);
    await user.click(screen.getByRole("button", { name: "More" }));
    expect(within(await observe()).getByRole("link", { name: /Usage/ })).toHaveTextContent("2");
    expect(screen.getByRole("img", { name: "2 clients new in the last 24 hours" })).toBeInTheDocument();
  });

  it("writes nothing once unmounted while a read is out", async () => {
    let settle: (r: ReviewWork) => void = () => {};
    vi.mocked(readReviewWork).mockReturnValueOnce(new Promise<ReviewWork>((r) => (settle = r)));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    const { unmount } = render(<Sidebar />);
    await painted();
    expect(readReviewWork).toHaveBeenCalledTimes(1);
    unmount();
    await act(async () => settle(counted({ conflict: [3, "admin"] })));
    expect(useStore.getState().adminBadges).toBeNull();
    expect(sessionStorage.getItem("loom_badge_v1:admin-badges:dev/team-a")).toBeNull();
  });

  it("hides a badge whose read fails, though the session remembered one", async () => {
    sessionStorage.setItem(
      "loom_badge_v1:admin-badges:dev/team-a",
      JSON.stringify({ at: Date.now(), v: { review: 3, overCap: false, newAgents: 0 } }),
    );
    vi.mocked(readReviewWork).mockRejectedValueOnce(new Error("offline"));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    await painted();
    expect(screen.getByRole("link", { name: "Review queue" })).not.toHaveTextContent(/\d/);
  });

  // Fails if the Review queue's count waits for the drawer's slower reads, or a later
  // answer of those drops it.
  it("shows the Review queue's count when it is read, and the drawer's once theirs settle", async () => {
    let settle: (n: number) => void = () => {};
    vi.mocked(countNewAgents).mockReturnValueOnce(new Promise<number>((r) => (settle = r)));
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ conflict: [3, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    expect(screen.getByRole("link", { name: /Usage/ })).not.toHaveTextContent("2");
    await act(async () => settle(2));
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    expect(screen.getByRole("link", { name: /Usage/ })).toHaveTextContent("2");
  });

  // Fails if the badge keeps its own answer while the Review queue page reads a newer one:
  // the two draw the same count.
  it("draws the count the Review queue page read last", async () => {
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ proposal: [3, "admin"] }));
    seed({ ...viewer, roles: ["WRITER"] }, [row("team-a", "admin")]);
    useStore.setState({ view: "admin:health" });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("3");
    invalidateShared();
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ proposal: [5, "admin"] }));
    await act(async () => {
      await readReviewCounts({ org: "dev", namespace: "team-a" });
    });
    expect(screen.getByRole("link", { name: /Review queue/ })).toHaveTextContent("5");
  });
});

describe("Sidebar collapsed rail", () => {
  afterEach(() => {
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, sidebarCollapsed: false });
  });

  // Fails when the page that says no page is at the address leaves the landing view's entry
  // marked as the current page.
  it("marks no entry current on a missing page", () => {
    seed(viewer, [row("team-a", "viewer")]);
    useStore.setState({ view: "memories", pageMissing: true });
    render(<Sidebar />);
    expect(document.querySelector('[aria-current="page"]')).toBeNull();
    useStore.setState({ pageMissing: false });
  });

  // Fails if a route of the Memories section leaves the rail with no current entry.
  it.each(["recall", "copy-rules"] as const)("keeps Memories current on its %s tab", (view) => {
    seed(viewer, [row("team-a", "viewer")]);
    useStore.setState({ view });
    render(<Sidebar />);
    expect(screen.getByRole("link", { name: "Memories" })).toHaveAttribute("aria-current", "page");
  });

  // The rail shows icons only, so each entry names itself in the shared tooltip, reachable
  // from the keyboard as well as on hover.
  it("names a rail entry in a tooltip on keyboard focus", async () => {
    seed(viewer, [row("team-a", "viewer")]);
    useStore.setState({ sidebarCollapsed: true });
    render(<Sidebar />);
    const link = screen.getByRole("link", { name: "Memories" });
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    act(() => link.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Memories");
  });

  it("draws no tooltip on the expanded sidebar, where the label is visible", async () => {
    const user = userEvent.setup();
    seed(viewer, [row("team-a", "viewer")]);
    render(<Sidebar />);
    await user.hover(screen.getByRole("link", { name: "Memories" }));
    // Past the tooltip's open delay.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 400));
    });
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    // The scope hint is the link's description instead.
    expect(screen.getByRole("link", { name: "Memories" })).toHaveAccessibleDescription(/picked above/);
  });

  // Click UI's slide-out is |← (toward the rail's edge) and slide-in is →|.
  it("points the toggle the way it moves the rail", () => {
    seed(viewer, [row("team-a", "viewer")]);
    const { unmount } = render(<Sidebar />);
    const glyph = (name: string) =>
      screen.getByRole("button", { name }).querySelector("svg")?.getAttribute("aria-label");
    expect(glyph("Collapse sidebar")).toBe("slide-out");
    unmount();
    useStore.setState({ sidebarCollapsed: true });
    render(<Sidebar />);
    expect(glyph("Expand sidebar")).toBe("slide-in");
  });

  it.each([false, true])("links Documentation to the docs site in a new tab (collapsed: %s)", (collapsed) => {
    seed(viewer, [row("team-a", "viewer")]);
    useStore.setState({ sidebarCollapsed: collapsed });
    render(<Sidebar />);
    const docs = screen.getByRole("link", { name: "Documentation (opens in a new tab)" });
    expect(docs).toHaveAttribute("href", DOCS_URL);
    expect(docs).toHaveAttribute("target", "_blank");
    expect(docs).toHaveAttribute("rel", "noreferrer");
  });
});

describe("the Runs rail badge", () => {
  beforeEach(() => {
    useStore.setState({ reviewWork: {} });
    resetReviewWork();
    vi.clearAllMocks();
    sessionStorage.clear();
  });
  afterEach(() => {
    useStore.setState({
      whoami: null,
      myNamespaces: null,
      identity: null,
      runsNeedYou: null,
      membershipSettled: false,
    });
  });

  // Fails when the badge counts one namespace, or draws a bare number with no name.
  it("counts the viewer's runs that need them in every namespace they read", async () => {
    vi.mocked(runsNeedingYou).mockResolvedValueOnce(2);
    seed(viewer, [row("team-a", "viewer"), row("ops", "writer")]);
    render(<Sidebar />);
    await painted();
    expect(runsNeedingYou).toHaveBeenCalledWith("dev", ["ops", "team-a"]);
    const entry = screen.getByRole("link", { name: /^Runs/ });
    expect(within(entry).getByRole("img", { name: "2 runs need you" })).toHaveTextContent("2");
    expect(entry).toHaveAccessibleDescription(/History lists the namespace picked above/);
  });

  // Fails when a namespace switch that keeps the set of namespaces drops the badge until a
  // read answers, or reads it again.
  it("keeps the count, and reads nothing, when the selected namespace changes", async () => {
    vi.mocked(runsNeedingYou).mockResolvedValueOnce(2);
    seed(viewer, [row("team-a", "viewer"), row("ops", "writer")]);
    render(<Sidebar />);
    await painted();
    act(() => useStore.setState({ identity: { org: "dev", namespace: "ops", agent: "loom-ui" } }));
    await painted();
    expect(runsNeedingYou).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("img", { name: "2 runs need you" })).toBeInTheDocument();
  });

  it("names the count in the collapsed rail's entry", async () => {
    vi.mocked(runsNeedingYou).mockResolvedValueOnce(1);
    seed(viewer, [row("team-a", "viewer")]);
    useStore.setState({ sidebarCollapsed: true });
    render(<Sidebar />);
    await painted();
    expect(screen.getByRole("link", { name: "Runs, 1 run needs you" })).toBeInTheDocument();
  });

  // Fails when a count of none, or a server without the op, draws a badge.
  it.each([
    ["no run needs the viewer", async () => 0],
    ["the server does not filter by person", async () => null],
    ["the server has no run.active", async () => Promise.reject(new ApiError({ status: 404, code: "", message: "" }))],
  ])("draws no badge when %s", async (_case, answer) => {
    vi.mocked(runsNeedingYou).mockImplementationOnce(answer as () => Promise<number | null>);
    seed(viewer, [row("team-a", "viewer")]);
    render(<Sidebar />);
    await painted();
    expect(runsNeedingYou).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("link", { name: "Runs" })).not.toHaveTextContent(/\d/);
  });

  // Fails when the badge reads before the membership read settles, or for a role-less user.
  it("reads nothing before the membership list is known, or when it holds no namespace", async () => {
    seed(viewer, null);
    const { unmount } = render(<Sidebar />);
    await painted();
    expect(runsNeedingYou).not.toHaveBeenCalled();
    unmount();
    seed(viewer, []);
    useStore.setState({ membershipSettled: true });
    render(<Sidebar />);
    await painted();
    expect(runsNeedingYou).not.toHaveBeenCalled();
  });
});

// Fails when Document sources opens anything but the Library with its Sources panel, when
// both of the Library's entries read as current, or when Documents opened from the panel
// leaves it open.
describe("Document sources in the rail", () => {
  beforeEach(() => {
    seed(viewer, [row("team-a", "viewer")]);
    history.replaceState(null, "", "/memories?namespace=team-a");
  });
  afterEach(() => {
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
    history.replaceState(null, "", "/");
  });
  /** The Library's entries that read as the current page. */
  const current = () =>
    ["Documents", "Document sources"].filter(
      (name) => screen.getByRole("link", { name }).getAttribute("aria-current") === "page",
    );

  it("links to the Library with its Sources panel open, for the namespace picked", () => {
    render(<Sidebar />);
    const link = screen.getByRole("link", { name: "Document sources" });
    expect(link).toHaveAttribute("href", "/library?namespace=team-a&sources=open");
    expect(link).toHaveAccessibleDescription(/picked above/);
    expect(screen.getByRole("link", { name: "Documents" })).toHaveAttribute("href", "/library");
  });

  it("opens the panel and becomes the one current entry, and Documents closes it", async () => {
    const user = userEvent.setup();
    render(<Sidebar />);
    await user.click(screen.getByRole("link", { name: "Document sources" }));
    expect(useStore.getState().view).toBe("knowledge");
    expect(new URLSearchParams(window.location.search).get("sources")).toBe("open");
    expect(current()).toEqual(["Document sources"]);
    // Documents closes the panel and its tab, and keeps the place and the document in view.
    history.replaceState(null, "", "/library?namespace=team-a&collection=c1&doc=d1&sources=open&sources_tab=live");
    await user.click(screen.getByRole("link", { name: "Documents" }));
    expect(Object.fromEntries(new URLSearchParams(window.location.search))).toEqual({
      namespace: "team-a",
      collection: "c1",
      doc: "d1",
    });
    expect(useStore.getState().pendingDocSourceUri).toBeNull();
    expect(current()).toEqual(["Documents"]);
    // Documents again keeps the Library's address, as before.
    history.replaceState(null, "", "/documents?namespace=team-a&collection=c1");
    await user.click(screen.getByRole("link", { name: "Documents" }));
    expect(new URLSearchParams(window.location.search).get("collection")).toBe("c1");
  });

  // Fails when the panel's toggle patches the address without a navigation, so the rail's
  // current entry goes stale, or when a press moves the focus off the toggle.
  it("moves the current entry with the panel's toggle, and the focus stays on it", async () => {
    useStore.setState({ view: "knowledge" });
    history.replaceState(null, "", "/library?namespace=team-a");
    const user = userEvent.setup();
    function Library() {
      const [panel, setPanel] = useState<HTMLDivElement | null>(null);
      return (
        <>
          <Sidebar />
          <SourcesList
            org="dev"
            namespace="team-a"
            place={{ label: "dev/team-a", noun: "namespace" }}
            manageable={false}
            section="Sources"
            panel={panel}
          />
          <div ref={setPanel} />
        </>
      );
    }
    render(<Library />);
    const toggle = await screen.findByRole("button", { name: "Sources (1)" });
    expect(current()).toEqual(["Documents"]);
    await user.click(toggle);
    expect(current()).toEqual(["Document sources"]);
    expect(toggle).toHaveFocus();
    await user.click(toggle);
    expect(current()).toEqual(["Documents"]);
    expect(toggle).toHaveFocus();
  });

  it("follows the panel when it is opened or closed on the page", () => {
    useStore.setState({ view: "knowledge" });
    history.replaceState(null, "", "/library?namespace=team-a");
    render(<Sidebar />);
    expect(current()).toEqual(["Documents"]);
    act(() => useStore.getState().navigate("knowledge", { changes: { sources: "open" } }));
    expect(current()).toEqual(["Document sources"]);
    act(() => useStore.getState().navigate("knowledge", { changes: { sources: null } }));
    expect(current()).toEqual(["Documents"]);
  });
});
