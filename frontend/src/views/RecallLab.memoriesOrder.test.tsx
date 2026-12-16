import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, SearchHit, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { listMemories, searchMemory } from "../api";
import { RecallLab } from "./RecallLab";
import { Recent } from "./Recent";

// Recall Lab explains the list the Memories page shows for a query: the same rows in the
// same order — keyword matches newest first, then the ranked hits they do not hold.

const entry = (memory_key: string): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "claude-desktop",
  user_id: "-",
  session_id: "-",
  value: `value of ${memory_key}`,
  version_text: "v1",
});

const hit = (memory_key: string, rank_score: number): SearchHit => ({
  memory_key,
  memory_type: "semantic",
  content_excerpt: `value of ${memory_key}`,
  distance: 0.4,
  similarity: 0.6,
  rank_score,
  confidence: 1,
  agent: "claude-desktop",
  user_id: "-",
  session_id: "-",
  score_components: { semantic: 0.6 },
  version_text: "v1",
});

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(async (_id: unknown, _limit?: number, opts?: { contains?: string }) =>
      opts?.contains
        ? {
            entries: [{ ...entry("newer_azure"), session_id: "s1" }, entry("older_azure")],
            total: 2,
            today: 0,
            truncated: false,
            namespace_version: "1",
          }
        : {
            entries: [entry("newer_azure"), entry("older_azure"), entry("blob_storage")],
            total: 3,
            today: 0,
            truncated: false,
          },
    ),
    searchMemory: vi.fn(async () => ({
      results: [hit("older_azure", 0.9), hit("blob_storage", 0.7)],
      embedding_model: "m",
    })),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    listConflicts: vi.fn(async () => ({ rows: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    listSearchTraceLog: vi.fn(async () => ({ rows: [] })),
    isAuthDisabled: () => false,
  };
});

const admin: WhoAmI = {
  authenticated: true,
  subject: "a@example.com",
  org: "dev",
  roles: ["ADMIN"],
  namespaces: ["alice"],
};

const shownKeys = () => screen.getAllByText(/^(newer_azure|older_azure|blob_storage)$/).map((el) => el.textContent);

