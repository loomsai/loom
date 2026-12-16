import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { type MemoryEvidenceItem, memoryEvidence } from "../api/memoryLifecycle";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";
import type { ReplayThread } from "./ThreadReplayDialog";

// Each evidence turn opens the recorded turn it came from, or its session when the turn is
// gone, or says in one text that the session is not in Conversations for this reader; a
// turn whose capture named no session says nothing of one. When the server could not read
// the links, the list says so instead.

const LIVE: MemoryDetail = {
  found: true,
  memory_id: "m-live",
  session_id: "sess-7",
  value: "run the tests before every push",
  memory_type: "preference",
  confidence: 0.8,
  version: 1,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: [],
  status: "active",
  agent: "claude-code",
};
const NOT_RECORDED =
  "Not in Conversations for you: the session was not recorded, was deleted, or is outside your access.";

const item = (evidence_id: string, content: string, link: Partial<MemoryEvidenceItem>): MemoryEvidenceItem => ({
  evidence_id,
  scope: "cited",
  role: "user",
  observed_at: null,
  content,
  span: "",
  ...link,
});
const ITEMS: MemoryEvidenceItem[] = [
  item("e1", "always run the tests first", { thread_id: "sess-7", msg_id: "u-1", recorded: true }),
  item("e2", "the tests take four minutes", { thread_id: "sess-7", msg_id: "", recorded: true }),
  item("e3", "never push red", { thread_id: "", msg_id: "", recorded: false }),
  // A capture that named no session, and a memory a derived row cites: no `recorded`.
  item("e6", "merge only after review", { thread_id: "", msg_id: "", recorded: null }),
  item("e4", "[ci_rule] push only green", { scope: "derived", role: "memory", recorded: null }),
  // A server that predates turn links sends none of the three fields.
  item("e5", "the suite is flaky on Mondays", {}),
];

const opened: (ReplayThread | null)[] = [];
vi.mock("./ThreadReplayDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./ThreadReplayDialog")>()),
  ThreadReplayDialog: ({ thread }: { thread: ReplayThread | null }) => {
    opened.push(thread);
    return null;
  },
}));
vi.mock("./Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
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
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
vi.mock("../api/memoryLifecycle", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/memoryLifecycle")>()),
  memoryEvidence: vi.fn(async () => ({ found: true, truncated: false, items: ITEMS })),
  memoryBacklinks: vi.fn(async () => ({ found: true, digests: [], links_in: [], links_out: [] })),
}));

const viewer: MyNamespaceEntry = {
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
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };

async function evidence(): Promise<HTMLElement> {
  useStore.setState({ authed: true, whoami: person, myNamespaces: [viewer], identity });
  render(<MemoryInspector identity={identity} memoryKey="test_rule" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText("run the tests before every push");
  await userEvent.click(screen.getByRole("button", { name: /Evidence/ }));
  return (await screen.findByText("always run the tests first")).closest("ul") as HTMLElement;
}

const row = (list: HTMLElement, text: string) => within(list).getByText(text).closest("li") as HTMLElement;

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  sessionStorage.clear();
  opened.length = 0;
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("MemoryInspector evidence turns", () => {
  it("opens the turn, or its session when the turn is gone", async () => {
    const list = await evidence();
    const turn = within(row(list, "always run the tests first")).getByRole("button", { name: "Open turn" });
    // The button is described by the turn it opens.
    expect(turn).toHaveAccessibleDescription("always run the tests first");
    await userEvent.click(turn);
    expect(opened.at(-1)).toEqual({ thread_id: "sess-7", namespace: "team", focusMsgId: "u-1" });
    await userEvent.click(
      within(row(list, "the tests take four minutes")).getByRole("button", { name: "Open session" }),
    );
    expect(opened.at(-1)).toEqual({ thread_id: "sess-7", namespace: "team", focusMsgId: undefined });
  });

  it("says once why an unlinked turn opens nothing, and nothing for no session, a memory or an older server", async () => {
    const list = await evidence();
    expect(within(row(list, "never push red")).getByText(NOT_RECORDED)).toBeInTheDocument();
    expect(within(list).getAllByText(NOT_RECORDED)).toHaveLength(1);
    for (const text of ["merge only after review", "[ci_rule] push only green", "the suite is flaky on Mondays"]) {
      expect(within(row(list, text)).queryByRole("button")).toBeNull();
    }
    expect(await axeViolations(list)).toEqual([]);
  });

  it("says the links could not be read, not that the session is missing, on a degraded answer", async () => {
    vi.mocked(memoryEvidence).mockResolvedValueOnce({
      found: true,
      truncated: false,
      items: [item("e1", "always run the tests first", { thread_id: "", msg_id: "", recorded: false })],
      degraded: ["memory.evidence: turn_links_unread (BackendUnavailableError)"],
    });
    const list = await evidence();
    expect(within(list).queryByText(NOT_RECORDED)).toBeNull();
    expect(screen.getByText(/The conversation links could not be read/)).toBeInTheDocument();
  });
});
