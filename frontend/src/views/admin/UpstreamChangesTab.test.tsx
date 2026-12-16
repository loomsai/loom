// The Review queue's Upstream changes tab: its groups and steps, the settle actions a role
// may use, a settle's answer and the re-list after it.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import {
  linkEdge,
  listUpstreamChanges,
  type UpstreamChange,
  type UpstreamEntry,
  type UpstreamList,
} from "../../api/upstream";
import { confirmAction } from "../../components/ConfirmDialog";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import * as U from "../../lib/upstream";
import { axeViolations } from "../../test/axe";
import { UpstreamChangesPanel } from "./UpstreamChangesTab";

vi.mock("../../api/upstream", () => ({ listUpstreamChanges: vi.fn(), linkEdge: vi.fn(), countDependents: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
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

beforeEach(() => {
  resetNamespaceRoleCache();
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

  it("says when the server does not know the list yet", async () => {
    vi.mocked(listUpstreamChanges).mockResolvedValue(list([], { unknownKind: true }));
    seed("viewer");
    render(<UpstreamChangesPanel />);
    expect(await screen.findByText(U.UNKNOWN_KIND)).toBeInTheDocument();
  });
});
