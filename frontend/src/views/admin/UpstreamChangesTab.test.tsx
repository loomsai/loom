// The Review queue's Upstream changes tab: its groups and steps, the settle actions a role
// may use, a settle's answer and the re-list after it.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemoryById, type MemoryById, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { restoreRow, setAside, type SetAsideResult } from "../../api/kinds";
import {
  linkEdge,
  listUpstreamChanges,
  type UpstreamChange,
  type UpstreamEntry,
  type UpstreamList,
} from "../../api/upstream";
import { confirmAction } from "../../components/ConfirmDialog";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { asideConfirm, restoreConfirm } from "../../lib/kinds";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { invalidateShared } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";
import * as U from "../../lib/upstream";
import { axeViolations } from "../../test/axe";
import { UpstreamChangesPanel } from "./UpstreamChangesTab";

vi.mock("../../api/upstream", () => ({ listUpstreamChanges: vi.fn(), linkEdge: vi.fn(), countDependents: vi.fn() }));
vi.mock("../../api/kinds", () => ({ setAside: vi.fn(), restoreRow: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
  getMemoryById: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const inspect = vi.fn();

function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      inspect,
    });
  });
}

let at = 0;
const change = (over: Partial<UpstreamChange> = {}): UpstreamChange => ({
  key: "assumption/pg",
  memory_id: "u-1",
  agent: "a",
  user_id: "-",
  session_id: "-",
  relation: "depends_on",
  change: "revised",
  changed_at: "2026-12-12 14:05:00",
  changed_by: "human:bob",
  successor: null,
  since: "2026-12-03 09:00:00",
  version_then: "100",
  version_then_at: "2026-12-03 09:00:00",
  version_then_by: "human:alice",
  version_now: "200",
  also_settles_other_writers: 0,
  ...over,
});
const entry = (key: string, over: Partial<UpstreamChange> = {}): UpstreamEntry => {
  at += 1;
  const c = change(over);
  return {
    kind: "upstream_changed",
    target_key: key,
    ref: `m-${at}`,
    agent: "a",
    user_id: "-",
    session_id: "-",
    upstream: {
      ...c,
      keep_call: {
        op: "memory.link",
        arguments: { namespace: "team", from_key: key, to_key: c.key, relation: c.relation, reaffirm: true },
      },
    },
    upstream_changed_rows: 1,
    upstream_dependents_flagged: 2,
  };
};
const list = (entries: UpstreamEntry[], over: Partial<UpstreamList> = {}): UpstreamList => ({
  entries,
  total: entries.length,
  groups: new Set(entries.map((e) => e.upstream.key)).size,
  capped: false,
  unknownKind: false,
  failed: null,
  ...over,
});
const settled = (e: UpstreamEntry) => ({
  linked: true,
  from_key: e.target_key,
  to_key: e.upstream.key,
  relation: "depends_on",
  notes_settled: [
    {
      upstream_key: e.upstream.key,
      relation: e.upstream.relation,
      change: e.upstream.change,
      changed_at: e.upstream.changed_at,
      rows: [{ memory_id: e.ref, agent: "a", user_id: "-", session_id: "-" }],
    },
  ],
});

// A state change names no version the rows stood behind.
const noText = { version_then: null, version_then_at: null, version_then_by: null };
// A dependent of one of the four kinds, resting on a refuted hypothesis.
const refutedUp = {
  ...noText,
  key: "hyp/ledger-latency",
  memory_id: "u-h",
  change: "refuted",
  changed_at: "2026-12-14 10:00:00",
  changed_by: "human:alice",
  cause: { kind: "experiment", experiment_key: "exp/latency-run" },
};
const kindEntry = (key: string, over: Partial<UpstreamEntry> = {}): UpstreamEntry => ({
  ...entry(key, refutedUp),
  dependent_kind: "decision",
  ...over,
});
const asideAnswer = (e: UpstreamEntry): SetAsideResult => ({
  memory_key: e.target_key,
  rows: [{ memory_id: e.ref, agent: "a", user_id: "-", session_id: "-", changed: true }],
  kind_state: {
    kind: "decision",
    status: "decided",
    status_by: "",
    status_on: "",
    set_aside: { reason: "premise", note: e.upstream.key, on: "2026-12-15" },
  },
  notes_settled: settled(e).notes_settled,
});
const hypothesisRow = (value: unknown): MemoryById => ({
  found: true,
  memory_id: "u-h",
  namespace: "team",
  memory_key: "hyp/ledger-latency",
  value,
  version: 1,
  pinned: false,
  created_at: null,
});
const asideName = (row: string) => U.rowNames.setAsideToo(row, "hyp/ledger-latency");

