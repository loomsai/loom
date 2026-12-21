import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import type { KindState } from "../api/kinds";
import type { UpstreamChange } from "../api/upstream";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { restoreConfirm } from "../lib/kinds";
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
  getMemoryById: vi.fn(async () => ({ found: false })),
}));
vi.mock("../api/upstream", () => ({ linkEdge: vi.fn(), countDependents: vi.fn(async () => 0) }));
vi.mock("../api/kinds", () => ({ setAside: vi.fn(), restoreRow: vi.fn() }));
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
import { restoreRow, setAside } from "../api/kinds";
import { memoryBacklinks } from "../api/memoryLifecycle";
import { searchMemory } from "../api/search";
import { linkEdge } from "../api/upstream";
import { confirmAction } from "./ConfirmDialog";
import { toast, toastError } from "./Toast";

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

describe("MemoryInspector settles of a row of the four kinds", () => {
  const refutedUp = change({
    key: "hyp:x",
    memory_id: "u-h",
    change: "refuted",
    changed_at: "2026-12-14 10:00:00",
    successor: null,
    cause: { kind: "experiment", experiment_key: "exp:run" },
  });
  const decided: KindState = { kind: "decision", status: "decided", status_by: "", status_on: "" };
  const kindRow = (over: Partial<MemoryDetail>): MemoryDetail => ({
    ...FLAGGED,
    upstream_changes: [refutedUp],
    ...over,
  });
  const ASIDE = U.lineNames.setAsideToo("hyp:x");

  it("shows Set this aside too beside Still true on a decision served without review actions, and on a hypothesis", async () => {
    let section = await open(kindRow({ memory_type: "decision" }));
    expect(within(section).getByRole("button", { name: ASIDE })).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Still true" })).toBeInTheDocument();
    cleanup();
    section = await open(
      kindRow({
        memory_type: "hypothesis",
        kind_state: { kind: "hypothesis", status: "open", status_by: "", status_on: "" },
      }),
    );
    expect(within(section).getByRole("button", { name: ASIDE })).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Still true" })).toBeInTheDocument();
  });

  it("shows Confirm, not Still true, beside Set this aside too on a decision whose read offers it", async () => {
    const section = await open(
      kindRow({
        memory_type: "decision",
        origin: "meeting",
        review_actions: ["confirm"],
        review_refusals: {},
        review_refusal_text: {},
      }),
    );
    expect(within(section).getByRole("button", { name: ASIDE })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Confirm" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Still true" })).toBeNull();
  });

  it("reads a set-aside row's words in its Status, and Restore brings it back with focus on the Status", async () => {
    const aside = kindRow({
      memory_type: "decision",
      upstream_changes: [],
      kind_state: { ...decided, set_aside: { reason: "premise", note: "hyp:x", on: "2026-12-15" } },
    });
    vi.mocked(restoreRow).mockResolvedValue({
      memory_key: "decisions/db",
      rows: [{ memory_id: "m-1", agent: "claude-code", user_id: "-", session_id: "-", changed: true }],
      kind_state: decided,
      notes_settled: [],
    });
    vi.mocked(api.getMemory).mockResolvedValue(aside);
    useStore.setState({ authed: true, whoami: bob, myNamespaces: [writer], identity });
    render(<MemoryInspector identity={identity} memoryKey="decisions/db" onClose={() => {}} onChanged={() => {}} />);
    await screen.findByText(aside.value as string);
    const status = screen.getByText('Active · set aside: a premise changed, "hyp:x", 15 Dec');
    expect(status.tagName).toBe("DD");
    vi.mocked(api.getMemory).mockResolvedValue({ ...aside, kind_state: undefined });
    await userEvent.click(within(status).getByRole("button", { name: "Restore" }));
    expect(confirmAction).toHaveBeenCalledWith(restoreConfirm("decisions/db"));
    expect(restoreRow).toHaveBeenCalledWith(identity, { ...hitRow, memory_id: "m-1" });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored decisions/db", "ok"));
    await waitFor(() => expect(screen.getByText("Active")).toHaveFocus());
    expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
  });

  it("reads the row again after Set this aside too, and moves focus to its Status", async () => {
    const asideState: KindState = { ...decided, set_aside: { reason: "premise", note: "hyp:x", on: "2026-12-15" } };
    vi.mocked(setAside).mockResolvedValue({
      memory_key: "decisions/db",
      rows: [{ memory_id: "m-1", agent: "claude-code", user_id: "-", session_id: "-", changed: true }],
      kind_state: asideState,
      notes_settled: [],
    });
    const section = await open(kindRow({ memory_type: "decision" }));
    vi.mocked(api.getMemory).mockResolvedValue(
      kindRow({ memory_type: "decision", upstream_changes: [], kind_state: asideState }),
    );
    await userEvent.click(within(section).getByRole("button", { name: ASIDE }));
    expect(setAside).toHaveBeenCalledWith(
      identity,
      expect.objectContaining({
        key: "decisions/db",
        memory_id: "m-1",
        agent: "claude-code",
        user_id: "-",
        session_id: "-",
      }),
      "premise",
      "hyp:x",
    );
    const status = await screen.findByText('Active · set aside: a premise changed, "hyp:x", 15 Dec');
    await waitFor(() => expect(status).toHaveFocus());
  });

  it("toasts a refused Restore as a failed restore of the key", async () => {
    const refused = new ApiError({ status: 500, code: "INTERNAL", message: "boom" });
    vi.mocked(restoreRow).mockRejectedValue(refused);
    await open(
      kindRow({
        memory_type: "decision",
        kind_state: { ...decided, set_aside: { reason: "scope", note: "", on: "2026-12-15" } },
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Restore of decisions/db failed", refused));
  });

  it("moves no focus on the next memory after a Restore whose re-read finds the row gone", async () => {
    const asideState: KindState = { ...decided, set_aside: { reason: "scope", note: "", on: "2026-12-15" } };
    vi.mocked(restoreRow).mockResolvedValue({
      memory_key: "decisions/db",
      rows: [{ memory_id: "m-1", agent: "claude-code", user_id: "-", session_id: "-", changed: true }],
      kind_state: decided,
      notes_settled: [],
    });
    vi.mocked(api.getMemory).mockResolvedValue(kindRow({ memory_type: "decision", kind_state: asideState }));
    useStore.setState({ authed: true, whoami: bob, myNamespaces: [writer], identity });
    const view = render(
      <MemoryInspector identity={identity} memoryKey="decisions/db" onClose={() => {}} onChanged={() => {}} />,
    );
    await screen.findByText(FLAGGED.value as string);
    vi.mocked(api.getMemory).mockResolvedValue({ ...FLAGGED, found: false });
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    await screen.findByText("Memory not found. It may have been deleted.");
    const other = kindRow({
      memory_id: "m-2",
      value: "we stay on MySQL",
      memory_type: "decision",
      kind_state: asideState,
    });
    vi.mocked(api.getMemory).mockResolvedValue(other);
    view.rerender(
      <MemoryInspector identity={identity} memoryKey="decisions/mq" onClose={() => {}} onChanged={() => {}} />,
    );
    await screen.findByText("we stay on MySQL");
    expect(screen.getByText("Active · set aside: out of scope, 15 Dec")).not.toHaveFocus();
  });

  // Fails if a row whose premise holds again is offered Set this aside too or Still holds in
  // the section, or if a Restore leaves the note it ended showing on a read that lags it.
  it("offers Keep set aside and Restore under a premise that holds again, and Restore drops that note", async () => {
    const back = change({
      key: "hyp:x",
      memory_id: "u-h",
      change: "reinstated",
      changed_at: "2026-12-16 10:00:00",
      successor: null,
    });
    // A row of its own: the settle memory holds what this Restore ends for 20 s.
    const aside = kindRow({
      memory_id: "m-back",
      memory_type: "decision",
      upstream_changes: [back],
      kind_state: { ...decided, set_aside: { reason: "premise", note: "hyp:x", on: "2026-12-15" } },
    });
    vi.mocked(restoreRow).mockResolvedValue({
      memory_key: "decisions/db",
      rows: [{ memory_id: "m-back", agent: "claude-code", user_id: "-", session_id: "-", changed: true }],
      kind_state: decided,
      notes_settled: [
        {
          upstream_key: "hyp:x",
          relation: "depends_on",
          change: "reinstated",
          changed_at: back.changed_at,
          rows: [{ memory_id: "m-back", agent: "claude-code", user_id: "-", session_id: "-" }],
        },
      ],
    });
    const section = await open(aside);
    expect(
      within(section)
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label") ?? b.textContent),
    ).toEqual([
      U.lineNames.openUpstream("hyp:x"),
      U.lineNames.keepSetAside("hyp:x"),
      U.lineNames.restore("hyp:x"),
      "Still true",
    ]);
    // The Status row's Restore: the read after it still serves the note.
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(restoreRow).toHaveBeenCalledWith(identity, { ...hitRow, memory_id: "m-back" });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Restored decisions/db", "ok"));
    await waitFor(() => expect(screen.queryByRole("region", { name: U.SECTION })).toBeNull());
  });

  it("restores nothing when the confirm is cancelled", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await open(
      kindRow({
        memory_type: "decision",
        kind_state: { ...decided, set_aside: { reason: "scope", note: "", on: "2026-12-15" } },
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(restoreRow).not.toHaveBeenCalled();
  });
});
