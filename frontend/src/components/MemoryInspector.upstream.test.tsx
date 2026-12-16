import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import type { UpstreamChange } from "../api/upstream";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import * as U from "../lib/upstream";
import { MemoryInspector } from "./MemoryInspector";

// A row that rests on changed upstreams: Still true and a saved edit settle every note on
// it, and each ticked upstream replaced at another key is re-pointed first. A refused
// re-point writes nothing else.

vi.mock("./Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true), ConfirmViewport: () => null }));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  verifyMemory: vi.fn(),
  setMemory: vi.fn(),
  isSingleUser: vi.fn(() => false),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../api/upstream", () => ({ linkEdge: vi.fn(), countDependents: vi.fn(async () => 0) }));
vi.mock("../api/memoryLifecycle", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/memoryLifecycle")>()),
  memoryBacklinks: vi.fn(),
}));
vi.mock("../api/search", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/search")>()),
  searchMemory: vi.fn(),
}));
vi.mock("../lib/upstream", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/upstream")>()),
  rememberRow: vi.fn(),
}));
import * as api from "../api";
import { memoryBacklinks } from "../api/memoryLifecycle";
import { searchMemory } from "../api/search";
import { linkEdge } from "../api/upstream";
import { confirmAction } from "./ConfirmDialog";
import { toast } from "./Toast";

const successor = { key: "assumption/x2", memory_id: "u-2", agent: "a", user_id: "-", session_id: "-" };
const change = (over: Partial<UpstreamChange> = {}): UpstreamChange => ({
  key: "assumption/x",
  memory_id: "u-1",
  agent: "a",
  user_id: "-",
  session_id: "-",
  relation: "depends_on",
  change: "superseded",
  changed_at: "2026-12-12 14:05:00",
  changed_by: "human:ana@example.com",
  successor,
  since: "2026-12-03 09:00:00",
  also_settles_other_writers: 0,
  keep_call: {
    op: "memory.link",
    arguments: {
      namespace: "team",
      from_key: "decisions/db",
      to_key: "assumption/x",
      relation: "depends_on",
      reaffirm: true,
    },
  },
  ...over,
});
const revisedY = change({
  key: "assumption/y",
  memory_id: "u-3",
  change: "revised",
  changed_at: "2026-12-03 10:00:00",
  successor: null,
  keep_call: null,
});
const FLAGGED: MemoryDetail = {
  found: true,
  memory_id: "m-1",
  value: "we stay on Postgres",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-12-01T09:00:00Z",
  status: "active",
  agent: "claude-code",
  user_id: "-",
  session_id: "-",
  actor: "human:bob@example.com",
  content_sha256: "abc",
  upstream_changes: [change()],
};
const ATTESTED = {
  found: true,
  changed: true,
  verified_by: "human:bob@example.com",
  verified_at: "2026-12-14T08:00:00Z",
  verification: "human" as const,
  content_sha256: "abc",
};
const REPOINTED = {
  linked: true,
  from_key: "decisions/db",
  to_key: "assumption/x",
  relation: "depends_on",
  repointed_to: "assumption/x2",
  notes_settled: [],
};
const REPOINT_CALL = {
  namespace: "team",
  from_key: "decisions/db",
  to_key: "assumption/x",
  relation: "depends_on",
  reaffirm: true,
  successor_key: "assumption/x2",
};
const BOX = "Rest on assumption/x2 instead of assumption/x";

const bob: WhoAmI = {
  authenticated: true,
  subject: "bob@example.com",
  org: "dev",
  roles: ["USER"],
  is_service_account: false,
};
const writer: MyNamespaceEntry = {
  namespace: "team",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
const row = { ...identity, agent: "claude-code", user_id: "-", session_id: "-" };
const hitRow = { namespace: "team", key: "decisions/db", agent: "claude-code", user_id: "-", session_id: "-" };

async function open(detail: MemoryDetail = FLAGGED) {
  vi.mocked(api.getMemory).mockResolvedValue(detail);
  useStore.setState({ authed: true, whoami: bob, myNamespaces: [writer], identity });
  render(<MemoryInspector identity={identity} memoryKey="decisions/db" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText(detail.value as string);
  return screen.getByRole("region", { name: U.SECTION });
}

/** Opens the editor and saves `text` in place of the row's. */
async function save(text: string) {
  await userEvent.click(screen.getByRole("button", { name: "Edit" }));
  const field = await screen.findByLabelText("Memory value");
  await userEvent.clear(field);
  await userEvent.type(field, text);
  await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
}

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedSection: undefined });
});