// A decision set aside for its premise, which holds again: the change names the writer of
// the version that ended the premise's refutation, and no cause.
const reinstatedEntry = (key: string): UpstreamEntry => ({
  ...entry(key, {
    ...noText,
    key: "hyp/ledger-latency",
    memory_id: "u-h",
    change: "reinstated",
    changed_at: "2026-12-16 10:00:00",
    changed_by: "human:alice",
  }),
  dependent_kind: "decision",
  dependent_state: "set_aside",
});
const restoreAnswer = (e: UpstreamEntry): SetAsideResult => ({
  memory_key: e.target_key,
  rows: [{ memory_id: e.ref, agent: "a", user_id: "-", session_id: "-", changed: true }],
  kind_state: { kind: "decision", status: "decided", status_by: "", status_on: "" },
  notes_settled: settled(e).notes_settled,
});
const keepName = (row: string) => U.rowNames.keepSetAside(row, "hyp/ledger-latency");
const restoreName = (row: string) => U.rowNames.restore(row, "hyp/ledger-latency");

beforeEach(() => {
  resetNamespaceRoleCache();
  invalidateShared("excerpt:");
  vi.mocked(getMemoryById).mockReset().mockResolvedValue(hypothesisRow("Ledger p99 stays under 50 ms"));
  vi.mocked(setAside).mockReset();
  vi.mocked(restoreRow).mockReset();
  vi.mocked(listUpstreamChanges).mockReset();
  vi.mocked(linkEdge).mockReset();
  vi.mocked(confirmAction).mockClear();
  inspect.mockClear();
  window.history.replaceState(null, "", "/admin/review_queue?tab=upstream");
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null });
  window.history.replaceState(null, "", "/");
});

