import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import type { MemoryChain } from "../api/chain";
import { ApiError } from "../lib/errors";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { MemoryInspector } from "./MemoryInspector";

// The drawer shows a kind row's kind and status, and the Why section prints its chain when
// it is opened.

const ROW: MemoryDetail = {
  found: true,
  memory_id: "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee",
  value: "the ledger write path is latency-bound",
  memory_type: "hypothesis",
  confidence: 0.9,
  version: 3,
  pinned: false,
  created_at: "2026-12-10T09:00:00Z",
  updated_at: "2026-12-10T09:00:00Z",
  tags: [],
  status: "active",
  agent: "claude-code",
  kind_state: { kind: "hypothesis", status: "refuted", status_by: "exp:latency-run", status_on: "2026-12-14" },
};
const SENTENCE =
  'exp:latency-run (experiment, done) refutes hyp:ledger-latency (hypothesis, refuted): "p99 rose to 80 ms with FINAL" (14 Dec, alice).';
const CHAIN: MemoryChain = {
  seed: "hyp:ledger-latency",
  seed_decision: null,
  nodes: [
    { memory_key: "hyp:ledger-latency", hop: 0, direction: "seed", rows: [] },
    { memory_key: "exp:latency-run", hop: 1, direction: "why", rows: [] },
  ],
  edges: [
    {
      from_key: "exp:latency-run",
      to_key: "hyp:ledger-latency",
      relation: "refutes",
      author: "alice",
      at: "2026-12-14T10:00:00Z",
      sentence: SENTENCE,
    },
  ],
  suggested: [],
  not_shown: 0,
  cut: false,
};

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => ROW),
    restoreMemory: vi.fn(async () => ({ restored: true, from_status: "superseded" })),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
const readChain = vi.hoisted(() => vi.fn());
vi.mock("../api/chain", () => ({ readChain }));
import { getMemory, restoreMemory } from "../api";

const member: MyNamespaceEntry = {
  namespace: "team",
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const person: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };

function open(row: MemoryDetail = ROW) {
  vi.mocked(getMemory).mockResolvedValue(row);
  render(
    <MemoryInspector identity={identity} memoryKey="hyp:ledger-latency" onClose={() => {}} onChanged={() => {}} />,
  );
  return screen.findByText(String(row.value));
}

describe("MemoryInspector kinds", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    sessionStorage.clear();
    readChain.mockResolvedValue(CHAIN);
    useStore.setState({ authed: true, whoami: person, myNamespaces: [member], identity, inspectedSection: undefined });
  });
  afterEach(() => cleanup());

  it("shows a refuted hypothesis's kind, status and label beside its key", async () => {
    await open();
    expect(screen.getByText("hypothesis · refuted")).toBeVisible();
    expect(screen.getByText("(refuted by exp:latency-run, 14 Dec)")).toBeVisible();
  });

  it("shows a set-aside row's words in its status, not beside its key", async () => {
    await open({
      ...ROW,
      memory_type: "decision",
      kind_state: {
        kind: "decision",
        status: "decided",
        status_by: "",
        status_on: "",
        set_aside: { reason: "premise", note: "hyp:x", on: "2026-12-15" },
      },
    });
    expect(screen.getByText("decision · decided")).toBeVisible();
    expect(screen.queryByText(/^\(set aside/)).toBeNull();
    expect(screen.getByText("Status").nextElementSibling).toHaveTextContent(
      'Active · set aside: a premise changed, "hyp:x", 15 Dec',
    );
  });

  it("shows no kind badge on a plain fact, nor on a decision that is not set aside", async () => {
    await open({ ...ROW, memory_type: "semantic", kind_state: undefined });
    expect(screen.queryByText(/ · /)).toBeNull();
    cleanup();
    // The server serves no kind state for a decision that is not set aside: its stage is its status.
    await open({ ...ROW, memory_type: "decision", kind_state: undefined });
    expect(screen.queryByText(/^decision · /)).toBeNull();
    expect(screen.getByText("Status").nextElementSibling).toHaveTextContent(/^Active$/);
  });

  it("opens Why from the keyboard, closed by default, and reads the chain once", async () => {
    await open();
    expect(readChain).not.toHaveBeenCalled();
    const why = screen.getByRole("button", { name: "Why" });
    expect(why).toHaveAttribute("aria-expanded", "false");
    why.focus();
    await userEvent.keyboard("{Enter}");
    expect(why).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText(SENTENCE)).toBeVisible();
    await waitFor(() => expect(readChain).toHaveBeenCalledTimes(1));
    expect(readChain).toHaveBeenCalledWith(
      { org: "dev", namespace: "team", agent: "loom-ui" },
      "hyp:ledger-latency",
      expect.objectContaining({ direction: "why", depth: 3 }),
    );
  });

  it("reads the chain again after a row with no live row is restored in place", async () => {
    useStore.setState({ myNamespaces: [{ ...member, role: "writer" }] });
    // A row retired into another key: its own key serves no row, so the op answers 404.
    readChain.mockRejectedValueOnce(new ApiError({ status: 404, code: "NOT_FOUND", message: "no live row" }));
    await open({ ...ROW, status: "superseded" });
    await userEvent.click(screen.getByRole("button", { name: "Why" }));
    const none = "This memory has no live row, so it has no chain.";
    expect(await screen.findByText(none)).toBeVisible();

    vi.mocked(getMemory).mockResolvedValue(ROW);
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(restoreMemory).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(SENTENCE)).toBeVisible();
    expect(readChain).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(none)).toBeNull();
  });
});
