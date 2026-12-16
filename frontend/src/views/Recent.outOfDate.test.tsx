import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MyNamespaceEntry, WhoAmI } from "../api";
import type { EventCoverage, EventStaleSample, MemoryHealth } from "../api/maintenance";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { Recent } from "./Recent";

// The Memories page's "Out of date" chip: a count of the memories naming a PR or issue as
// unfinished after it merged or closed, which on a press takes the list's place. A count
// shows only where the checks ran: "(0)" never stands for checks that are off.

const entry = (memory_key: string): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  version_text: "1",
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "claude-desktop",
  user_id: "-",
  session_id: "-",
  value: `value of ${memory_key}`,
});

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(async () => ({ entries: [entry("coffee_pref")], total: 1, today: 1, truncated: false })),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    storedToken: vi.fn(() => null),
    isAuthDisabled: () => false,
  };
});
vi.mock("../api/maintenance", () => ({ getOutOfDateMemories: vi.fn() }));
import { getOutOfDateMemories } from "../api/maintenance";

const sample = (n: number): EventStaleSample => ({
  memory_key: `release/blocker-${n}`,
  memory_id: `m-${n}`,
  phrase: `PR #${4100 + n} merged 2026-12-09`,
  by: "human:ana@example.com",
});
const covered = (state: EventCoverage["state"], repo = "github.com/o/r", over: Partial<EventCoverage> = {}) => ({
  repo,
  repo_tag: "repo:0123456789",
  state,
  cause: "",
  reason: "",
  setting: "",
  action: "",
  ...over,
});
const historyOff = (repo: string) =>
  covered("off", repo, {
    cause: "pr_history_off",
    reason: "PR history is off",
    setting: "LOOM_CODE_PR_HISTORY_ENABLED=true",
  });
const notIndexed = (repo: string) =>
  covered("off", repo, {
    cause: "repo_not_indexed",
    reason: "this repository is not indexed on this Loom",
    action: "tell the user, and index it only at their request (code.repo.add)",
  });
const noToken = (repo: string) =>
  covered("partial", repo, {
    cause: "no_github_token",
    reason: "no GitHub token",
    setting: "LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)",
  });

const answer = (staleness: Partial<MemoryHealth["staleness"]>, degraded?: string[]): MemoryHealth => ({
  live: 0,
  recalled_ever: 0,
  silent: 0,
  silent_older: 0,
  silent_share: 0,
  silent_after_days: 30,
  staleness: { expiring_7d: 0, ...staleness },
  ...(degraded ? { degraded } : {}),
});

