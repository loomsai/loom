import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MemoryListResponse, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// The four "Applies to" statuses are asked of the server (`applies`); a replica a release
// behind names `applies` in `ignored_args` and lists every row, so the page keeps the rows
// whose scope tags match, and says that ended needs a newer server.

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
  agent: "claude-code",
  user_id: "-",
  session_id: "s1",
  value: `value of ${memory_key}`,
  ...over,
});

const everywhere = entry("a/everywhere");
const session = entry("b/session", { tags: ["scope:session"], fact_scope: "session" });
const branch = entry("c/branch", {
  tags: ["scope:branch", "branch:feat/x", "repo:0123456789"],
  fact_scope: "branch",
  fact_branch: "feat/x",
});
const person = entry("d/person", {
  user_id: "u1",
  tags: ["scope:person"],
  fact_scope: "person",
  fact_scope_label: "(applies to you)",
});
const ended = entry("e/ended", { tags: ["scope:session"], fact_scope: "session", fact_scope_ended: true });
const MIXED = [everywhere, session, branch, person];
// The same rows from a replica a release behind: tags only.
const OLDER = MIXED.map(({ fact_scope: _s, fact_branch: _b, fact_scope_label: _l, ...row }) => row);
const SCOPED: Record<string, MemoryListEntry> = { session, branch, person, ended };

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(),
    searchMemory: vi.fn(async () => ({ results: [], embedding_model: "fake" })),
    getMemory: vi.fn(),
    storedToken: vi.fn(() => null),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
import { ApiError, listMemories, searchMemory, storedToken } from "../api";

const jwt = (claims: Record<string, unknown>) => `h.${btoa(JSON.stringify(claims))}.s`;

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

const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
const toolbar = () => screen.getByLabelText("Search and filters");
const listed = () => [...MIXED, ended].map((r) => r.memory_key).filter((k) => screen.queryByText(k));

async function pick(select: string, value: string) {
  await userEvent.click(within(toolbar()).getByRole("button", { name: select }));
  await waitFor(() => expect(item(value)).not.toBeNull());
  await userEvent.click(item(value) as HTMLElement);
}

