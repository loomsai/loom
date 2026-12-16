import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { MemoryInspector } from "./MemoryInspector";

// The drawer copies a memory's whole id (a rule Loom could not add names the memory by it),
// and its edit form warns when a repository's instruction file carries the memory: a new
// wording makes the next plan rewrite that line.

const MEMORY_ID = "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee";
const LIVE: MemoryDetail = {
  found: true,
  memory_id: MEMORY_ID,
  value: "use pnpm, not npm",
  memory_type: "decision",
  confidence: 0.9,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: [],
  status: "active",
  agent: "claude-code",
};
const IN_FILE = {
  repo: "repo:0123456789",
  repo_name: "acme/app",
  path: "AGENTS.md",
  commit: "1".repeat(40),
  state: "present" as const,
  current: true,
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
    getMemory: vi.fn(async () => LIVE),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory } from "../api";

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
const WARNING = "This memory is in AGENTS.md of acme/app; editing it makes the next plan rewrite that line.";

function open() {
  render(<MemoryInspector identity={identity} memoryKey="rules/pnpm" onClose={() => {}} onChanged={() => {}} />);
  return screen.findByText("use pnpm, not npm");
}

describe("MemoryInspector id and instruction-file warning", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(LIVE);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "rules/pnpm",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("copies the memory's whole id", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Copy memory id" }));
    expect(writeText).toHaveBeenCalledWith(MEMORY_ID);
  });

  it("warns in the edit form of a memory an instruction file carries", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, instruction_refs: [IN_FILE] });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(await screen.findByText(WARNING)).toBeInTheDocument();
  });

  it("says nothing in the edit form of a memory no file carries, a declined one included", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      ...LIVE,
      instruction_refs: [{ ...IN_FILE, state: "declined", current: false }],
    });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Memory value" })).toBeInTheDocument());
    expect(screen.queryByText(/editing it makes the next plan rewrite/)).toBeNull();
  });
});
