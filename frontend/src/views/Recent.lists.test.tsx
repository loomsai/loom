import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MemoryListEntry, MemoryListResponse, MyNamespaceEntry, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { readPlace, rememberPlace, restorePlace } from "../lib/place";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";
import { ToastViewport } from "../components/Toast";
import { axeViolations } from "../test/axe";

// The Memories list against the list rules: one count, in the toolbar; the toolbar in
// every state, with the one state pattern under it; an Agent and a Status select in
// place of the chip row and the header toggle; the select-all and Shift-click range
// selection, cleared by Escape.

const entry = (memory_key: string, over: Partial<MemoryListEntry> = {}): MemoryListEntry => ({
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
  user_id: "alice",
  session_id: "s1",
  value: `value of ${memory_key}`,
  ...over,
});

const ROWS = [
  entry("a/pinned", { pinned: true }),
  entry("b/verified", { verification: "human", verified_by: "human:o@example.com", agent: "support-bot" }),
  entry("c/conflicted", { agent: "support-bot", status: "conflicted" }),
  entry("d/plain"),
];

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(),
    getMemory: vi.fn(),
    pinMemory: vi.fn(async () => ({ version: 2, pinned: true })),
    // The review's preview: no live row under the writer asked for.
    applyMemories: vi.fn(async () => ({
      dry_run: true,
      matched: 0,
      applied: 0,
      would_apply: 0,
      refused: 0,
      noop: 0,
      failed: 0,
      truncated: false,
      rows: [],
    })),
    storedToken: vi.fn(() => null),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => ["c/conflicted"]),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
import { applyMemories, conflictKeys, getMemory, listMemories, pinMemory, storedToken } from "../api";

