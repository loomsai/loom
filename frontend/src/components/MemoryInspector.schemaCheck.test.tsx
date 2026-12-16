// "Schema check" in the memory drawer: offered for a memory the whole namespace shares,
// read only when a person opens it, for that memory under its own agent.
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MemoryDetail, type MyNamespaceEntry, type WhoAmI } from "../api";
import { getSchemaCheck } from "../api/schemaChecks";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { MemoryInspector } from "./MemoryInspector";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../api/schemaChecks", () => ({ getSchemaCheck: vi.fn(), runSchemaCheck: vi.fn() }));

const SHA = "d".repeat(64);
const memory = (over: Partial<MemoryDetail> = {}) =>
  ({
    found: true,
    memory_key: "recipes/revenue",
    value: "revenue by month",
    memory_type: "semantic",
    pinned: false,
    tags: [],
    agent: "analyst",
    created_at: "2026-03-01T10:00:00Z",
    updated_at: "2026-03-01T10:00:00Z",
    version: 7,
    version_text: "7",
    content_sha256: SHA,
    ...over,
  }) as MemoryDetail;

const viewer: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["ns"],
};
const member: MyNamespaceEntry = {
  namespace: "ns",
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const identity = { org: "dev", namespace: "ns", agent: "loom-ui" };

async function open() {
  render(<MemoryInspector identity={identity} memoryKey="recipes/revenue" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText("revenue by month");
}

const heading = () => screen.queryByRole("button", { name: "Schema check" });

describe("Schema check in the memory drawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    invalidateShared();
    sessionStorage.clear();
    vi.mocked(getMemory).mockResolvedValue(memory());
    vi.mocked(getSchemaCheck).mockResolvedValue({ found: false, item: null, results: [], next_before: null });
    useStore.setState({ authed: true, whoami: viewer, myNamespaces: [member], identity });
  });
  afterEach(() => cleanup());

  // Fails when the check is read under the dashboard's agent, or in another namespace.
  it("a shared memory offers Schema check and reads when it is opened", async () => {
    await open();
    expect(heading()).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(heading() as HTMLElement);
    expect(await screen.findByText("No schema check is attached.")).toBeVisible();
    expect(getSchemaCheck).toHaveBeenCalledTimes(1);
    expect(getSchemaCheck).toHaveBeenCalledWith(
      { org: "dev", namespace: "ns" },
      { kind: "memory", key: "recipes/revenue", agent: "analyst" },
      { signal: expect.any(AbortSignal) },
    );
  });

  // Fails when a memory the server finds no check for is offered one.
  it("one user's memory and a sensitive memory offer none", async () => {
    for (const row of [memory({ user_id: "u-1" }), memory({ session_id: "s-1" }), memory({ sensitivity: "high" })]) {
      vi.mocked(getMemory).mockResolvedValue(row);
      await open();
      expect(heading()).toBeNull();
      cleanup();
    }
    vi.mocked(getMemory).mockResolvedValue(memory({ user_id: "-", session_id: "-", sensitivity: "medium" }));
    await open();
    expect(heading()).toBeInTheDocument();
  });

  // Fails when the section reads before a person opens it.
  it("opening the drawer reads no check", async () => {
    await open();
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(1));
    expect(heading()).toBeInTheDocument();
    expect(getSchemaCheck).not.toHaveBeenCalled();
  });
});