describe("Memories Applies-to statuses", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(storedToken).mockReturnValue(null);
    localStorage.clear();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts): Promise<MemoryListResponse> => {
      const only = opts?.applies ? SCOPED[opts.applies] : undefined;
      if (only) return { entries: [only], total: 1, today: 0, truncated: false };
      return { entries: MIXED, total: 4, today: 0, truncated: false };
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
  });

  it("lists and counts memories across users and sessions", async () => {
    render(<Recent />);
    await screen.findByText("d/person");
    expect(listed()).toEqual(MIXED.map((r) => r.memory_key));
    expect(toolbar()).toHaveTextContent("1–4 of 4");
    expect(vi.mocked(listMemories).mock.calls[0]?.[0]).toMatchObject({
      org: "dev",
      namespace: "team",
      user_id: "*",
      session_id: "*",
    });
  });

  it.each([
    [{ read_user_id: "u1" }, "u1"],
    [{ read_scope: "own_user", read_user_id: "u1" }, "u1"],
    [{ sub: "user:u1", iss: "idp" }, undefined],
  ])("lists every session of the pinned user under %j", async (claims, user) => {
    vi.mocked(storedToken).mockReturnValue(jwt(claims));
    render(<Recent />);
    await screen.findByText("d/person");
    const id = vi.mocked(listMemories).mock.calls[0]?.[0];
    expect(id?.user_id).toBe(user);
    expect(id?.session_id).toBe("*");
  });

  it("drops rows when a token for the same subject pins another user", async () => {
    const pinned: WhoAmI = { ...owner, read_scope: "own_user", read_user_pinned: true };
    vi.mocked(storedToken).mockReturnValue(jwt({ read_user_id: "u1" }));
    useStore.setState({ whoami: pinned });
    render(<Recent />);
    await screen.findByText("d/person");
    vi.mocked(listMemories).mockResolvedValue({ entries: [entry("other")], total: 1, today: 1, truncated: false });
    vi.mocked(storedToken).mockReturnValue(jwt({ read_user_id: "u2" }));
    act(() => useStore.setState({ whoami: { ...pinned } }));
    await screen.findByText("other");
    expect(screen.queryByText("d/person")).toBeNull();
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[0].user_id).toBe("u2");
  });

  it("lets the server apply a proxy's user pin", async () => {
    useStore.setState({ whoami: { ...owner, read_scope: "own_user", read_user_pinned: true } });
    render(<Recent />);
    await screen.findByText("d/person");
    const id = vi.mocked(listMemories).mock.calls[0]?.[0];
    expect(id?.user_id).toBeUndefined();
    expect(id?.session_id).toBe("*");
  });

  it("waits for a proxy reader's session and keeps focus on keyboard submit", async () => {
    useStore.setState({ whoami: { ...owner, read_scope: "own_session", read_user_pinned: true } });
    render(<Recent />);
    expect(listMemories).not.toHaveBeenCalled();
    await userEvent.type(screen.getByLabelText("Session id"), "s1{Enter}");
    await screen.findByText("d/person");
    const id = vi.mocked(listMemories).mock.calls[0]?.[0];
    expect(id?.user_id).toBeUndefined();
    expect(id?.session_id).toBe("s1");
    expect(screen.getByLabelText("Session id")).toHaveFocus();
  });

  it("waits for the session a token requires before reading the pinned user's memories", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({ read_scope: "own_session", read_user_id: "u1" }));
    render(<Recent />);
    const input = screen.getByLabelText("Session id");
    await userEvent.type(input, "*");
    expect(screen.getByRole("button", { name: "Show memories" })).toBeDisabled();
    await userEvent.clear(input);
    await userEvent.type(input, "s1");
    expect(listMemories).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Show memories" }));
    await screen.findByText("d/person");
    const scope = { user_id: "u1", session_id: "s1" };
    expect(vi.mocked(listMemories).mock.calls[0]?.[0]).toMatchObject(scope);
    await userEvent.type(screen.getByLabelText("Search memories"), "note");
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    expect(vi.mocked(searchMemory).mock.calls[0]?.[2]).toMatchObject(scope);
    const keyword = vi.mocked(listMemories).mock.calls.find(([, , opts]) => opts?.contains === "note");
    expect(keyword?.[0]).toMatchObject(scope);
  });

  it("asks for a user under an unpinned own_user token", async () => {
    vi.mocked(storedToken).mockReturnValue(jwt({ read_scope: "own_user" }));
    render(<Recent />);
    await userEvent.type(screen.getByLabelText("User id"), "u1");
    expect(listMemories).not.toHaveBeenCalled();
    await userEvent.keyboard("{Enter}");
    await screen.findByText("d/person");
    expect(screen.getByLabelText("User id")).toHaveFocus();
    expect(vi.mocked(listMemories).mock.calls[0]?.[0]).toMatchObject({ user_id: "u1", session_id: "*" });
  });

  it.each([
    ["session_only", "session", "Applies to: session-only", "b/session", "session only"],
    ["branch_only", "branch", "Applies to: branch-only", "c/branch", "branch feat/x only"],
    ["person_only", "person", "Applies to: one person", "d/person", "applies to you"],
    ["scope_ended", "ended", "Applies to: ended", "e/ended", "session ended"],
  ])("asks the server for %s and badges the row", async (status, applies, label, key, badge) => {
    render(<Recent />);
    await screen.findByText("a/everywhere");
    await pick("Status", status);
    await waitFor(() => expect(listed()).toEqual([key]));
    const [id, , opts] = vi.mocked(listMemories).mock.calls.at(-1) ?? [];
    expect(id).toMatchObject({ user_id: "*", session_id: "*" });
    expect(toolbar()).toHaveTextContent("1 match");
    expect(opts).toMatchObject({ applies });
    // Named, the scope fields would 422 on a replica a release behind: they come with every entry.
    expect(opts?.fields).not.toContain("fact_scope");
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent(label);
    expect(screen.getByText(badge)).toBeInTheDocument();
  });

  it("keeps the matching rows by their tags when the server does not know applies", async () => {
    vi.mocked(listMemories).mockResolvedValue({
      entries: OLDER,
      total: 4,
      today: 0,
      truncated: true,
      ignored_args: ["applies"],
    });
    render(<Recent />);
    await screen.findByText("a/everywhere");
    await pick("Status", "branch_only");
    await waitFor(() => expect(listed()).toEqual(["c/branch"]));
    expect(
      screen.getByText("Showing the memories kept for one branch among the newest ones read."),
    ).toBeInTheDocument();
    await pick("Status", "session_only");
    await waitFor(() => expect(listed()).toEqual(["b/session"]));
    await pick("Status", "person_only");
    await waitFor(() => expect(listed()).toEqual(["d/person"]));
    // Which rows ended only a newer server can tell.
    await pick("Status", "scope_ended");
    expect(await screen.findByText("Ended memories need a newer server")).toBeInTheDocument();
    expect(listed()).toEqual([]);
    expect(screen.queryByText(/No memories match/)).not.toBeInTheDocument();
  });

  it("says ended needs a newer server when the server refuses the value", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts): Promise<MemoryListResponse> => {
      if (opts?.applies === "ended") throw new ApiError({ status: 422, message: "applies: Input should be 'session'" });
      return { entries: MIXED, total: 4, today: 0, truncated: false };
    });
    render(<Recent />);
    await screen.findByText("a/everywhere");
    await pick("Status", "scope_ended");
    expect(await screen.findByText("Ended memories need a newer server")).toBeInTheDocument();
    expect(screen.queryByText(/Couldn't load/)).not.toBeInTheDocument();
  });
});