const owner: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const row: MyNamespaceEntry = {
  namespace: "team",
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

// Click UI's Select items carry no option role; they are addressed by value.
const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
const toolbar = () => screen.getByLabelText("Search and filters");
const shown = () => ROWS.map((r) => r.memory_key).filter((k) => screen.queryByText(k));

async function pick(select: string, value: string) {
  await userEvent.click(within(toolbar()).getByRole("button", { name: select }));
  await waitFor(() => expect(item(value)).not.toBeNull());
  await userEvent.click(item(value) as HTMLElement);
}

describe("Memories list chrome", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockResolvedValue({ entries: ROWS, total: 1234, today: 2, truncated: false });
    useStore.setState({
      authed: true,
      whoami: owner,
      myNamespaces: [row],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
    // The page keeps an Undecided Status in the address (`stage`): the next case starts clean.
    history.replaceState(null, "", "/");
  });

  it("explains a page of user profiles and reaches the memory after it", async () => {
    // Exercise the client that removes profile sections after the server pages the rows.
    const api = await vi.importActual<typeof import("../api")>("../api");
    vi.mocked(listMemories).mockImplementation(api.listMemories);
    const profiles = Array.from({ length: 51 }, (_, i) =>
      entry("profile/summary", { agent: "-", user_id: `user${i}`, session_id: "-", memory_type: "profile" }),
    );
    const all = [...profiles, entry("saved-note")];
    vi.stubGlobal("fetch", async (_url: string, init: RequestInit) => {
      const { offset = 0, limit } = JSON.parse(String(init.body));
      return Response.json({
        entries: all.slice(offset, offset + limit),
        total: all.length,
        today: 0,
        truncated: true,
      });
    });
    try {
      render(<Recent />);
      const pager = await screen.findByRole("navigation", { name: "Memories pages" });
      expect(screen.queryByText("No memories yet")).toBeNull();
      expect(screen.getByText(/50 profile sections/)).toBeInTheDocument();
      expect(toolbar()).toHaveTextContent("1–50 of 52");
      await userEvent.click(within(pager).getByRole("button", { name: "Next page" }));
      await screen.findByText("saved-note");
      expect(screen.queryByText("profile/summary")).toBeNull();
      expect(screen.getByText(/1 profile section/)).toBeInTheDocument();
      expect(toolbar()).toHaveTextContent("51–52 of 52");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("drops the hidden profile count while the next namespace loads", async () => {
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [], hiddenProfiles: 2, total: 2, today: 0, truncated: false })
      .mockImplementation(() => new Promise<never>(() => {}));
    render(<Recent />);
    await screen.findByText(/2 profile sections/);
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(await screen.findByText("Loading memories")).toBeInTheDocument();
    expect(screen.queryByText(/2 profile sections/)).toBeNull();
  });

  // A browsed page, then reads held open: a new page size, then a filter cleared.
  function browseThenHold() {
    let hold = false;
    vi.mocked(listMemories).mockImplementation(async (_id, limit = 50, opts): Promise<MemoryListResponse> => {
      if (limit === 1000) return { entries: ROWS.slice(0, 2), total: 2, today: 0, truncated: false };
      const from = opts?.offset ?? 0;
      const answer = {
        entries: Array.from({ length: limit }, (_, i) => entry(`k${from + i}`)),
        total: 1234,
        today: 0,
        truncated: false,
      };
      return hold ? new Promise<MemoryListResponse>(() => {}) : answer;
    });
    return () => {
      hold = true;
    };
  }

  it("says it is loading, with the namespace's total, while a new page size reads", async () => {
    const holdReads = browseThenHold();
    render(<Recent />);
    await screen.findByText("k0");
    const pager = () => screen.getByRole("navigation", { name: "Memories pages" });
    holdReads();
    await userEvent.click(within(pager()).getByRole("button", { name: "Rows per page" }));
    await userEvent.click(await screen.findByText(/^100/));
    await waitFor(() => expect(pager()).toHaveTextContent("Loading… · 1,234 rows in all"));
  });

  it("does not count a cleared filter's matches as the namespace's total", async () => {
    const holdReads = browseThenHold();
    render(<Recent />);
    await screen.findByText("k0");
    await pick("Status", "pinned");
    await waitFor(() => expect(listMemories).toHaveBeenLastCalledWith(expect.anything(), 1000, expect.anything()));
    holdReads();
    await userEvent.click(within(toolbar()).getByRole("button", { name: "Clear filters" }));
    const pager = await screen.findByRole("navigation", { name: "Memories pages" });
    expect(pager).toHaveTextContent("1,234 rows in all");
    expect(pager).not.toHaveTextContent(/\b2 rows in all/);
  });

  // A select narrows the list too: the row does not blame the typed tag alone.
  it("says the filters in force match nothing when a status narrows a typed tag", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.tags?.length
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: ROWS, total: 4, today: 0, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await userEvent.type(screen.getByLabelText("Search memories"), "tag:nomatch");
    expect(await screen.findByText((_, el) => el?.textContent === "No memories match tag:nomatch")).toBeInTheDocument();
    await pick("Status", "pinned");
    expect(
      await screen.findByText((_, el) => el?.textContent === "No memories match the filters in force"),
    ).toBeInTheDocument();
  });

  it("offers no pager over the old rows while a new filter's read is in flight", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, limit = 50): Promise<MemoryListResponse> => {
      if (limit === 1000) return new Promise<MemoryListResponse>(() => {});
      const entries = Array.from({ length: 50 }, (_, i) => entry(`p${i}`, { pinned: true }));
      return { entries, total: 1234, today: 0, truncated: false };
    });
    render(<Recent />);
    await screen.findByText("p0");
    expect(screen.getByRole("navigation", { name: "Memories pages" })).toHaveTextContent("of 1,234");
    await pick("Status", "pinned");
    await waitFor(() => expect(listMemories).toHaveBeenLastCalledWith(expect.anything(), 1000, expect.anything()));
    // The pinned rows on screen came from the browsed page: no "of 50" from them.
    expect(screen.queryByRole("navigation", { name: "Memories pages" })).toBeNull();
  });

  it("drops what the pager said of a page when a filter replaces its read", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, limit = 50, opts): Promise<MemoryListResponse> => {
      if (limit === 1000) {
        const entries = Array.from({ length: 30 }, (_, i) => entry(`pin${i}`, { pinned: true }));
        return { entries, total: 30, today: 0, truncated: false };
      }
      if ((opts?.offset ?? 0) > 0) return new Promise<MemoryListResponse>(() => {});
      return { entries: Array.from({ length: 50 }, (_, i) => entry(`k${i}`)), total: 1234, today: 0, truncated: false };
    });
    render(<Recent />);
    await screen.findByText("k0");
    const pager = () => screen.getByRole("navigation", { name: "Memories pages" });
    fireEvent.click(within(pager()).getByRole("button", { name: "Next page" }));
    expect(within(pager()).getByRole("status")).toHaveTextContent("Page 2 of 25");
    await pick("Status", "pinned");
    expect(await screen.findByText("pin0")).toBeInTheDocument();
    expect(within(pager()).getByRole("status")).toBeEmptyDOMElement();
  });

  it("counts a cut-short tag filter's matches from the server", async () => {
    // A viewer's read is cut to 100 rows; the server still counts every match.
    vi.mocked(listMemories).mockImplementation(
      async (_id, limit = 50): Promise<MemoryListResponse> =>
        limit === 1000
          ? {
              entries: Array.from({ length: 100 }, (_, i) => entry(`t${i}`, { tags: ["api"] })),
              total: 340,
              today: 0,
              truncated: true,
            }
          : { entries: ROWS, total: 1234, today: 0, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await userEvent.type(screen.getByLabelText("Search memories"), "tag:api");
    await waitFor(() => expect(toolbar()).toHaveTextContent("340 matches"));
    expect(screen.getByText(/Showing the newest matches/)).toBeInTheDocument();
    // The pager covers the rows read: the newest 100, not every match.
    expect(screen.getByRole("navigation", { name: "Memories pages" })).toHaveTextContent("1–50 of the newest 100");
  });

  it("drops the server's count while a typed tag waits to be applied", async () => {
    vi.mocked(listMemories).mockImplementation(
      async (_id, limit = 50): Promise<MemoryListResponse> =>
        limit === 1000
          ? {
              entries: Array.from({ length: 100 }, (_, i) =>
                entry(`t${i}`, { tags: i < 3 ? ["api", "web"] : ["api"] }),
              ),
              total: 340,
              today: 0,
              truncated: true,
            }
          : { entries: ROWS, total: 1234, today: 0, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    const box = screen.getByLabelText("Search memories");
    await userEvent.type(box, "tag:api");
    await waitFor(() => expect(toolbar()).toHaveTextContent("340 matches"));
    // The second tag narrows the rows at once; its read waits for the typing to pause.
    fireEvent.change(box, { target: { value: "tag:api tag:web" } });
    expect(toolbar()).not.toHaveTextContent("340");
  });

  it("counts a cut-short status filter's pager plainly, the note saying what it covers", async () => {
    vi.mocked(listMemories).mockImplementation(
      async (_id, limit = 50): Promise<MemoryListResponse> =>
        limit === 1000
          ? {
              entries: Array.from({ length: 1000 }, (_, i) => entry(`p${i}`, i < 60 ? { verification: "human" } : {})),
              total: 5000,
              today: 0,
              truncated: true,
            }
          : { entries: ROWS, total: 1234, today: 0, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "verified");
    await waitFor(() => expect(toolbar()).toHaveTextContent("60 matches"));
    // 60 verified among the newest rows read: not "the newest 60".
    const pager = screen.getByRole("navigation", { name: "Memories pages" });
    expect(pager).toHaveTextContent("1–50 of 60");
    expect(pager).not.toHaveTextContent("newest");
    expect(screen.getByText(/among the newest ones read/)).toBeInTheDocument();
  });

  it("counts a cut-short tag read plainly once a status narrows it here too", async () => {
    vi.mocked(listMemories).mockImplementation(
      async (_id, limit = 50): Promise<MemoryListResponse> =>
        limit === 1000
          ? {
              entries: Array.from({ length: 100 }, (_, i) =>
                entry(`t${i}`, { tags: ["api"], ...(i < 60 ? { verification: "human" as const } : {}) }),
              ),
              total: 340,
              today: 0,
              truncated: true,
            }
          : { entries: ROWS, total: 1234, today: 0, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await userEvent.type(screen.getByLabelText("Search memories"), "tag:api");
    await waitFor(() => expect(toolbar()).toHaveTextContent("340 matches"));
    await pick("Status", "verified");
    await waitFor(() => expect(toolbar()).toHaveTextContent("60 matches"));
    expect(screen.getByRole("navigation", { name: "Memories pages" })).not.toHaveTextContent("newest");
  });

  it("counts the rows on screen when the read was not cut short, whatever the server total", async () => {
    // The page keeps profile rows out; the server counted them.
    vi.mocked(listMemories).mockImplementation(
      async (_id, limit = 50): Promise<MemoryListResponse> =>
        limit === 1000
          ? {
              entries: [entry("a1", { tags: ["api"] }), entry("a2", { tags: ["api"] })],
              total: 300,
              today: 0,
              truncated: false,
            }
          : { entries: ROWS, total: 1234, today: 0, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await userEvent.type(screen.getByLabelText("Search memories"), "tag:api");
    await waitFor(() => expect(toolbar()).toHaveTextContent("2 matches"));
    expect(toolbar()).not.toHaveTextContent("300");
  });

  it("counts the rows on screen when the server matched the tags another way (a release behind)", async () => {
    vi.mocked(listMemories).mockImplementation(
      async (_id, limit = 50): Promise<MemoryListResponse> =>
        limit === 1000
          ? {
              // Any one tag: 300 rows, of which 2 carry both.
              entries: [
                entry("both1", { tags: ["api", "web"] }),
                entry("both2", { tags: ["api", "web"] }),
                entry("one", { tags: ["api"] }),
              ],
              total: 300,
              today: 0,
              truncated: true,
              ignored_args: ["tags_every"],
            }
          : { entries: ROWS, total: 1234, today: 0, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await userEvent.type(screen.getByLabelText("Search memories"), "tag:api tag:web");
    await waitFor(() => expect(toolbar()).toHaveTextContent("2 matches"));
    expect(toolbar()).not.toHaveTextContent("300");
  });

  // Next waits for the page's read, and the pager pages from the rows on screen.
  it("asks for the next page once when Next is pressed twice while it loads", async () => {
    const offsets: number[] = [];
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      const from = opts?.offset ?? 0;
      offsets.push(from);
      const answer = {
        entries: Array.from({ length: 50 }, (_, i) => entry(`k${from + i}`)),
        total: 200,
        today: 0,
        truncated: false,
      };
      return from === 0 ? answer : new Promise<typeof answer>(() => {});
    });
    render(<Recent />);
    await screen.findByText("k0");
    const pager = () => screen.getByRole("navigation", { name: "Memories pages" });
    fireEvent.click(within(pager()).getByRole("button", { name: "Next page" }));
    await waitFor(() => expect(offsets).toContain(50));
    // The rows on screen are still page 1, and the pager says so.
    expect(pager()).toHaveTextContent("1–50 of 200");
    expect(within(pager()).getByRole("button", { name: "Next page" })).toBeDisabled();
    fireEvent.click(within(pager()).getByRole("button", { name: "Next page" }));
    expect(offsets.filter((o) => o > 50)).toEqual([]);
  });

  it("says where the list stands once, at the end of the toolbar", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    expect(toolbar()).toHaveTextContent("1–4 of 1,234");
    // No "1,234 total" / "2 today" badges beside it.
    expect(screen.queryByText(/total$/)).toBeNull();
    expect(screen.queryByText(/today$/)).toBeNull();
  });

  it("keeps the toolbar up while the first page loads", async () => {
    vi.mocked(listMemories).mockImplementation(() => new Promise(() => {}));
    render(<Recent />);
    expect(screen.getByLabelText("Search memories")).toBeInTheDocument();
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Loading memories" })).toBeInTheDocument();
  });

  it("says a failed read with a Retry, never the empty state or a zero count", async () => {
    vi.mocked(listMemories).mockRejectedValueOnce(
      new ApiError({ status: 503, code: "INTERNAL", message: "ClickHouse timed out after 30 s", requestId: "req-42" }),
    );
    render(<Recent />);
    expect(await screen.findByText("Couldn't load memories")).toBeInTheDocument();
    expect(screen.getByText("req-42").tagName).toBe("CODE");
    expect(screen.queryByText("No memories yet")).toBeNull();
    expect(toolbar()).not.toHaveTextContent(/\d/);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("d/plain")).toBeInTheDocument();
  });

  it("shows one Add memory while the namespace is empty: the empty state's", async () => {
    vi.mocked(listMemories).mockResolvedValue({ entries: [], total: 0, today: 0, truncated: false });
    render(<Recent />);
    expect(await screen.findByText("No memories yet")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /Add memory/ })).toHaveLength(1);
    expect(screen.getByLabelText("Search memories")).toBeInTheDocument();
  });

  it("filters by status: pinned, conflicted, verified", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    // No chip row under the toolbar.
    expect(screen.queryByRole("button", { name: /^Pinned/ })).toBeNull();
    await pick("Status", "pinned");
    await waitFor(() => expect(shown()).toEqual(["a/pinned"]));
    expect(toolbar()).toHaveTextContent("1 match");
    await pick("Status", "conflicted");
    await waitFor(() => expect(shown()).toEqual(["c/conflicted"]));
    await pick("Status", "verified");
    await waitFor(() => expect(shown()).toEqual(["b/verified"]));
    await userEvent.click(within(toolbar()).getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(shown()).toEqual(ROWS.map((r) => r.memory_key)));
  });

  it("filters by agent, and keeps every agent it has seen in the select", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    expect(within(toolbar()).getByRole("button", { name: "Agent" })).toHaveTextContent("Every agent");
    vi.mocked(listMemories).mockResolvedValue({
      entries: ROWS.filter((r) => r.agent === "support-bot"),
      total: 2,
      today: 0,
      truncated: false,
    });
    await pick("Agent", "support-bot");
    await waitFor(() => expect(shown()).toEqual(["b/verified", "c/conflicted"]));
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({ agent: "support-bot" });
    await userEvent.click(within(toolbar()).getByRole("button", { name: "Agent" }));
    await waitFor(() => expect(item("claude-desktop")).not.toBeNull());
  });

  it("selects a Shift-click range, every row on the page, and clears on Escape", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: "Select a/pinned" }));
    await user.keyboard("{Shift>}");
    await user.click(screen.getByRole("checkbox", { name: "Select c/conflicted" }));
    await user.keyboard("{/Shift}");
    expect(toolbar()).toHaveTextContent("3 selected");
    const all = within(toolbar()).getByRole("checkbox", { name: "Select all 4 on this page" });
    expect(all).toHaveAttribute("aria-checked", "mixed");
    await user.click(all);
    expect(toolbar()).toHaveTextContent("4 selected");
    expect(within(toolbar()).getByRole("checkbox", { name: "Select all 4 on this page" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    (document.activeElement as HTMLElement | null)?.blur();
    await user.keyboard("{Escape}");
    expect(toolbar()).not.toHaveTextContent("selected");
  });

  // memory.pin writes a whole new version: the bulk Pin hands over the row it read.
  it("pins a selected row with the row memory.get read, tags and provenance included", async () => {
    const detail: MemoryDetail = {
      found: true,
      value: "value of d/plain",
      memory_type: "semantic",
      confidence: 0.8,
      version: 1,
      version_text: "1",
      pinned: false,
      created_at: "2026-09-18T09:00:00Z",
      tags: ["infra"],
      source_trace: "conversation:t1",
      agent: "claude-desktop",
      user_id: "alice",
      session_id: "s1",
    };
    vi.mocked(getMemory).mockResolvedValue(detail);
    vi.mocked(listMemories).mockResolvedValue({
      entries: [entry("d/plain", { user_id: "alice", session_id: "s1" })],
      total: 1,
      today: 0,
      truncated: false,
    });
    render(<Recent />);
    await screen.findByText("d/plain");
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: "Select d/plain" }));
    await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
    await waitFor(() => expect(pinMemory).toHaveBeenCalledTimes(1));
    // Read by the listed row's own user and session, so the fallback cannot answer another's.
    expect(vi.mocked(getMemory).mock.calls[0]).toEqual([
      { org: "dev", namespace: "team", agent: "claude-desktop", user_id: "alice", session_id: "s1" },
      "d/plain",
    ]);
    expect(vi.mocked(pinMemory).mock.calls[0]).toEqual([
      { org: "dev", namespace: "team", agent: "claude-desktop", user_id: "alice", session_id: "s1" },
      "d/plain",
      detail,
    ]);
  });

  it("pins a namespace-wide definition stored with the placeholder writer", async () => {
    const detail = {
      found: true,
      value: "v",
      version: 1,
      version_text: "1",
      pinned: false,
      agent: "-",
      user_id: "-",
      session_id: "-",
    } as MemoryDetail;
    vi.mocked(getMemory).mockResolvedValue(detail);
    vi.mocked(listMemories).mockResolvedValue({
      entries: [entry("d/plain", { agent: "-", user_id: "-", session_id: "-" })],
      total: 1,
      today: 0,
      truncated: false,
    });
    render(<Recent />);
    await screen.findByText("d/plain");
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: "Select d/plain" }));
    await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
    await waitFor(() => expect(pinMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(pinMemory).mock.calls[0]![0]).toMatchObject({ agent: "-", user_id: "-", session_id: "-" });
  });

  describe("two rows of one key", () => {
    const two = (over: Partial<MemoryListEntry> = {}) => [
      entry("d/plain", { user_id: "alice", session_id: "s1", ...over }),
      entry("d/plain", { user_id: "alice", session_id: "s2", ...over }),
    ];
    const show = async (entries: MemoryListEntry[]) => {
      vi.mocked(getMemory).mockResolvedValue({
        found: true,
        value: "v",
        version: 1,
        version_text: "1",
        pinned: false,
        agent: "claude-desktop",
        user_id: "alice",
        session_id: "s2",
      } as MemoryDetail);
      vi.mocked(listMemories).mockResolvedValue({ entries, total: entries.length, today: 0, truncated: false });
      render(<Recent />);
      await screen.findAllByText("d/plain");
      return screen.getAllByRole("checkbox", { name: "Select d/plain" });
    };

    it("selects, and pins, only the row that was ticked", async () => {
      const boxes = await show(two());
      const user = userEvent.setup();
      await user.click(boxes[1]!);
      expect(boxes[0]).toHaveAttribute("aria-checked", "false");
      expect(boxes[1]).toHaveAttribute("aria-checked", "true");
      await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
      await waitFor(() => expect(pinMemory).toHaveBeenCalledTimes(1));
      expect(vi.mocked(getMemory).mock.calls[0]![0]).toMatchObject({ user_id: "alice", session_id: "s2" });
      expect(vi.mocked(pinMemory).mock.calls[0]![0]).toMatchObject({ user_id: "alice", session_id: "s2" });
    });

    it("refuses to pin a namesake returned after the selected row disappears", async () => {
      const boxes = await show(two());
      const user = userEvent.setup();
      await user.click(boxes[0]!);
      await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
      await waitFor(() => expect(toolbar()).not.toHaveTextContent("1 selected"));
      expect(getMemory).toHaveBeenCalledWith(expect.objectContaining({ session_id: "s1" }), "d/plain");
      expect(pinMemory).not.toHaveBeenCalled();
    });

    // Fails when the review is given the namesake, or reads the row under another writer.
    it("reviews a delete of only the selected writer's row", async () => {
      const boxes = await show(two());
      const user = userEvent.setup();
      await user.click(boxes[0]!);
      await user.click(within(toolbar()).getByRole("button", { name: "Delete…" }));
      const dialog = await screen.findByRole("dialog", { name: "Delete 1 memory" }, { timeout: 5000 });
      fireEvent.change(within(dialog).getByLabelText("Reason"), { target: { value: "stale" } });
      await user.click(within(dialog).getByRole("button", { name: "Preview" }));
      await within(dialog).findByText("No row matches.");
      expect(applyMemories).toHaveBeenCalledExactlyOnceWith(
        { org: "dev", namespace: "team" },
        {
          agent: "claude-desktop",
          user_id: "alice",
          session_id: "s1",
          action: "delete",
          reason: "stale",
          target: { keys: ["d/plain"] },
          dry_run: true,
        },
      );
      // Nothing was written: the row stays ticked when the review closes.
      await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(toolbar()).toHaveTextContent("1 selected");
    });

    // Fails when the review is not given the version the page listed: a row written since
    // the list was read would be deleted at a version the page never showed.
    it("holds a reviewed delete to the version the page listed", async () => {
      vi.mocked(applyMemories).mockResolvedValueOnce({
        dry_run: true,
        matched: 1,
        applied: 0,
        would_apply: 1,
        refused: 0,
        noop: 0,
        failed: 0,
        truncated: false,
        rows: [{ memory_key: "d/plain", status: "would_apply", version_text: "2", detail: "" }],
      });
      const boxes = await show(two());
      const user = userEvent.setup();
      await user.click(boxes[0]!);
      await user.click(within(toolbar()).getByRole("button", { name: "Delete…" }));
      const dialog = await screen.findByRole("dialog", { name: "Delete 1 memory" }, { timeout: 5000 });
      fireEvent.change(within(dialog).getByLabelText("Reason"), { target: { value: "stale" } });
      await user.click(within(dialog).getByRole("button", { name: "Preview" }));
      expect(
        await within(dialog).findByText(
          "Refused: Changed since it was listed. Close the review, read it and tick it again.",
        ),
      ).toBeInTheDocument();
      const write = within(dialog).getByRole("button", { name: "Delete 0 memories" });
      expect(write).toHaveAttribute("aria-disabled", "true");
      await user.click(write);
      expect(applyMemories).toHaveBeenCalledTimes(1);
    });

    // The server refuses `memory.apply` to a token narrowed to one user or session.
    it("shows a narrowed token Change, Expire and Delete unavailable with why, sends nothing, and still pins", async () => {
      const claims = { read_scope: "own_user", read_user_id: "alice" };
      vi.mocked(storedToken).mockReturnValue(`h.${btoa(JSON.stringify(claims))}.s`);
      try {
        const boxes = await show(two());
        const user = userEvent.setup();
        await user.click(boxes[1]!);
        const del = within(toolbar()).getByRole("button", { name: "Delete…" });
        expect(del).toHaveAttribute("aria-disabled", "true");
        expect(del).toHaveAccessibleDescription(
          "This token is narrowed to one user or session, and Delete here needs one that reads the whole namespace. Open the memory to delete it.",
        );
        await user.click(del);
        const expire = within(toolbar()).getByRole("button", { name: "Expire…" });
        expect(expire).toHaveAttribute("aria-disabled", "true");
        expect(expire).toHaveAccessibleDescription(
          "This token is narrowed to one user or session, and Expire here needs one that reads the whole namespace. Open the memory to change its expiry.",
        );
        await user.click(expire);
        const change = within(toolbar()).getByRole("button", { name: "Change…" });
        expect(change).toHaveAttribute("aria-disabled", "true");
        expect(change).toHaveAccessibleDescription(
          "This token is narrowed to one user or session, and Change here needs one that reads the whole namespace. Open the memory to change its tags or lock it.",
        );
        await user.click(change);
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
        expect(applyMemories).not.toHaveBeenCalled();
        expect(toolbar()).toHaveTextContent("1 selected");
        await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
        await waitFor(() => expect(pinMemory).toHaveBeenCalledTimes(1));
      } finally {
        vi.mocked(storedToken).mockReturnValue(null);
      }
    });

    it("does not guess between rows that name no writer: the pin is refused, not sent to either", async () => {
      const boxes = await show(two({ user_id: undefined, session_id: undefined }));
      const user = userEvent.setup();
      await user.click(boxes[0]!);
      await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
      await waitFor(() => expect(toolbar()).not.toHaveTextContent("1 selected"));
      expect(getMemory).not.toHaveBeenCalled();
      expect(pinMemory).not.toHaveBeenCalled();
    });

    it("marks as open only the row the inspector holds", async () => {
      useStore.setState({
        inspectedMemoryKey: "d/plain",
        inspectedAgent: "claude-desktop",
        inspectedOwner: { user_id: "alice", session_id: "s2" },
      });
      const boxes = await show(two());
      const open = document.querySelectorAll("[data-active]");
      expect(open).toHaveLength(1);
      expect(open[0]!.contains(boxes[1]!)).toBe(true);
      useStore.setState({ inspectedMemoryKey: null, inspectedAgent: "", inspectedOwner: null });
    });

    it("restores focus to the same writer when returning to the list", async () => {
      const boxes = await show(two());
      const [first, second] = boxes.map(
        (box) => box.closest(".list-row")!.querySelector<HTMLElement>("[data-row-open]")!,
      );
      second!.focus();
      rememberPlace({ key: null, agent: "" });
      first!.focus();
      restorePlace(readPlace(history.state), false);
      await waitFor(() => expect(second).toHaveFocus());
    });
  });

  it("counts a pin that committed with lists behind as pinned, and says a failure apart", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      found: true,
      value: "v",
      version: 1,
      version_text: "1",
      pinned: false,
      agent: "claude-desktop",
      user_id: "alice",
      session_id: "s1",
    } as MemoryDetail);
    vi.mocked(listMemories).mockResolvedValue({
      entries: [entry("d/one"), entry("d/two")],
      total: 2,
      today: 0,
      truncated: false,
    });
    const pending = new ApiError({ status: 503, code: "PUBLICATION_PENDING", requestId: "req-p", detail: {} });
    vi.mocked(pinMemory).mockRejectedValueOnce(pending);
    render(
      <>
        <ToastViewport />
        <Recent />
      </>,
    );
    await screen.findByText("d/one");
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: "Select d/one" }));
    await user.click(screen.getByRole("checkbox", { name: "Select d/two" }));
    await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
    expect(await screen.findByText("Pinned 2 · lists may show the old state for a moment")).toBeInTheDocument();
    expect(screen.getByText("request id req-p")).toBeInTheDocument();
    cleanup();
    vi.mocked(pinMemory).mockRejectedValueOnce(pending);
    vi.mocked(pinMemory).mockRejectedValueOnce(
      new ApiError({ status: 500, code: "INTERNAL", requestId: "req-f", detail: {} }),
    );
    render(
      <>
        <ToastViewport />
        <Recent />
      </>,
    );
    await screen.findByText("d/one");
    await user.click(screen.getByRole("checkbox", { name: "Select d/one" }));
    await user.click(screen.getByRole("checkbox", { name: "Select d/two" }));
    await user.click(within(toolbar()).getByRole("button", { name: "Pin" }));
    expect(
      await screen.findByText("Pinned 1 · 1 failed · lists may show the old state for a moment"),
    ).toBeInTheDocument();
    expect(document.querySelector("[data-toast-kind]")).toHaveAttribute("data-toast-kind", "error");
    expect(screen.getByText("request id req-f")).toBeInTheDocument();
  });
});

