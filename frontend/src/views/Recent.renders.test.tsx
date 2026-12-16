import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// The cards are memoised: a keystroke in the search box renders the page, not every card
// under it. A card renders its AgentBadge each time it renders, so the badge counts them.

const renders = { count: 0 };
vi.mock("../components/AgentBadge", () => ({
  AgentBadge: ({ agent }: { agent: string }) => {
    renders.count += 1;
    return <span>{agent}</span>;
  },
}));

const entry = (memory_key: string): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  version_text: "1",
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: ["alerts"],
  agent: "claude-desktop",
  user_id: "user",
  session_id: "one",
  value: `value of ${memory_key}`,
});

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    // The keyword half holds tea_pref; the ranked half ranks coffee_pref.
    listMemories: vi.fn(async (_id: unknown, _limit?: number, opts?: { contains?: string }) =>
      opts?.contains
        ? { entries: [entry("tea_pref")], total: 1, today: 1, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    ),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
    searchMemory: vi.fn(async () => ({
      results: [
        {
          agent: "claude-desktop",
          user_id: "user",
          session_id: "one",
          version: 1,
          version_text: "1",
          memory_key: "coffee_pref",
          memory_type: "semantic",
          content_excerpt: "prefers oat milk in coffee",
          distance: 0.3,
          similarity: 0.7,
          rank_score: 0.8,
          confidence: 0.9,
          explanation: "similarity=0.70",
          score_components: { rank_score: 0.8, semantic: 0.7 },
        },
      ],
      embedding_model: "fake",
    })),
  };
});

const row: MyNamespaceEntry = {
  namespace: "alice",
  role: "admin",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const admin: WhoAmI = { authenticated: true, subject: "a@example.com", org: "dev", roles: ["ADMIN"], namespaces: [] };

describe("Recent card renders", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    renders.count = 0;
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("a keystroke while results show renders no card again", async () => {
    render(<Recent />);
    await screen.findByText("coffee_pref");
    const box = screen.getByLabelText("Search memories");
    fireEvent.change(box, { target: { value: "milk" } });
    // Both rows show a "Why this result": the keyword row and the ranked one.
    await waitFor(() => expect(screen.getAllByRole("button", { name: "Why this result" })).toHaveLength(2));
    renders.count = 0;
    // The next search waits out its debounce; until then the results on screen stand.
    act(() => {
      fireEvent.change(box, { target: { value: "milky" } });
    });
    expect(renders.count).toBe(0);
  });

  it("typing an agent filter a key at a time renders no card again", async () => {
    render(<Recent />);
    await screen.findByText("coffee_pref");
    const box = screen.getByLabelText("Search memories");
    fireEvent.change(box, { target: { value: "milk" } });
    await waitFor(() => expect(screen.getAllByRole("button", { name: "Why this result" })).toHaveLength(2));
    renders.count = 0;
    // The cards stay on screen until the typed filter is read: a list that unmounted them
    // would render no card either.
    act(() => {
      fireEvent.change(box, { target: { value: "milk agent:c" } });
    });
    expect(screen.getByText("coffee_pref")).toBeInTheDocument();
    act(() => {
      fireEvent.change(box, { target: { value: "milk agent:cl" } });
    });
    expect(screen.getByText("coffee_pref")).toBeInTheDocument();
    expect(renders.count).toBe(0);
  });
});

