import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { ApiError } from "../lib/errors";
import { MemoryInspector } from "./MemoryInspector";
import { toast } from "./Toast";

// "Apply everywhere" makes a memory kept for one session, branch or person apply everywhere,
// by its id and the hash the drawer read; the toast's Undo gives the scope back.

const SCOPED: MemoryDetail = {
  found: true,
  memory_id: "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
  value: "use port 8081 for now",
  memory_type: "semantic",
  confidence: 0.8,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: ["scope:branch", "branch:feat/x", "repo:0123456789"],
  fact_scope: "branch",
  fact_branch: "feat/x",
  content_sha256: "ab".repeat(32),
  status: "active",
  agent: "claude-code",
};
const APPLIED = {
  applied: true,
  reason: "" as const,
  memory_id: SCOPED.memory_id ?? "",
  memory_key: "port_now",
  scope_before: "branch",
  scope_after: "everywhere",
  content_sha256: "cd".repeat(32),
};

vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => SCOPED),
    applyEverywhere: vi.fn(async () => APPLIED),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { applyEverywhere, getMemory } from "../api";

const member: MyNamespaceEntry = {
  namespace: "team",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };

async function open() {
  render(<MemoryInspector identity={identity} memoryKey="port_now" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText("use port 8081 for now");
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
}

describe("MemoryInspector apply everywhere", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(SCOPED);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "port_now",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("applies the row it read by id and hash, and its toast's Undo restores the scope", async () => {
    await open();
    expect(screen.getByText("branch feat/x only")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("menuitem", { name: "Apply everywhere" }));
    await waitFor(() => expect(applyEverywhere).toHaveBeenCalledTimes(1));
    expect(vi.mocked(applyEverywhere).mock.calls[0]).toEqual([
      "dev",
      SCOPED.memory_id,
      { undo: false, ifMatchSha256: SCOPED.content_sha256 },
    ]);
    const [said, kind, opts] = vi.mocked(toast).mock.calls[0];
    expect([said, kind, opts?.action?.label]).toEqual(["Applies everywhere now.", "ok", "Undo"]);

    vi.mocked(applyEverywhere).mockResolvedValueOnce({ ...APPLIED, scope_before: "everywhere", scope_after: "branch" });
    opts?.action?.run();
    await waitFor(() => expect(applyEverywhere).toHaveBeenCalledTimes(2));
    expect(vi.mocked(applyEverywhere).mock.calls[1]).toEqual(["dev", SCOPED.memory_id, { undo: true }]);
    await waitFor(() => expect(toast).toHaveBeenLastCalledWith("Back to branch feat/x only.", "ok"));
  });

  it("offers no apply for a memory that applies everywhere", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...SCOPED, tags: [], fact_scope: undefined, fact_branch: undefined });
    await open();
    await screen.findByRole("menuitem", { name: "Copy live to namespace…" });
    expect(screen.queryByRole("menuitem", { name: "Apply everywhere" })).toBeNull();
  });

  it.each([
    [new ApiError({ status: 409, code: "PRECONDITION_FAILED" }), "This memory changed since it was read; reload it."],
    [
      new ApiError({ status: 409, code: "PINNED_CONFLICT" }),
      "A pinned memory says otherwise. Edit or unpin it first, then apply everywhere.",
    ],
    [new ApiError({ status: 409, code: "EXPIRED" }), "This memory has expired; nothing was changed."],
    [
      new ApiError({ status: 409, code: "LOCKED", message: "the memory is locked" }),
      "Not changed: the memory is locked",
    ],
    [new ApiError({ status: 404 }), "Apply everywhere is not on this server yet; try again after the upgrade."],
  ])("says why a refused apply changed nothing (%s)", async (refusal, said) => {
    vi.mocked(applyEverywhere).mockRejectedValueOnce(refusal);
    await open();
    await userEvent.click(await screen.findByRole("menuitem", { name: "Apply everywhere" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(said, "error"));
  });
});