describe("Memories status filters over the whole namespace", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockResolvedValue({ entries: ROWS, total: 1234, today: 2, truncated: false });
    useStore.setState({
      authed: true,
      whoami: owner,
      myNamespaces: [row],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
    // The page keeps an Undecided Status in the address (`stage`): the next case starts clean.
    history.replaceState(null, "", "/");
  });

  it("asks the server for pinned rows and counts them from its total", async () => {
    vi.mocked(listMemories).mockImplementation(
      async (_id, _limit, opts): Promise<MemoryListResponse> =>
        opts?.pinnedOnly
          ? {
              entries: Array.from({ length: 1000 }, (_, i) => entry(`pin${i}`, { pinned: true })),
              total: 1500,
              today: 0,
              truncated: true,
            }
          : { entries: ROWS, total: 1234, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "pinned");
    expect(await screen.findByText("pin0")).toBeInTheDocument();
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({ pinnedOnly: true });
    await waitFor(() => expect(toolbar()).toHaveTextContent("1,500 matches"));
    expect(
      screen.getByText("Showing the newest matches. Add a tag or a search word to narrow them."),
    ).toBeInTheDocument();
  });

  it("keeps the pinned rows among those read when the server does not know pinned_only", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: ROWS,
      total: 1234,
      today: 2,
      truncated: true,
      ignored_args: ["pinned_only"],
    });
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "pinned");
    await waitFor(() => expect(shown()).toEqual(["a/pinned"]));
    expect(toolbar()).toHaveTextContent("1 match");
    expect(screen.getByText("Showing the pinned memories among the newest ones read.")).toBeInTheDocument();
  });

  it("asks the server for conflicted rows and lists each by its own row", async () => {
    const older = entry("shared-key", { agent: "agent-a", status: "conflicted", value: "the older conflicted value" });
    vi.mocked(listMemories).mockImplementation(
      async (_id, _limit, opts): Promise<MemoryListResponse> =>
        opts?.conflictedOnly
          ? { entries: [older], total: 1, today: 0, truncated: false }
          : { entries: ROWS, total: 1234, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "conflicted");
    expect(await screen.findByText("the older conflicted value")).toBeInTheDocument();
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({ conflictedOnly: true });
    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match"));
  });

  // Agent A's older row is conflicted; agent B wrote the same key later and its row is not.
  // A server a release behind lists both: the page keeps A by its own status, never B.
  it("keeps the conflicted row, not another agent's newer row under the same key", async () => {
    const newer = entry("shared-key", { agent: "agent-b", status: "active", value: "the newer active value" });
    const older = entry("shared-key", { agent: "agent-a", status: "conflicted", value: "the older conflicted value" });
    vi.mocked(conflictKeys).mockResolvedValue(["shared-key"]);
    vi.mocked(listMemories).mockResolvedValue({
      entries: [newer, older, ...ROWS],
      total: 1234,
      today: 2,
      truncated: false,
      ignored_args: ["conflicted_only"],
    });
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "conflicted");
    expect(await screen.findByText("the older conflicted value")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("the newer active value")).toBeNull());
    expect(screen.getAllByText("shared-key")).toHaveLength(1);
    expect(toolbar()).toHaveTextContent("2 matches");
  });

  // An idea a coding session stored from the assistant alone: undecided by the server's stage.
  const idea = entry("ci/caching", {
    tags: ["source:claude-code", "source_role:assistant"],
    stage: "undecided",
    value: "move CI caching to a Redis sidecar",
  });

  it("asks the server for undecided rows", async () => {
    vi.mocked(listMemories).mockImplementation(
      async (_id, _limit, opts): Promise<MemoryListResponse> =>
        opts?.undecidedOnly
          ? { entries: [idea], total: 1, today: 0, truncated: false }
          : { entries: ROWS, total: 1234, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "undecided");
    expect(await screen.findByText("move CI caching to a Redis sidecar")).toBeInTheDocument();
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({ undecidedOnly: true });
    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match"));
    expect(shown()).toEqual([]);
  });

  it("keeps only undecided rows when the server does not know undecided_only", async () => {
    const decided = entry("ci/decided", { stage: "decided", value: "the decided row" });
    vi.mocked(listMemories).mockResolvedValue({
      entries: [idea, decided, ...ROWS],
      total: 1234,
      today: 2,
      truncated: true,
      ignored_args: ["undecided_only"],
    });
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "undecided");
    await waitFor(() => expect(shown()).toEqual([]));
    expect(screen.getByText("move CI caching to a Redis sidecar")).toBeInTheDocument();
    expect(screen.queryByText("the decided row")).toBeNull();
    expect(toolbar()).toHaveTextContent("1 match");
    expect(screen.getByText("Showing the undecided memories among the newest ones read.")).toBeInTheDocument();
  });

  it("the undecided chip applies the Undecided status, and pressing it again returns to Live", async () => {
    vi.mocked(listMemories).mockImplementation(
      async (_id, _limit, opts): Promise<MemoryListResponse> =>
        opts?.undecidedOnly
          ? { entries: [idea], total: 1, today: 0, truncated: false }
          : { entries: [idea, ...ROWS], total: 1235, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("d/plain");
    const chip = screen.getByRole("button", { name: "Filter by Undecided" });
    expect(chip).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(chip);
    await waitFor(() => expect(shown()).toEqual([]));
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({ undecidedOnly: true });
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent("Undecided");
    const pressed = screen.getByRole("button", { name: "Filter by Undecided" });
    expect(pressed).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(pressed);
    await waitFor(() => expect(shown()).toEqual(ROWS.map((r) => r.memory_key)));
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent("Live");
  });
});