const row: MyNamespaceEntry = {
  namespace: "team",
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const viewer: WhoAmI = { authenticated: true, subject: "v@example.com", org: "dev", roles: ["USER"], namespaces: [] };
const toolbar = () => screen.getByLabelText("Search and filters");
const chip = () => within(toolbar()).findByRole("button", { name: /^Out of date/ });

async function tooltipOf(button: HTMLElement) {
  await userEvent.hover(button);
  return screen.findByRole("tooltip");
}

describe("Memories: the Out of date chip", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: viewer,
      myNamespaces: [row],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("counts them for a viewer, and on a press lists them in place of the browse", async () => {
    vi.mocked(getOutOfDateMemories).mockResolvedValue(
      answer({ event_flagged: 2, event_flagged_rows: [sample(1), sample(2)], event_coverage: [covered("on")] }),
    );
    render(<Recent />);
    await screen.findByText("value of coffee_pref");
    const button = await chip();
    expect(button).toHaveAccessibleName("Out of date (2)");
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(getOutOfDateMemories).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, expect.anything());

    await userEvent.click(button);
    expect(button).toHaveAttribute("aria-pressed", "true");
    const list = screen.getByRole("region", { name: "Out-of-date memories" });
    const first = within(list).getByRole("button", { name: /release\/blocker-1/ });
    expect(first).toHaveTextContent("release/blocker-1— PR #4101 merged 2026-12-09— ana@example.com");
    expect(within(list).getAllByRole("button")).toHaveLength(2);
    expect(screen.queryByText("value of coffee_pref")).toBeNull();
    expect(await axeViolations(list)).toEqual([]);

    // A row opens its memory in the drawer, whoever wrote it.
    await userEvent.click(first);
    expect(useStore.getState().inspectedMemoryKey).toBe("release/blocker-1");
    expect(useStore.getState().inspectedAgent).toBe("*");

    // A second press brings the browse back.
    await userEvent.click(button);
    expect(await screen.findByText("value of coffee_pref")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Out-of-date memories" })).toBeNull();
  });

  it("says how many it shows of a longer list", async () => {
    const rows = Array.from({ length: 50 }, (_, i) => sample(i));
    vi.mocked(getOutOfDateMemories).mockResolvedValue(
      answer({ event_flagged: 120, event_flagged_rows: rows, event_coverage: [covered("on")] }),
    );
    render(<Recent />);
    await userEvent.click(await chip());
    expect(await screen.findByText("Showing 50 of 120")).toBeInTheDocument();
  });

  it("notes partial coverage beside the count and names the repository in its tooltip", async () => {
    vi.mocked(getOutOfDateMemories).mockResolvedValue(
      answer({
        event_flagged: 3,
        event_flagged_rows: [sample(1), sample(2), sample(3)],
        event_coverage: [covered("on"), noToken("github.com/o/p")],
      }),
    );
    render(<Recent />);
    const button = await chip();
    expect(button).toHaveAccessibleName("Out of date (3) · partial");
    expect(button).not.toHaveAttribute("aria-disabled");
    expect(await tooltipOf(button)).toHaveTextContent(
      "partial for github.com/o/p (merged PRs only): no GitHub token (the Loom operator sets LOOM_CODE_GITHUB_TOKEN (or the entry's github_token))",
    );
  });

  it("is disabled with no count when nothing is out of date over repositories that are not checked", async () => {
    vi.mocked(getOutOfDateMemories).mockResolvedValue(
      answer({
        event_flagged: 0,
        event_coverage: [
          noToken("github.com/o/p1"),
          historyOff("github.com/o/a"),
          noToken("github.com/o/p2"),
          notIndexed("github.com/o/b"),
          noToken("github.com/o/p3"),
        ],
      }),
    );
    render(<Recent />);
    const button = await chip();
    expect(button).toHaveAccessibleName("Out of date");
    expect(button).toHaveAttribute("aria-disabled", "true");
    const tip = (await tooltipOf(button)).textContent ?? "";
    // Off before partial, three lines, then how many more; no operation named.
    expect(tip).toMatch(
      /^unavailable for github\.com\/o\/a: PR history is off \(the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true\)unavailable for github\.com\/o\/b: this repository is not indexed on this Loom \(add it with Add repository on the Code page\)partial for github\.com\/o\/p1 .*\+2 more$/,
    );
    expect(tip).not.toMatch(/code\.repo\.add|memory\./);
    await userEvent.click(button);
    expect(button).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByRole("region", { name: "Out-of-date memories" })).toBeNull();
  });

  it("is disabled, never (0), when no memory names a PR or issue the caller may read", async () => {
    vi.mocked(getOutOfDateMemories).mockResolvedValue(answer({ event_flagged: 0, event_coverage: [] }));
    render(<Recent />);
    const button = await chip();
    expect(button).toHaveAccessibleName("Out of date");
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(await tooltipOf(button)).toHaveTextContent(
      /^No memory here names a PR or issue in a repository you may read$/,
    );
  });

  it("reads (0), enabled, only when every repository is checked", async () => {
    vi.mocked(getOutOfDateMemories).mockResolvedValue(answer({ event_flagged: 0, event_coverage: [covered("on")] }));
    render(<Recent />);
    const button = await chip();
    expect(button).toHaveAccessibleName("Out of date (0)");
    await userEvent.click(button);
    expect(await screen.findByText("No memory here is out of date")).toBeInTheDocument();
  });

  it("says the checks could not be read when the read fails or the server could not read them", async () => {
    vi.mocked(getOutOfDateMemories).mockRejectedValue(new Error("down"));
    render(<Recent />);
    let button = await chip();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(await tooltipOf(button)).toHaveTextContent(/^Out of date — could not be read; try again$/);
    cleanup();

    vi.mocked(getOutOfDateMemories).mockResolvedValue(
      answer({ event_coverage: [] }, ["memory.health: events_unread (RuntimeError)"]),
    );
    render(<Recent />);
    button = await chip();
    expect(button).toHaveAccessibleName("Out of date");
    expect(await tooltipOf(button)).toHaveTextContent(/^Out of date — could not be read; try again$/);
  });
});