describe("MemoryInspector whole-row settles of upstream notes", () => {
  it("re-points a ticked upstream before Still true verifies, and says both", async () => {
    vi.mocked(linkEdge).mockResolvedValue(REPOINTED);
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    const section = await open();
    expect(within(section).getByRole("checkbox", { name: BOX })).toBeChecked();
    await userEvent.click(within(section).getByRole("button", { name: "Still true" }));
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(U.stillTrueLine(1));
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalledWith(row, "decisions/db", expect.anything()));
    expect(linkEdge).toHaveBeenCalledWith("dev", REPOINT_CALL);
    expect(vi.mocked(linkEdge).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(api.verifyMemory).mock.invocationCallOrder[0],
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(U.stillTrueDone(1, { outOfDate: false, moved: ["assumption/x2"] }), "ok"),
    );
    expect(U.rememberRow).toHaveBeenCalledWith("m-1", hitRow, Date.parse("2026-12-14T08:00:00Z"));
  });

  it("verifies nothing when the re-point is refused, and names the refusal", async () => {
    vi.mocked(linkEdge).mockRejectedValue(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        detail: { reason: "successor_changed", successors: [{ key: "assumption/x3" }] },
      }),
    );
    const section = await open();
    await userEvent.click(within(section).getByRole("button", { name: "Still true" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "What replaced assumption/x changed since this page loaded: now assumption/x3.",
        "error",
      ),
    );
    expect(api.verifyMemory).not.toHaveBeenCalled();
    cleanup();

    await open();
    await save("we moved to MySQL");
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(2));
    expect(api.setMemory).not.toHaveBeenCalled();
  });

  it("moves no edge for an unticked upstream", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    const section = await open();
    await userEvent.click(within(section).getByRole("checkbox", { name: BOX }));
    expect(within(section).getByText(U.stopsWatching("assumption/x"))).toBeInTheDocument();
    await userEvent.click(within(section).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(api.verifyMemory).toHaveBeenCalled());
    expect(linkEdge).not.toHaveBeenCalled();
  });

  it("says the re-point stands when the save after it fails", async () => {
    vi.mocked(linkEdge).mockResolvedValue(REPOINTED);
    const refused = new ApiError({ status: 500, code: "INTERNAL", message: "boom" });
    vi.mocked(api.setMemory).mockRejectedValue(refused);
    await open();
    await save("we moved to MySQL");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(U.editNotSaved(["assumption/x2"], errorLine(refused)), "error"),
    );
    expect(linkEdge).toHaveBeenCalledWith("dev", REPOINT_CALL);
  });

  it("keeps a saved edit's write time in whole milliseconds", async () => {
    vi.mocked(linkEdge).mockResolvedValue(REPOINTED);
    vi.mocked(api.setMemory).mockResolvedValue({ version: 1_765_540_000_123_456, pinned: false });
    await open();
    await save("we moved to MySQL");
    await waitFor(() => expect(toast).toHaveBeenCalledWith(U.savedLine(["assumption/x2"]), "ok"));
    expect(U.rememberRow).toHaveBeenCalledWith("m-1", hitRow, 1_765_540_000);
  });

  it("settles nothing on a change in whitespace only", async () => {
    vi.mocked(api.setMemory).mockResolvedValue({ version: 4, pinned: false });
    await open();
    await save("we  stay on Postgres ");
    await waitFor(() => expect(api.setMemory).toHaveBeenCalled());
    expect(linkEdge).not.toHaveBeenCalled();
    expect(U.rememberRow).not.toHaveBeenCalled();
  });

  it("counts one upstream per edge, and the changes past those served, in Still true's confirm", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    const section = await open({
      ...FLAGGED,
      upstream_changes: [revisedY, { ...revisedY, memory_id: "u-4" }],
      upstream_changes_more: 4,
    });
    await userEvent.click(within(section).getByRole("button", { name: "Still true" }));
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(U.stillTrueLine(5));
  });

  it("reads the links again after a re-point, so Rests on… cannot link the new upstream again", async () => {
    const links = (key: string) => ({
      found: true,
      digests: [],
      links_in: [],
      links_out: [{ memory_key: key, relation: "depends_on", created_at: "" }],
    });
    vi.mocked(memoryBacklinks).mockResolvedValueOnce(links("assumption/x")).mockResolvedValue(links("assumption/x2"));
    vi.mocked(searchMemory).mockResolvedValue({ results: [{ memory_key: "assumption/x2" }] } as Awaited<
      ReturnType<typeof searchMemory>
    >);
    vi.mocked(linkEdge).mockResolvedValue(REPOINTED);
    const section = await open();
    await userEvent.click(screen.getByRole("button", { name: /Links/ }));
    expect(await screen.findByRole("button", { name: "No longer rests on assumption/x" })).toBeInTheDocument();
    await userEvent.click(
      within(section).getByRole("button", { name: "Rest on assumption/x2 instead of assumption/x" }),
    );
    expect(await screen.findByRole("button", { name: "No longer rests on assumption/x2" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: U.RESTS_ON }));
    await userEvent.type(screen.getByLabelText(U.RESTS_ON_LABEL), "assumption");
    expect(await screen.findByText(U.ALREADY)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: U.restOnName("assumption/x2") })).toBeNull();
  });

  it("names the other upstreams above Save when the tab's group opened the editor", async () => {
    useStore.setState({ inspectedSection: { editFrom: "assumption/x" } });
    await open({ ...FLAGGED, upstream_changes: [change(), revisedY] });
    expect(
      await screen.findByText(
        "This memory also rests on assumption/y (revised 3 Dec). Saving a change settles that too.",
      ),
    ).toBeInTheDocument();
    expect(useStore.getState().inspectedSection).toBeUndefined();
  });
});