// The two instruction-file statuses are asked of the server; the refs come with every
// entry unnamed, so a replica a release behind (which lists every row) is filtered here.
describe("Memories instruction-file statuses", () => {
  const ref = { repo: "repo:0123456789", repo_name: "acme/app", path: "AGENTS.md", current: true };
  const inFile = entry("e/in-file", { instruction_refs: [{ ...ref, state: "present" }] });
  const kept = entry("f/kept", { instruction_refs: [{ ...ref, state: "kept" }] });
  const declined = entry("g/declined", { instruction_refs: [{ ...ref, state: "declined", current: false }] });
  const MIXED = [...ROWS, inFile, kept, declined];
  const listed = () => MIXED.map((r) => r.memory_key).filter((k) => screen.queryByText(k));

  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts): Promise<MemoryListResponse> => {
      if (opts?.instructionState === "present")
        return { entries: [inFile, kept], total: 2, today: 0, truncated: false };
      if (opts?.instructionState === "declined") return { entries: [declined], total: 1, today: 0, truncated: false };
      return { entries: MIXED, total: 1234, today: 2, truncated: false };
    });
    useStore.setState({
      authed: true,
      whoami: owner,
      myNamespaces: [row],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
    // The page keeps an Undecided Status in the address (`stage`): the next case starts clean.
    history.replaceState(null, "", "/");
  });

  it("asks the server for the memories an instruction file carries, kept lines included", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "in_file");
    await waitFor(() => expect(listed()).toEqual(["e/in-file", "f/kept"]));
    const opts = vi.mocked(listMemories).mock.calls.at(-1)?.[2];
    expect(opts).toMatchObject({ instructionState: "present" });
    // Named, the refs would 422 on a replica a release behind: they come with every entry.
    expect(opts?.fields).not.toContain("instruction_refs");
    // Each card says which file carries it.
    expect(screen.getAllByText("In AGENTS.md · acme/app")).toHaveLength(2);
  });

  it("asks the server for the memories a review declined", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "declined_in_review");
    await waitFor(() => expect(listed()).toEqual(["g/declined"]));
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({ instructionState: "declined" });
    expect(toolbar()).toHaveTextContent("1 match");
  });

  it("keeps the matching rows by their refs when the server does not know instruction_state", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: MIXED,
      total: 1234,
      today: 2,
      truncated: true,
      ignored_args: ["instruction_state"],
    });
    render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "declined_in_review");
    await waitFor(() => expect(listed()).toEqual(["g/declined"]));
    expect(screen.getByText("Showing the memories declined in review among the newest ones read.")).toBeInTheDocument();
    await pick("Status", "in_file");
    await waitFor(() => expect(listed()).toEqual(["e/in-file", "f/kept"]));
  });
});

