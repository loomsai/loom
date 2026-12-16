import { cleanup, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";
import { must } from "../test/must";

// The list already carries each row's status. The conflict badge still needs a known role.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
import { conflictKeys, listMemories, listMine } from "../api";

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const viewer: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["reporter-public"],
};

function seed(whoami: WhoAmI, mine: MyNamespaceEntry[] | null) {
  useStore.setState({
    authed: true,
    whoami,
    myNamespaces: mine,
    identity: { org: "dev", namespace: "reporter-public", agent: "loom-ui" },
    view: "memories",
  });
}

describe("Recent conflict badges", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    const entry = {
      memory_key: "note",
      status: "conflicted",
      tags: [],
      agent: "a",
      memory_type: "fact",
      value: "text",
    };
    vi.mocked(listMemories).mockResolvedValue({ entries: [entry as never], total: 1, today: 0, truncated: false });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("a viewer with an empty list_mine (unknown role) never calls conflicts.list", async () => {
    seed(viewer, []);
    render(<Recent />);
    await screen.findByText("note");
    expect(screen.queryByText("Conflicted")).toBeNull();
    expect(conflictKeys).not.toHaveBeenCalled();
    expect(screen.queryByText(/Couldn't load/)).not.toBeInTheDocument();
  });

  it("a viewer whose list_mine throws (unknown role) never calls conflicts.list", async () => {
    vi.mocked(listMine).mockRejectedValue(new Error("403"));
    seed(viewer, null);
    render(<Recent />);
    await screen.findByText("note");
    expect(screen.queryByText("Conflicted")).toBeNull();
    await waitFor(() => expect(listMine).toHaveBeenCalled());
    await Promise.resolve();
    expect(conflictKeys).not.toHaveBeenCalled();
  });

  it("a viewer with a jwt row sees the conflict badge from the list", async () => {
    seed(viewer, [row("reporter-public", "jwt")]);
    render(<Recent />);
    await screen.findByText("Conflicted");
    expect(conflictKeys).not.toHaveBeenCalled();
  });

  it("an admin claim sees the badge even when list_mine failed", async () => {
    vi.mocked(listMine).mockRejectedValue(new Error("403"));
    seed({ ...viewer, roles: ["ADMIN"] }, null);
    render(<Recent />);
    await screen.findByText("Conflicted");
    expect(conflictKeys).not.toHaveBeenCalled();
  });
});

// The 8 s refresh sends the namespace version the last full answer carried; an
// `unchanged` answer keeps that version for the next tick and repaints nothing.
describe("Recent change-driven refresh", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("moves the pager's total with the toolbar's when a refresh brings a new count", async () => {
    const rows = Array.from(
      { length: 50 },
      (_, i) => ({ memory_key: `k${i}`, value: `v${i}`, tags: [], agent: "a", memory_type: "fact" }) as never,
    );
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: rows, truncated: false, total: 1234, today: 0, namespace_version: "7" })
      .mockResolvedValue({ entries: rows, truncated: false, total: 1235, today: 0, namespace_version: "8" });
    seed({ ...viewer, roles: ["ADMIN"] }, null);
    render(<Recent />);
    const pager = await screen.findByRole("navigation", { name: "Memories pages" });
    expect(pager).toHaveTextContent("of 1,234");
    expect(screen.getByLabelText("Search and filters")).toHaveTextContent("1–50 of 1,234");
    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(pager).toHaveTextContent("of 1,235"));
    expect(screen.getByLabelText("Search and filters")).toHaveTextContent("1–50 of 1,235");
  });

  it("adds a second session's memory with the same key on refresh", async () => {
    const entry = (session_id: string) =>
      ({
        memory_key: "note",
        value: session_id,
        tags: [],
        agent: "a",
        user_id: "u1",
        session_id,
        memory_type: "fact",
      }) as never;
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [entry("s1")], truncated: false, total: 1, today: 0, namespace_version: "1" })
      .mockResolvedValue({
        entries: [entry("s2"), entry("s1")],
        truncated: false,
        total: 2,
        today: 0,
        namespace_version: "2",
      });
    seed(viewer, []);
    render(<Recent />);
    await screen.findByText("s1");
    await vi.advanceTimersByTimeAsync(8000);
    await screen.findByText("s2");
    expect(screen.getByText("s1")).toBeInTheDocument();
    expect(screen.getByLabelText("Search and filters")).toHaveTextContent("1–2 of 2");
  });

  it("drops a new row's 4 s highlight timer when the list unmounts", async () => {
    const entry = (k: string) => ({ memory_key: k, value: k, tags: [], agent: "a", memory_type: "fact" }) as never;
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [entry("k0")], truncated: false, total: 1, today: 0, namespace_version: "1" })
      .mockResolvedValue({
        entries: [entry("k1"), entry("k0")],
        truncated: false,
        total: 2,
        today: 0,
        namespace_version: "2",
      });
    seed({ ...viewer, roles: ["ADMIN"] }, null);
    const { unmount } = render(<Recent />);
    await screen.findByRole("button", { name: "k0" });
    await vi.advanceTimersByTimeAsync(8000);
    await screen.findByRole("button", { name: "k1" });
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("a highlight timer that fires takes its abort listener with it", async () => {
    const entry = (k: string) => ({ memory_key: k, value: k, tags: [], agent: "a", memory_type: "fact" }) as never;
    const keys = ["k0"];
    vi.mocked(listMemories).mockImplementation(async () => {
      const entries = keys.map(entry);
      return { entries, truncated: false, total: entries.length, today: 0, namespace_version: String(keys.length) };
    });
    // The abort listeners on the list's signal that are still attached.
    const attached = new Set<unknown>();
    const add = AbortSignal.prototype.addEventListener;
    const remove = AbortSignal.prototype.removeEventListener;
    const onAdd = vi.spyOn(AbortSignal.prototype, "addEventListener").mockImplementation(function (
      this: AbortSignal,
      ...a
    ) {
      if (a[0] === "abort") attached.add(a[1]);
      return add.apply(this, a);
    });
    const onRemove = vi.spyOn(AbortSignal.prototype, "removeEventListener").mockImplementation(function (
      this: AbortSignal,
      ...a
    ) {
      if (a[0] === "abort") attached.delete(a[1]);
      return remove.apply(this, a);
    });
    // Restored even when an assertion fails, so no later test runs on the spies.
    try {
      seed({ ...viewer, roles: ["ADMIN"] }, null);
      render(<Recent />);
      await screen.findByRole("button", { name: "k0" });
      const before = attached.size;
      // Three refreshes, each with a new row, each row's highlight cleared 4 s later.
      for (const k of ["k1", "k2", "k3"]) {
        keys.unshift(k);
        await vi.advanceTimersByTimeAsync(8000);
        await screen.findByRole("button", { name: k });
      }
      await vi.advanceTimersByTimeAsync(4000);
      expect(attached.size).toBe(before);
    } finally {
      onAdd.mockRestore();
      onRemove.mockRestore();
    }
  });

  it("polls with known_version and holds it across an unchanged answer", async () => {
    vi.mocked(listMemories)
      .mockResolvedValueOnce({ entries: [], truncated: false, total: 0, today: 0, namespace_version: "7" })
      .mockResolvedValueOnce({
        entries: [],
        truncated: false,
        total: 0,
        today: 0,
        namespace_version: "7",
        unchanged: true,
      })
      .mockResolvedValueOnce({ entries: [], truncated: false, total: 0, today: 0, namespace_version: "9" })
      .mockResolvedValue({
        entries: [],
        truncated: false,
        total: 0,
        today: 0,
        namespace_version: "9",
        unchanged: true,
      });
    seed({ ...viewer, roles: ["ADMIN"] }, null);
    render(<Recent />);
    await waitFor(() => expect(listMemories).toHaveBeenCalledTimes(1));
    const optsOf = (n: number) => must(vi.mocked(listMemories).mock.calls[n][2], `memory.list call ${n} opts`);
    expect(optsOf(0).known_version).toBeUndefined(); // the first load asks for everything

    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(listMemories).toHaveBeenCalledTimes(2));
    expect(optsOf(1).known_version).toBe("7"); // sends the version it has

    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(listMemories).toHaveBeenCalledTimes(3));
    expect(optsOf(2).known_version).toBe("7"); // unchanged did not move it

    await vi.advanceTimersByTimeAsync(8000);
    await waitFor(() => expect(listMemories).toHaveBeenCalledTimes(4));
    expect(optsOf(3).known_version).toBe("9"); // a full answer did
  });
});