// The header's bulk expire follows the page's rule for a control a role cannot use: it
// stays in view with why. Fails when the button is hidden from a viewer, or left pressable.
describe("Expire by filter on the Memories page", () => {
  const signIn = (role: MyNamespaceEntry["role"]) =>
    useStore.setState({
      authed: true,
      whoami: { ...admin, roles: ["USER"] },
      myNamespaces: [{ ...row, role }],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("a viewer finds Expire by filter unavailable with its reason", async () => {
    signIn("viewer");
    render(<Recent />);
    await screen.findByText("coffee_pref");
    const expire = screen.getByRole("button", { name: "Expire by filter" });
    expect(expire).toHaveAttribute("aria-disabled", "true");
    expect(expire).toHaveAccessibleDescription(/^Needs writer on alice/);
    fireEvent.click(expire);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("a writer opens the dialog on the only agent the page has seen", async () => {
    signIn("writer");
    render(<Recent />);
    await screen.findByText("coffee_pref");
    const expire = screen.getByRole("button", { name: "Expire by filter" });
    expect(expire).not.toHaveAttribute("aria-disabled");
    fireEvent.click(expire);
    const dialog = await screen.findByRole("dialog", { name: "Expire by filter" }, { timeout: 5000 });
    expect(within(dialog).getByLabelText("Agent")).toHaveValue("claude-desktop");
  });

  // Fails when a preview made in one namespace stays on offer, with its write, in another.
  it("another namespace closes the dialog", async () => {
    signIn("writer");
    const both = [
      { ...row, role: "writer" as const },
      { ...row, namespace: "bob", role: "writer" as const },
    ];
    useStore.setState({ myNamespaces: both });
    render(<Recent />);
    await screen.findByText("coffee_pref");
    fireEvent.click(screen.getByRole("button", { name: "Expire by filter" }));
    await screen.findByRole("dialog", { name: "Expire by filter" }, { timeout: 5000 });
    // Back or Forward moves the page to another namespace under the open dialog.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "bob", agent: "loom-ui" } }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Expire by filter" })).not.toHaveAttribute("aria-disabled");
  });
});

// The selection bar's Change, Expire and Delete open the review of the ticked rows.
describe("The selection's review on the Memories page", () => {
  const fetchMock = vi.fn(async (_path: string) => Response.json({}));
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.stubGlobal("fetch", fetchMock);
    useStore.setState({
      authed: true,
      whoami: { ...admin, roles: ["USER"] },
      myNamespaces: [{ ...row, role: "writer" }],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });
  const toolbar = () => screen.getByLabelText("Search and filters");
  const tick = async (key: string) => {
    render(<Recent />);
    await screen.findByText(key);
    fireEvent.click(screen.getByRole("checkbox", { name: `Select ${key}` }));
  };

  // Fails when the selection bar deletes the ticked rows itself, one call a row.
  it("the bulk delete opens the review dialog", async () => {
    await tick("coffee_pref");
    fireEvent.click(within(toolbar()).getByRole("button", { name: "Delete…" }));
    expect(await screen.findByRole("dialog", { name: "Delete 1 memory" }, { timeout: 5000 })).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([path]) => path.startsWith("/v1/memory.delete"))).toEqual([]);
    expect(toolbar()).toHaveTextContent("1 selected");
  });

  // Fails when a selection can be deleted but not expired, or when either action shows
  // with no row ticked.
  it("expire is offered beside delete for selected rows", async () => {
    render(<Recent />);
    await screen.findByText("coffee_pref");
    expect(within(toolbar()).queryByRole("button", { name: "Expire…" })).toBeNull();
    expect(within(toolbar()).queryByRole("button", { name: "Delete…" })).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select coffee_pref" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Select tea_pref" }));
    const actions = within(toolbar())
      .getAllByRole("button")
      .map((b) => b.textContent)
      .filter((name) => ["Pin", "Expire…", "Delete…"].includes(name ?? ""));
    expect(actions).toEqual(["Pin", "Expire…", "Delete…"]);
    fireEvent.click(within(toolbar()).getByRole("button", { name: "Expire…" }));
    const dialog = await screen.findByRole("dialog", { name: "Expire 2 memories" }, { timeout: 5000 });
    expect(within(dialog).getByText("1 day")).toBeInTheDocument();
  });

  // Fails when a selection cannot be labelled, locked or lowered from the page, when the
  // action shows with no row ticked or out of its place, or when a press sends a call.
  it("Change… sits between Pin and Expire… and opens the review on Label", async () => {
    render(<Recent />);
    await screen.findByText("coffee_pref");
    expect(within(toolbar()).queryByRole("button", { name: "Change…" })).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select coffee_pref" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Select tea_pref" }));
    const names = ["Pin", "Change…", "Expire…", "Delete…"];
    const actions = within(toolbar())
      .getAllByRole("button")
      .map((b) => b.textContent)
      .filter((name) => names.includes(name ?? ""));
    expect(actions).toEqual(names);
    const change = within(toolbar()).getByRole("button", { name: "Change…" });
    expect(change).not.toHaveAttribute("aria-disabled");
    fireEvent.click(change);
    const dialog = await screen.findByRole("dialog", { name: "Label 2 memories" }, { timeout: 5000 });
    expect(within(dialog).getByRole("radio", { name: "Label" })).toBeChecked();
    expect(fetchMock.mock.calls.filter(([path]) => path.startsWith("/v1/memory.apply"))).toEqual([]);
    expect(toolbar()).toHaveTextContent("2 selected");
  });
});