// "Verified by another person" is the search's filter. With nothing typed the page shows no
// row and judges none itself: a listed row names no writer's actor.
describe("Memories list under Verified by another person", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockResolvedValue({ entries: ROWS, total: 1234, today: 2, truncated: false });
    useStore.setState({
      authed: true,
      whoami: owner,
      myNamespaces: [row],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
    // The page keeps an Undecided Status in the address (`stage`): the next case starts clean.
    history.replaceState(null, "", "/");
  });

  it("with no query the choice asks for a search and shows no row", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    expect(screen.getByRole("navigation", { name: "Memories pages" })).toBeInTheDocument();
    await pick("Status", "reviewed");

    expect(await screen.findByText("Search to see the memories another person verified")).toBeInTheDocument();
    expect(screen.getByText("This filter is applied by the search.")).toBeInTheDocument();
    // Not even the row a person verified: the page cannot tell its verifier from its writer.
    expect(shown()).toEqual([]);
    // No pager, no count and nothing to select.
    expect(screen.queryByRole("navigation", { name: "Memories pages" })).toBeNull();
    expect(toolbar()).not.toHaveTextContent(/match|of 1,234/);
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent("Verified by another person");
    // Clear filters goes back to the live list.
    await userEvent.click(within(toolbar()).getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(shown()).toEqual(ROWS.map((r) => r.memory_key)));
  });

  it("the state that asks for a search passes axe", async () => {
    const { container } = render(<Recent />);
    await screen.findByText("d/plain");
    await pick("Status", "reviewed");
    await screen.findByText("Search to see the memories another person verified");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("the choice reads the list as live and sends no new field", async () => {
    render(<Recent />);
    await screen.findByText("d/plain");
    const before = vi.mocked(listMemories).mock.calls.length;
    await pick("Status", "reviewed");
    await screen.findByText("Search to see the memories another person verified");

    // The choice starts no filtered read: no read of the newest 1,000, and no status flag.
    for (const [, limit, opts] of vi.mocked(listMemories).mock.calls.slice(before)) {
      expect(limit).not.toBe(1000);
      expect(opts?.pinnedOnly ?? false).toBe(false);
      expect(opts?.conflictedOnly ?? false).toBe(false);
      expect(JSON.stringify(opts ?? {})).not.toMatch(/review/i);
    }
  });
});