describe("Recall Lab and the Memories list", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [
        {
          namespace: "alice",
          role: "admin",
          status: "active",
          visibility: "private",
          description: "",
          joined_at: null,
          is_new: false,
        },
      ],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      recallRunFilter: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("show the same rows in the same order for one query", async () => {
    useStore.setState({ view: "memories" });
    render(<Recent />);
    await screen.findByText("blob_storage");
    await userEvent.type(screen.getByLabelText("Search memories"), "Azure");
    await waitFor(() => expect(shownKeys()).toEqual(["newer_azure", "older_azure", "blob_storage"]));
    const memories = shownKeys();
    await waitFor(() =>
      expect(vi.mocked(listMemories).mock.calls.some(([, , opts]) => opts?.contains === "Azure")).toBe(true),
    );
    const request = vi.mocked(listMemories).mock.calls.find(([, , opts]) => opts?.contains)?.[0];
    expect(request).toMatchObject({ user_id: "*", session_id: "*" });
    vi.mocked(listMemories).mockClear();
    cleanup();

    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(shownKeys()).toEqual(memories));
    expect(vi.mocked(listMemories).mock.calls[0]?.[0]).toEqual(request);
    // The keyword rows say why they lead; the ranked one says what ranked it.
    expect(screen.getAllByText("keyword match")).toHaveLength(2);
    expect(screen.getAllByText("semantic +0.60")).toHaveLength(2);
  });

  it("keeps both reads in the session a proxy token requires", async () => {
    useStore.setState({ view: "recall", whoami: { ...admin, read_scope: "own_session", read_user_pinned: true } });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Session id"), "s1{Enter}");
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(listMemories).toHaveBeenCalled());
    const keyword = vi.mocked(listMemories).mock.calls[0]?.[0];
    const ranked = vi.mocked(searchMemory).mock.calls[0]?.[2];
    expect(keyword?.session_id).toBe("s1");
    expect(keyword?.user_id).toBeUndefined();
    expect(ranked?.session_id).toBe("s1");
    expect(ranked?.user_id).toBeUndefined();
  });

  it("shows one row for a memory the keyword read and a legacy ranked hit both hold", async () => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s" };
    const page = { entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(listMemories).mockResolvedValueOnce(page); // the lookup finds the same row
    // A legacy hit names its agent but not the user or session.
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await screen.findByText("keyword match");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(1));
    // The merged row keeps the ranked hit's score.
    await waitFor(() => expect(screen.getByText("0.900")).toBeTruthy());
  });

  it("keeps a legacy hit with its own text when the keyword row shows another revision", async () => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s", version_text: "v2" };
    held.value = "Azure cache uses provider B";
    const page = { entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [
        {
          ...hit("older_azure", 0.9),
          content_excerpt: "Azure cache uses provider A",
          version_text: "v1",
          user_id: undefined,
          session_id: undefined,
        },
      ],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await screen.findByText("Azure cache uses provider B");
    await waitFor(() => expect(screen.getByText("Azure cache uses provider A")).toBeTruthy());
    expect(screen.getAllByText("older_azure")).toHaveLength(2);
    expect(screen.getAllByText("0.900")).toHaveLength(1); // the score stays on the ranked hit's own row
  });

  it.each([
    ["the keyword row", { version_text: undefined }, {}],
    ["the hit", {}, { version_text: undefined }],
    ["both", { version_text: undefined }, { version_text: undefined }],
  ])("does not merge a legacy hit when the revision is missing on %s", async (_n, mine, theirs) => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s", ...mine };
    const page = { entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    // A hit with no revision is never looked up.
    if (!("version_text" in theirs)) vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined, ...theirs }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(2));
  });

  it("does not merge a named-writer hit that holds another revision", async () => {
    const held = { ...entry("older_azure"), version_text: "v2" };
    held.value = "Azure cache uses provider B";
    vi.mocked(listMemories).mockResolvedValueOnce({
      entries: [held],
      total: 1,
      today: 0,
      truncated: false,
      namespace_version: "1",
    });
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), content_excerpt: "Azure cache uses provider A", version_text: "v1" }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await screen.findByText("Azure cache uses provider B");
    expect(screen.getByText("Azure cache uses provider A")).toBeTruthy();
    const keys = screen.getAllByRole("button", { name: "older_azure" }) as HTMLButtonElement[];
    expect(keys).toHaveLength(2);
    // Only the keyword row at revision 2 opens the inspector; the older ranked row is preview-only.
    expect(keys.map((b) => b.disabled)).toEqual([false, true]);
  });

  it("keeps a legacy hit that another writer's row of the same key holds", async () => {
    const held = { ...entry("older_azure"), user_id: "u", session_id: "s" };
    const other = { ...entry("older_azure"), user_id: "v", session_id: "t" };
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [held], total: 1, today: 0, truncated: false, namespace_version: "1" })
      .mockResolvedValueOnce({ entries: [other], total: 1, today: 0, truncated: false, namespace_version: "1" });
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(2));
  });

  it("keeps a legacy hit as a preview when several keyword rows share its key", async () => {
    const rows = ["s1", "s2"].map((session_id) => ({ ...entry("older_azure"), user_id: "u", session_id }));
    vi.mocked(listMemories).mockResolvedValueOnce({
      entries: rows,
      total: 2,
      today: 0,
      truncated: false,
      namespace_version: "1",
    });
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(3));
    // the lookup finds two rows at the hit's revision and names no writer
    await waitFor(() => expect(vi.mocked(listMemories)).toHaveBeenCalledTimes(2));
  });

  it("merges a legacy hit into the one keyword row that holds its revision when the key has several", async () => {
    const rows = [
      { ...entry("older_azure"), user_id: "u", session_id: "s1", version_text: "v1" },
      { ...entry("older_azure"), user_id: "u", session_id: "s2", version_text: "v2" },
    ];
    const page = { entries: rows, total: 2, today: 0, truncated: false, namespace_version: "1" };
    vi.mocked(listMemories).mockResolvedValueOnce(page);
    vi.mocked(listMemories).mockResolvedValueOnce(page); // the lookup reads both rows
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("older_azure", 0.9), version_text: "v2", user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(screen.getAllByText("older_azure")).toHaveLength(2));
    expect(screen.getAllByText("0.900")).toHaveLength(1);
  });

  it("draws the rows while a writer lookup hangs", async () => {
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [], total: 0, today: 0, truncated: false, namespace_version: "1" })
      .mockReturnValueOnce(new Promise(() => {}));
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [{ ...hit("solo_azure", 0.9), user_id: undefined, session_id: undefined }],
      embedding_model: "m",
    });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    expect(await screen.findByText("solo_azure")).toBeTruthy();
  });

  it("shows a high keyword match as sensitive, not as an empty row", async () => {
    vi.mocked(listMemories).mockResolvedValueOnce({
      entries: [{ ...entry("vault_azure"), value: null, value_truncated: true, sensitivity: "high" }],
      total: 1,
      today: 0,
      truncated: false,
    });
    vi.mocked(searchMemory).mockResolvedValueOnce({ results: [], embedding_model: "m" });
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    expect(await screen.findByText("Sensitive: open it to read")).toBeTruthy();
  });

  it("keep the keyword rows when the ranked search fails", async () => {
    vi.mocked(searchMemory).mockRejectedValueOnce(new Error("search down"));
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    await userEvent.type(screen.getByLabelText("Recall query"), "Azure");
    await waitFor(() => expect(shownKeys()).toEqual(["newer_azure", "older_azure"]));
    expect(screen.getByText(/Ranked search failed .*; showing the keyword matches only\./)).toBeInTheDocument();
  });

  it("send the text the Memories list sends: whitespace collapsed, tag: and agent: left out", async () => {
    useStore.setState({ view: "recall" });
    render(<RecallLab />);
    fireEvent.change(screen.getByLabelText("Recall query"), {
      target: { value: "  tag:prod  Azure\tblob  agent:ci " },
    });
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    expect(vi.mocked(searchMemory).mock.calls.at(-1)?.[1]).toBe("Azure blob");
    const contains = vi
      .mocked(listMemories)
      .mock.calls.map((c) => (c[2] as { contains?: string } | undefined)?.contains);
    expect(contains).toContain("Azure blob");
  });
});