describe("the Upstream changes tab", () => {
  it("groups the rows by upstream, worded by its change, with a step per version", async () => {
    const rows = [
      entry("decisions/db"),
      entry("decisions/cache"),
      entry("plans/q1", { key: "assumption/region", change: "expired", changed_by: null }),
    ];
    vi.mocked(listUpstreamChanges).mockResolvedValue(list(rows));
    seed("viewer");
    const { container } = render(<UpstreamChangesPanel />);
    expect(await screen.findByText(U.firstLine(2, 2, false))).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "assumption/pg was revised on 12 Dec by bob; 2 memories rest on it" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "assumption/region stopped being valid on 12 Dec; 2 memories rest on it" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Stood behind the text of 3 Dec by alice · 2 memories")).toBeInTheDocument();
    // An expiry has no Compare: its text did not change.
    expect(screen.queryByRole("button", { name: "Compare assumption/region" })).toBeNull();
    expect(screen.getByText(U.expiredLine(rows[2].upstream))).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a refuted upstream, which a later server sends, reads as an identifier,
  // offers a Compare with no second text or loses its Still holds.
  it("words a refuted upstream and offers Still holds, with no Compare", async () => {
    const up = {
      key: "hyp/ledger-latency",
      change: "refuted",
      changed_at: "2026-12-14 10:00:00",
      changed_by: "human:alice",
    };
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([entry("decisions/ledger", up)]));
    seed("writer");
    const { container } = render(<UpstreamChangesPanel />);
    expect(
      await screen.findByRole("heading", {
        name: "hyp/ledger-latency was refuted on 14 Dec by alice; 2 memories rest on it",
      }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Compare hyp/ledger-latency" })).toBeNull();
    expect(
      screen.getByRole("button", { name: U.rowNames.stillHolds("decisions/ledger", "hyp/ledger-latency") }),
    ).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("keeps every settle out of a viewer's reach, and sends nothing", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([entry("decisions/db")]));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    const still = await screen.findByRole("button", {
      name: "Still holds after this change: decisions/db, upstream assumption/pg",
    });
    expect(still).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(still);
    expect(linkEdge).not.toHaveBeenCalled();
    // Edit needs a writer too; Open stays, on the row's whole writer identity.
    const edit = screen.getByRole("button", { name: "Edit decisions/db" });
    expect(edit).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(edit);
    expect(inspect).not.toHaveBeenCalled();
    expect(useStore.getState().inspectedSection).toBeUndefined();
    await userEvent.click(screen.getByRole("button", { name: "Open decisions/db" }));
    expect(inspect).toHaveBeenCalledWith("decisions/db", { agent: "a", userId: "-", sessionId: "-" });
  });

  it("opens a writer's Edit with the editor open, naming the group's upstream", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([entry("decisions/db")]));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Edit decisions/db" }));
    expect(useStore.getState().inspectedSection).toEqual({ editFrom: "assumption/pg" });
    expect(inspect).toHaveBeenCalledWith("decisions/db", { agent: "a", userId: "-", sessionId: "-" });
    act(() => useStore.setState({ inspectedSection: undefined }));
  });

  it("settles one row at once, moves focus to the next row's Open and re-lists without the skeleton", async () => {
    const rows = [entry("decisions/db"), entry("decisions/cache")];
    vi.mocked(listUpstreamChanges)
      .mockResolvedValueOnce(list(rows))
      .mockResolvedValue(list([rows[1]]));
    vi.mocked(linkEdge).mockResolvedValue(settled(rows[0]));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(
      await screen.findByRole("button", {
        name: "Still holds after this change: decisions/db, upstream assumption/pg",
      }),
    );
    expect(confirmAction).not.toHaveBeenCalled();
    expect(linkEdge).toHaveBeenCalledWith("acme", {
      namespace: "team",
      from_key: "decisions/db",
      to_key: "assumption/pg",
      relation: "depends_on",
      reaffirm: true,
    });
    await waitFor(() => expect(screen.queryByText("decisions/db")).toBeNull());
    expect(screen.getByText("1 re-affirmed", { exact: false })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Open decisions/cache" })).toHaveFocus());
    await waitFor(() => expect(listUpstreamChanges).toHaveBeenCalledTimes(2), { timeout: 2000 });
    expect(screen.queryByRole("status", { name: U.LOADING })).toBeNull();
    expect(screen.getByText("decisions/cache")).toBeInTheDocument();
  });

  it("moves focus to the next group's header when a settle empties a group", async () => {
    const rows = [entry("decisions/db"), entry("plans/q1", { key: "assumption/region" })];
    vi.mocked(listUpstreamChanges)
      .mockResolvedValueOnce(list(rows))
      .mockResolvedValue(list([rows[1]]));
    vi.mocked(linkEdge).mockResolvedValue(settled(rows[0]));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(
      await screen.findByRole("button", {
        name: "Still holds after this change: decisions/db, upstream assumption/pg",
      }),
    );
    await waitFor(() => expect(screen.getByRole("heading", { name: /^assumption\/region/ })).toHaveFocus());
  });

  it("moves focus to the empty line when a settle empties the last group", async () => {
    const rows = [entry("decisions/db")];
    vi.mocked(listUpstreamChanges).mockResolvedValueOnce(list(rows)).mockResolvedValue(list([]));
    vi.mocked(linkEdge).mockResolvedValue(settled(rows[0]));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(
      await screen.findByRole("button", {
        name: "Still holds after this change: decisions/db, upstream assumption/pg",
      }),
    );
    await waitFor(() => expect(screen.getByText(U.EMPTY)).toHaveFocus());
  });

  it("asks before a step's settle, sends one call per key and lists each refusal", async () => {
    const rows = [entry("decisions/db"), entry("decisions/cache")];
    vi.mocked(listUpstreamChanges).mockResolvedValue(list(rows));
    vi.mocked(linkEdge)
      .mockResolvedValueOnce(settled(rows[0]))
      .mockRejectedValueOnce(new ApiError({ status: 404, code: "NOT_FOUND" }));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(
      await screen.findByRole("button", {
        name: "Still holds after this change, for these 2 memories, upstream assumption/pg",
      }),
    );
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining(U.confirmOf("still", rows[0].upstream, 2, { rows: 2, others: 0 })),
    );
    expect(linkEdge).toHaveBeenCalledTimes(2);
    expect(await screen.findByText(`decisions/cache: ${U.GONE_LINK}`)).toBeInTheDocument();
    // The refused row stays until the re-list.
    expect(screen.getByText("decisions/cache", { selector: "span" })).toBeInTheDocument();
  });

  it("offers a re-point before keeping a replaced upstream", async () => {
    const successor = { key: "assumption/pg2", memory_id: "u-2", agent: "a", user_id: "-", session_id: "-" };
    const row = entry("decisions/db", { change: "superseded", successor });
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([row]));
    vi.mocked(linkEdge).mockResolvedValue({ ...settled(row), repointed_to: "assumption/pg2" });
    seed("writer");
    render(<UpstreamChangesPanel />);
    const group = await screen.findByRole("region", { name: /assumption\/pg was superseded/ });
    const actions = within(group)
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? b.textContent);
    expect(actions.indexOf("Rest on assumption/pg2 instead: decisions/db")).toBeLessThan(
      actions.indexOf("Still holds; keep resting on assumption/pg: decisions/db"),
    );
    await userEvent.click(within(group).getByRole("button", { name: "Rest on assumption/pg2 instead: decisions/db" }));
    expect(linkEdge).toHaveBeenCalledWith("acme", expect.objectContaining({ successor_key: "assumption/pg2" }));
    expect(await screen.findByText("decisions/db: Now rests on assumption/pg2.")).toBeInTheDocument();
  });

  it("rests on each other row that replaced the upstream with the same re-point, once per click", async () => {
    const successor = { key: "assumption/pg2", memory_id: "u-2", agent: "a", user_id: "-", session_id: "-" };
    const row = entry("decisions/db", { change: "superseded", successor });
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([row]));
    let finish: (r: Awaited<ReturnType<typeof linkEdge>>) => void = () => {};
    vi.mocked(linkEdge)
      .mockResolvedValueOnce({
        ...settled(row),
        repointed_to: "assumption/pg2",
        kept_old_edge: { reason: "other_successors", other_successors: ["assumption/pg3", "assumption/pg4"] },
      })
      .mockImplementationOnce(() => new Promise((r) => (finish = r)));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: "Rest on assumption/pg2 instead: decisions/db" }));
    expect(
      await screen.findByText(
        "decisions/db: Now rests on assumption/pg2. assumption/pg was also replaced by assumption/pg3, assumption/pg4.",
      ),
    ).toBeInTheDocument();
    const too = screen.getByRole("button", { name: "Rest on assumption/pg3 too" });
    expect(screen.getByRole("button", { name: "Rest on assumption/pg4 too" })).toBeInTheDocument();
    await userEvent.click(too);
    await userEvent.click(too);
    expect(linkEdge).toHaveBeenCalledTimes(2);
    expect(vi.mocked(linkEdge).mock.calls[1]).toEqual([
      "acme",
      {
        namespace: "team",
        from_key: "decisions/db",
        to_key: "assumption/pg",
        relation: "depends_on",
        reaffirm: true,
        successor_key: "assumption/pg3",
      },
    ]);
    await act(async () =>
      finish({
        linked: true,
        from_key: "decisions/db",
        to_key: "assumption/pg",
        relation: "depends_on",
        repointed_to: "assumption/pg3",
        notes_settled: [],
      }),
    );
    await waitFor(() => expect(screen.queryByRole("button", { name: "Rest on assumption/pg3 too" })).toBeNull());
    // The button that answered leaves while focused: focus goes to the one now in its place.
    expect(screen.getByRole("button", { name: "Rest on assumption/pg4 too" })).toHaveFocus();
  });

  it("lists one upstream's memories from the address, with Back to all upstreams", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=upstream&upstream=assumption%2Fpg");
    const rows = [entry("decisions/db"), entry("decisions/cache")];
    vi.mocked(listUpstreamChanges).mockResolvedValue(list(rows, { capped: true }));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    expect(await screen.findByText(U.oneUpstreamLine(2, 2, true), { exact: false })).toBeInTheDocument();
    expect(vi.mocked(listUpstreamChanges).mock.calls[0][1]).toMatchObject({ upstreamKey: "assumption/pg" });
    await userEvent.click(screen.getByRole("button", { name: U.BACK_TO_ALL }));
    await waitFor(() =>
      expect(vi.mocked(listUpstreamChanges).mock.calls.at(-1)?.[1]).toMatchObject({ upstreamKey: null }),
    );
    expect(window.location.search).not.toContain("upstream=");
  });

  // Fails when a read cut short that found nothing says nothing rests on a change, or,
  // under one upstream, that it found no changed upstream.
  it("says when a read was cut short before it found any, for all upstreams and for one", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([], { capped: true }));
    seed("viewer");
    const all = render(<UpstreamChangesPanel />);
    expect(await screen.findByText(U.CUT_SHORT)).toBeInTheDocument();
    expect(screen.queryByText(U.EMPTY)).toBeNull();
    all.unmount();
    window.history.replaceState(null, "", "/admin/review_queue?tab=upstream&upstream=assumption%2Fpg");
    render(<UpstreamChangesPanel />);
    expect(await screen.findByText(U.CUT_SHORT_ONE)).toBeInTheDocument();
  });

  it("offers one group alone, as at least when the list is capped", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([entry("decisions/db")], { capped: true }));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    expect(await screen.findByRole("button", { name: U.showOnly(2, 2, true) })).toBeInTheDocument();
  });

  it("says the kind could not be read, and reads it again on Retry", async () => {
    vi.mocked(listUpstreamChanges)
      .mockResolvedValueOnce(list([], { failed: "unavailable" }))
      .mockResolvedValue(list([entry("decisions/db")]));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    expect(await screen.findByRole("alert")).toHaveTextContent(U.NOT_READ);
    expect(screen.queryByText(U.EMPTY)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("decisions/db")).toBeInTheDocument();
  });

  it("shows a failed read in place of the list, never an empty one", async () => {
    vi.mocked(listUpstreamChanges)
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE" }))
      .mockResolvedValue(list([entry("decisions/db")]));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    expect(await screen.findByRole("alert")).toHaveTextContent(`Couldn't load ${U.THINGS}`);
    expect(screen.queryByText(U.EMPTY)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("decisions/db")).toBeInTheDocument();
  });

  it("offers Set this aside too only on kind dependents that are neither refuted nor set aside", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(
      list([
        kindEntry("decisions/ledger"),
        kindEntry("hyp/cache", { dependent_kind: "hypothesis" }),
        entry("facts/ledger", refutedUp),
        kindEntry("decisions/aside", { dependent_state: "set_aside" }),
        kindEntry("hyp/refuted", { dependent_kind: "hypothesis", dependent_state: "refuted" }),
      ]),
    );
    seed("writer");
    const { container } = render(<UpstreamChangesPanel />);
    const group = await screen.findByRole("region", { name: /hyp\/ledger-latency was refuted/ });
    // After the change's other settles.
    const names = within(group)
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label"));
    expect(names.indexOf(asideName("decisions/ledger"))).toBe(
      names.indexOf(U.rowNames.stillHolds("decisions/ledger", "hyp/ledger-latency")) + 1,
    );
    expect(screen.getByRole("button", { name: asideName("hyp/cache") })).toBeInTheDocument();
    for (const row of ["facts/ledger", "decisions/aside", "hyp/refuted"])
      expect(screen.queryByRole("button", { name: asideName(row) })).toBeNull();
    // The step of five offers it to none, since not every row qualifies.
    expect(screen.queryByRole("button", { name: /^Set this aside too, for these/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks first, then sets the row aside for its premise with the upstream's key as its note", async () => {
    const rows = [kindEntry("decisions/ledger"), kindEntry("decisions/cache")];
    vi.mocked(listUpstreamChanges)
      .mockResolvedValueOnce(list(rows))
      .mockResolvedValue(list([rows[1]]));
    vi.mocked(setAside).mockResolvedValue(asideAnswer(rows[0]));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: asideName("decisions/ledger") }));
    expect(confirmAction).toHaveBeenCalledWith(asideConfirm("decisions/ledger", 1));
    expect(setAside).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      { key: "decisions/ledger", memory_id: rows[0].ref, agent: "a", user_id: "-", session_id: "-" },
      "premise",
      "hyp/ledger-latency",
    );
    expect(linkEdge).not.toHaveBeenCalled();
    // The entry its answer settled leaves, and focus moves to the next row.
    await waitFor(() => expect(screen.queryByText("decisions/ledger")).toBeNull());
    expect(screen.getByText("1 set aside", { exact: false })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Open decisions/cache" })).toHaveFocus());
  });

  it("writes nothing when the set-aside is cancelled", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([kindEntry("decisions/ledger")]));
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: asideName("decisions/ledger") }));
    expect(confirmAction).toHaveBeenCalled();
    expect(setAside).not.toHaveBeenCalled();
    expect(screen.getByText("decisions/ledger")).toBeInTheDocument();
  });

  it("disables every action while a set-aside runs", async () => {
    const rows = [kindEntry("decisions/ledger"), kindEntry("decisions/cache")];
    vi.mocked(listUpstreamChanges).mockResolvedValue(list(rows));
    let finish: (r: SetAsideResult) => void = () => {};
    vi.mocked(setAside).mockImplementationOnce(() => new Promise((r) => (finish = r)));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: asideName("decisions/ledger") }));
    for (const name of [
      asideName("decisions/cache"),
      U.rowNames.stillHolds("decisions/cache", "hyp/ledger-latency"),
      U.rowNames.step(U.SET_ASIDE_TOO, 2, "hyp/ledger-latency"),
    ])
      expect(screen.getByRole("button", { name })).toBeDisabled();
    await act(async () => finish(asideAnswer(rows[0])));
    await waitFor(() => expect(screen.getByRole("button", { name: asideName("decisions/cache") })).toBeEnabled());
  });

  it("offers a step Set this aside too, for these N, when every row qualifies", async () => {
    const rows = [kindEntry("decisions/ledger"), kindEntry("hyp/cache", { dependent_kind: "hypothesis" })];
    vi.mocked(listUpstreamChanges).mockResolvedValue(list(rows));
    vi.mocked(setAside).mockImplementation(async (_scope, ref) =>
      asideAnswer(rows.find((e) => e.target_key === ref.key)!),
    );
    seed("writer");
    render(<UpstreamChangesPanel />);
    const step = await screen.findByRole("button", { name: U.rowNames.step(U.SET_ASIDE_TOO, 2, "hyp/ledger-latency") });
    expect(step).toHaveTextContent(U.forThese(U.SET_ASIDE_TOO, 2));
    await userEvent.click(step);
    expect(confirmAction).toHaveBeenCalledWith(asideConfirm("decisions/ledger", 2));
    expect(setAside).toHaveBeenCalledTimes(2);
    expect(await screen.findByText("2 set aside", { exact: false })).toBeInTheDocument();
  });

  it("lists a set-aside refusal in errorLine's words, never as a removed link", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([kindEntry("decisions/ledger")]));
    const refusal = new ApiError({ status: 404, code: "NOT_FOUND", message: "no live row under 'decisions/ledger'" });
    vi.mocked(setAside).mockRejectedValue(refusal);
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: asideName("decisions/ledger") }));
    expect(await screen.findByText(`decisions/ledger: ${errorLine(refusal)}`)).toBeInTheDocument();
    expect(screen.queryByText(`decisions/ledger: ${U.GONE_LINK}`)).toBeNull();
    expect(screen.getByText("0 set aside, 1 refused", { exact: false })).toBeInTheDocument();
  });

  it("prints a refuted upstream's note once its text is read, the group busy until then", async () => {
    let answer: (r: MemoryById) => void = () => {};
    vi.mocked(getMemoryById).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    vi.mocked(listUpstreamChanges).mockResolvedValue(
      list([kindEntry("decisions/ledger"), kindEntry("decisions/cache")]),
    );
    seed("viewer");
    render(<UpstreamChangesPanel />);
    const group = await screen.findByRole("region", { name: /hyp\/ledger-latency was refuted/ });
    expect(group).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByText(/^Rests on/)).toBeNull();
    await act(async () => answer(hypothesisRow("Ledger p99 stays under 50 ms")));
    expect(
      screen.getByText(
        'Rests on "Ledger p99 stays under 50 ms", refuted by exp/latency-run on 14 Dec. Does this still hold?',
      ),
    ).toBeInTheDocument();
    expect(group).not.toHaveAttribute("aria-busy");
    // One read for the upstream both rows rest on.
    expect(getMemoryById).toHaveBeenCalledTimes(1);
    expect(getMemoryById).toHaveBeenCalledWith("acme", "u-h", { omit_high_value: true });
  });

  it("names the upstream by its key when its text cannot be read", async () => {
    vi.mocked(getMemoryById).mockRejectedValue(new ApiError({ status: 404, code: "NOT_FOUND" }));
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([kindEntry("decisions/ledger")]));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    expect(
      await screen.findByText(
        "Rests on hyp/ledger-latency, refuted by exp/latency-run on 14 Dec. Does this still hold?",
      ),
    ).toBeInTheDocument();
  });

  it("keeps Set this aside too out of a viewer's reach", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([kindEntry("decisions/ledger")]));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    const aside = await screen.findByRole("button", { name: asideName("decisions/ledger") });
    expect(aside).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(aside);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(setAside).not.toHaveBeenCalled();
  });

  // Fails if a row whose premise holds again is offered Still holds or Set this aside too, or
  // no way back.
  it("words a premise that holds again and offers Keep set aside, then Restore, in place of the other settles", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([reinstatedEntry("decisions/ledger")]));
    seed("writer");
    const { container } = render(<UpstreamChangesPanel />);
    const group = await screen.findByRole("region", {
      name: "hyp/ledger-latency was reinstated on 16 Dec by alice; 2 memories rest on it",
    });
    expect(
      await within(group).findByText(
        'Rested on "Ledger p99 stays under 50 ms", which holds again since 16 Dec (alice). Bring this back?',
      ),
    ).toBeInTheDocument();
    expect(
      within(group)
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label") ?? b.textContent),
    ).toEqual([
      U.showOnly(2, 2, false),
      U.lineNames.openUpstream("hyp/ledger-latency"),
      keepName("decisions/ledger"),
      restoreName("decisions/ledger"),
      U.rowNames.edit("decisions/ledger"),
      U.rowNames.open("decisions/ledger"),
    ]);
    expect(screen.getByRole("button", { name: keepName("decisions/ledger") })).toHaveTextContent(U.KEEP_SET_ASIDE);
    expect(screen.getByRole("button", { name: restoreName("decisions/ledger") })).toHaveTextContent(U.RESTORE);
    // The change names no text the row stood behind: its step gives the count alone.
    expect(within(group).getByText("1 memory")).toBeInTheDocument();
    expect(within(group).queryByText(/^Stood behind/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a reinstated row and a refuted one share a step: its Keep set aside or Restore
  // would then answer the refuted row too.
  it("steps a reinstated row apart from a refuted one on the same upstream, each with its own settles", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(
      list([reinstatedEntry("decisions/ledger"), kindEntry("decisions/cache")]),
    );
    seed("writer");
    const { container } = render(<UpstreamChangesPanel />);
    const group = await screen.findByRole("region", { name: /hyp\/ledger-latency was reinstated/ });
    expect(within(group).getAllByText("1 memory")).toHaveLength(2);
    for (const label of [U.KEEP_SET_ASIDE, U.RESTORE, U.STILL_HOLDS, U.SET_ASIDE_TOO])
      expect(screen.queryByRole("button", { name: U.rowNames.step(label, 2, "hyp/ledger-latency") })).toBeNull();
    for (const name of [
      keepName("decisions/ledger"),
      restoreName("decisions/ledger"),
      U.rowNames.stillHolds("decisions/cache", "hyp/ledger-latency"),
      asideName("decisions/cache"),
    ])
      expect(screen.getByRole("button", { name })).toBeInTheDocument();
    for (const name of [
      U.rowNames.stillHolds("decisions/ledger", "hyp/ledger-latency"),
      asideName("decisions/ledger"),
      keepName("decisions/cache"),
      restoreName("decisions/cache"),
    ])
      expect(screen.queryByRole("button", { name })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks before Restore, then brings the row back and drops its entry", async () => {
    const rows = [reinstatedEntry("decisions/ledger"), reinstatedEntry("decisions/cache")];
    vi.mocked(listUpstreamChanges)
      .mockResolvedValueOnce(list(rows))
      .mockResolvedValue(list([rows[1]]));
    vi.mocked(restoreRow).mockResolvedValue(restoreAnswer(rows[0]));
    vi.mocked(confirmAction).mockResolvedValueOnce(false).mockResolvedValueOnce(false);
    seed("writer");
    render(<UpstreamChangesPanel />);
    // A cancel writes nothing; the step's confirm counts its rows.
    await userEvent.click(
      await screen.findByRole("button", { name: U.rowNames.step(U.RESTORE, 2, "hyp/ledger-latency") }),
    );
    expect(confirmAction).toHaveBeenLastCalledWith(restoreConfirm("decisions/ledger", 2));
    const restore = screen.getByRole("button", { name: restoreName("decisions/ledger") });
    await userEvent.click(restore);
    expect(confirmAction).toHaveBeenLastCalledWith(restoreConfirm("decisions/ledger", 1));
    expect(restoreRow).not.toHaveBeenCalled();
    await userEvent.click(restore);
    expect(restoreRow).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      { key: "decisions/ledger", memory_id: rows[0].ref, agent: "a", user_id: "-", session_id: "-" },
    );
    expect(setAside).not.toHaveBeenCalled();
    expect(linkEdge).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByText("decisions/ledger")).toBeNull());
    expect(screen.getByText("1 restored", { exact: false })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Open decisions/cache" })).toHaveFocus());
  });

  it("keeps a row set aside by re-affirming its edge, and asks first over a step", async () => {
    const rows = [reinstatedEntry("decisions/ledger"), reinstatedEntry("decisions/cache")];
    vi.mocked(listUpstreamChanges)
      .mockResolvedValueOnce(list(rows))
      .mockResolvedValue(list([rows[1]]));
    vi.mocked(linkEdge).mockResolvedValue(settled(rows[0]));
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: keepName("decisions/ledger") }));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(linkEdge).toHaveBeenCalledWith("acme", {
      namespace: "team",
      from_key: "decisions/ledger",
      to_key: "hyp/ledger-latency",
      relation: "depends_on",
      reaffirm: true,
    });
    expect(restoreRow).not.toHaveBeenCalled();
    expect(await screen.findByText("1 kept set aside", { exact: false })).toBeInTheDocument();
    // Two rows the settle memory does not hold.
    cleanup();
    const step = [reinstatedEntry("decisions/a"), reinstatedEntry("decisions/b")];
    vi.mocked(listUpstreamChanges).mockResolvedValue(list(step));
    render(<UpstreamChangesPanel />);
    const keepBoth = await screen.findByRole("button", {
      name: U.rowNames.step(U.KEEP_SET_ASIDE, 2, "hyp/ledger-latency"),
    });
    expect(keepBoth).toHaveTextContent(U.forThese(U.KEEP_SET_ASIDE, 2));
    expect(screen.getByRole("button", { name: U.rowNames.step(U.RESTORE, 2, "hyp/ledger-latency") })).toHaveTextContent(
      U.forThese(U.RESTORE, 2),
    );
    await userEvent.click(keepBoth);
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining(U.confirmOf("keepAside", step[0].upstream, 2, { rows: 2, others: 0 })),
    );
  });

  it("lists a restore refusal in errorLine's words, never as a removed link", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([reinstatedEntry("decisions/ledger")]));
    const refusal = new ApiError({ status: 404, code: "NOT_FOUND", message: "no live row under 'decisions/ledger'" });
    vi.mocked(restoreRow).mockRejectedValue(refusal);
    seed("writer");
    render(<UpstreamChangesPanel />);
    await userEvent.click(await screen.findByRole("button", { name: restoreName("decisions/ledger") }));
    expect(await screen.findByText(`decisions/ledger: ${errorLine(refusal)}`)).toBeInTheDocument();
    expect(screen.queryByText(`decisions/ledger: ${U.GONE_LINK}`)).toBeNull();
    expect(screen.getByText("0 restored, 1 refused", { exact: false })).toBeInTheDocument();
  });

  it("keeps Restore out of a viewer's reach", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([reinstatedEntry("decisions/ledger")]));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    const restore = await screen.findByRole("button", { name: restoreName("decisions/ledger") });
    expect(restore).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(restore);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(restoreRow).not.toHaveBeenCalled();
  });

  it("says when the server does not know the list yet", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([], { unknownKind: true }));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    expect(await screen.findByText(U.UNKNOWN_KIND)).toBeInTheDocument();
  });
});
