import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  getMySharingSummary,
  isAuthDisabled,
  listCodeRepos,
  listCollections,
  listMine,
  markNamespaceSeen,
  type CodeRepoSummary,
  type MyNamespaceEntry,
  type SharingSummary,
} from "../api";
import { useStore } from "../lib/state";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { Sharing } from "./Sharing";

// A collection the caller holds a grant on is listed apart, by its title, and opens in
// the Library: never among the namespaces, never counted as one.

const MINE: MyNamespaceEntry[] = [
  {
    namespace: "team",
    role: "admin",
    status: "active",
    visibility: "private",
    description: "",
    joined_at: null,
    is_new: false,
    kind: "memory",
  },
  {
    namespace: "col-r",
    role: "writer",
    status: "active",
    visibility: "private",
    description: "",
    joined_at: null,
    is_new: false,
    kind: "collection",
    title: "Research",
  },
];

const row = (namespace: string, role: string) => ({
  namespace,
  role,
  visibility: "private",
  member_count: 2,
  writes_7d: 1,
  recalls_7d: 1,
});

const SUMMARY: SharingSummary = {
  subject: "alice",
  org: "acme",
  window_days: 7,
  totals: { writes: 2, recalls: 2, cross_namespace_recalls: 0, namespaces: 2, agents: 0 },
  agents: [],
  agent_namespaces: [],
  namespaces: [row("team", "admin"), row("col-r", "writer")],
} as unknown as SharingSummary;

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMine: vi.fn(async () => MINE),
    listCodeRepos: vi.fn(async () => []),
    getMySharingSummary: vi.fn(async () => SUMMARY),
    isAuthDisabled: vi.fn(() => false),
    markNamespaceSeen: vi.fn(async () => undefined),
    listCollections: vi.fn(async () => ({
      collections: [{ namespace: "col-r", parent: "", personal: false, role: "writer", title: "Research" }],
      next_cursor: null,
    })),
  };
});

beforeEach(() => {
  invalidateShared();
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "alice", org: "acme", roles: ["WRITER"] },
    myNamespaces: MINE,
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    view: "sharing",
  });
});
afterEach(() => cleanup());

describe("Flow: collections", () => {
  it("lists a collection under Collections by title, apart from the namespaces and their count", async () => {
    render(<Sharing />);
    const heading = await screen.findByRole("heading", { name: "Collections" });
    const section = heading.closest("section") as HTMLElement;
    const open = await within(section).findByRole("button", { name: "Research" });
    // Where it sits is the link's description, filled in once the collection rows load.
    await waitFor(() => expect(open).toHaveAccessibleDescription("Documents"));
    const sharing = screen.getByRole("heading", { name: "What you're sharing" }).closest("section") as HTMLElement;
    expect(within(sharing).getByText("team")).toBeInTheDocument();
    expect(within(sharing).queryByText("col-r")).toBeNull();
    expect(screen.queryByText("col-r")).toBeNull();
    // One namespace is active; the collection is counted as a collection.
    await waitFor(() =>
      expect(screen.getByText("Active namespaces").parentElement).toHaveTextContent(/^Active namespaces\s*1$/),
    );
    expect(screen.getByText(/Totals span the 1 namespace and 1 collection you hold a grant on/)).toBeInTheDocument();
    fireEvent.click(open);
    expect(useStore.getState().view).toBe("knowledge");
    expect(new URLSearchParams(window.location.search).get("collection")).toBe("col-r");
  });

  it("counts only the collections when every grant is on one", async () => {
    vi.mocked(getMySharingSummary).mockResolvedValueOnce({
      ...SUMMARY,
      totals: { ...SUMMARY.totals, namespaces: 1 },
      namespaces: [row("col-r", "writer")],
    } as unknown as SharingSummary);
    render(<Sharing />);
    const totals = await screen.findByText(/^Totals span/);
    expect(totals.textContent).toMatch(/^Totals span the 1 collection you hold a grant on\./);
    // No namespace to count: no "Active namespaces 0" beside the collection's writes.
    expect(screen.queryByText("Active namespaces")).toBeNull();
    // No agent was active: Tool activity names no count, never "the 0 namespaces".
    expect(screen.queryByText(/across the/)).toBeNull();
    expect(screen.queryByText(/0 namespaces/)).toBeNull();
  });

  it("counts a repository's branches as one repository, not as namespaces", async () => {
    const branch = (namespace: string): MyNamespaceEntry => ({ ...MINE[0], namespace, role: "viewer", kind: "code" });
    vi.mocked(listMine).mockResolvedValueOnce([...MINE, branch("code-loom-main"), branch("code-loom-dev")]);
    vi.mocked(getMySharingSummary).mockResolvedValueOnce({
      ...SUMMARY,
      totals: { ...SUMMARY.totals, namespaces: 4 },
      namespaces: [...SUMMARY.namespaces, row("code-loom-main", "viewer"), row("code-loom-dev", "viewer")],
    } as unknown as SharingSummary);
    const repo = (namespace: string, branch: string) => ({ namespace, repo: "acme/loom", branch }) as CodeRepoSummary;
    vi.mocked(listCodeRepos).mockResolvedValueOnce([repo("code-loom-main", "main"), repo("code-loom-dev", "dev")]);
    render(<Sharing />);
    await waitFor(() =>
      expect(screen.getByText(/^Totals span/).textContent).toMatch(
        /^Totals span the 1 namespace, 1 repository and 1 collection you hold a grant on\./,
      ),
    );
    await waitFor(() =>
      expect(screen.getByText("Active namespaces").parentElement).toHaveTextContent(/^Active namespaces\s*1$/),
    );
  });

  it("tells two collections that look alike apart by their names", async () => {
    const twin = (namespace: string, title: string): MyNamespaceEntry => ({ ...MINE[1], namespace, title });
    vi.mocked(listMine).mockResolvedValueOnce([MINE[0], twin("col-a", "Research"), twin("col-b", "research ")]);
    vi.mocked(getMySharingSummary).mockResolvedValueOnce({
      ...SUMMARY,
      totals: { ...SUMMARY.totals, namespaces: 3 },
      namespaces: [row("team", "admin"), row("col-a", "writer"), row("col-b", "writer")],
      agent_namespaces: ["team", "col-a", "col-b"].map((namespace) => ({
        agent: "claude-code",
        namespace,
        writes: 1,
        recalls: 1,
        cross_namespace_recalls: 0,
      })),
    } as unknown as SharingSummary);
    useStore.setState({ myNamespaces: [MINE[0], twin("col-a", "Research"), twin("col-b", "research ")] });
    vi.mocked(listCollections).mockResolvedValueOnce({ collections: [], next_cursor: null });
    render(<Sharing />);
    const section = (await screen.findByRole("heading", { name: "Collections" })).closest("section") as HTMLElement;
    expect(await within(section).findByRole("button", { name: "Research (col-a)" })).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: /^research\s+\(col-b\)$/ })).toBeInTheDocument();
    // Tool activity counts them as collections, and names them the same way.
    fireEvent.click(screen.getByRole("button", { name: "Also show 2 collections" }));
    expect(screen.getByText("across the 1 namespace and 2 collections you can read")).toBeInTheDocument();
    expect(screen.getByText("collection Research (col-a)")).toBeInTheDocument();
    expect(screen.getByText(/^collection research\s+\(col-b\)$/)).toBeInTheDocument();
  });
});

describe("Flow: in your sessions", () => {
  const stored = (more: Partial<MyNamespaceEntry>) =>
    useStore.setState({ myNamespaces: [{ ...MINE[0], ...more }, MINE[1]] });
  const teamRow = async () => {
    const heading = await screen.findByRole("heading", { name: "What you're sharing" });
    const section = heading.closest("section") as HTMLElement;
    return within(section).getByText("team").closest(".rounded-xl") as HTMLElement;
  };
  const WORDING = /in your sessions|in this token's sessions/i;

  beforeEach(() => vi.mocked(markNamespaceSeen).mockReset().mockResolvedValue(undefined));

  it("a namespace not in your sessions says so and offers the action", async () => {
    stored({ in_sessions: false, is_new: true });
    render(<Sharing />);
    const team = await teamRow();
    expect(within(team).getByText("Not in your sessions.")).toBeInTheDocument();
    expect(within(team).getByRole("button", { name: "Take it up" })).toBeInTheDocument();
    // A collection is listed apart and says nothing of sessions.
    const collections = screen.getByRole("heading", { name: "Collections" }).closest("section") as HTMLElement;
    expect(within(collections).queryByText(WORDING)).toBeNull();
    // What a token inherits is its creator's to take up: the line names them, with no action.
    cleanup();
    stored({ in_sessions: false, inherited: true });
    render(<Sharing />);
    const inherited = await teamRow();
    expect(
      within(inherited).getByText("Not in this token's sessions: the person who made the token takes it up."),
    ).toBeInTheDocument();
    expect(within(inherited).queryByRole("button", { name: "Take it up" })).toBeNull();
  });

  it("after take-up it lists what reaches the session", async () => {
    stored({ in_sessions: false, is_new: true });
    render(<Sharing />);
    const team = await teamRow();
    fireEvent.click(within(team).getByRole("button", { name: "Take it up" }));
    expect(
      await within(team).findByText("In your sessions: its guide and pinned memories at session start."),
    ).toBeInTheDocument();
    expect(markNamespaceSeen).toHaveBeenCalledWith("acme", "team");
    expect(within(team).queryByRole("button", { name: "Take it up" })).toBeNull();
    // The stored row says so for every other reader, and the next list read is a fresh one.
    const row = useStore.getState().myNamespaces?.find((r) => r.namespace === "team");
    expect([row?.in_sessions, row?.is_new]).toEqual([true, false]);
    const reads = vi.mocked(listMine).mock.calls.length;
    await sharedMine("acme");
    expect(vi.mocked(listMine).mock.calls.length).toBe(reads + 1);
  });

  it("a null state prints neither line", async () => {
    stored({ in_sessions: null });
    render(<Sharing />);
    const team = await teamRow();
    expect(within(team).queryByText(WORDING)).toBeNull();
    expect(within(team).queryByRole("button", { name: "Take it up" })).toBeNull();
    // As a row from a server that serves no such field, and as no stored rows at all.
    cleanup();
    useStore.setState({ myNamespaces: null });
    render(<Sharing />);
    expect(within(await teamRow()).queryByText(WORDING)).toBeNull();
    expect(screen.queryByRole("button", { name: "Take it up" })).toBeNull();
  });

  it("a failed read shows the page's error and no wording", async () => {
    stored({ in_sessions: false });
    vi.mocked(getMySharingSummary).mockRejectedValueOnce(new Error("the summary is down"));
    render(<Sharing />);
    expect(await screen.findByText(/^Couldn't load activity: the summary is down/)).toBeInTheDocument();
    expect(screen.queryByText(WORDING)).toBeNull();
    expect(screen.queryByRole("button", { name: "Take it up" })).toBeNull();
  });

  it("a failed take-up shows the error and keeps the line", async () => {
    stored({ in_sessions: false });
    vi.mocked(markNamespaceSeen).mockRejectedValueOnce(new Error("the visit was not recorded"));
    render(<Sharing />);
    const team = await teamRow();
    fireEvent.click(within(team).getByRole("button", { name: "Take it up" }));
    expect(await within(team).findByRole("alert")).toHaveTextContent(
      /^Couldn't take it up: the visit was not recorded/,
    );
    expect(within(team).getByText("Not in your sessions.")).toBeInTheDocument();
    await waitFor(() => expect(within(team).getByRole("button", { name: "Take it up" })).toBeEnabled());
    expect(useStore.getState().myNamespaces?.find((r) => r.namespace === "team")?.in_sessions).toBe(false);
  });
});

describe("Flow: the totals", () => {
  // The count includes searches that read the namespaces a person took up, so the note
  // that explains it names them beside the all-namespaces fan-out.
  it("the cross-namespace note names taken-up namespaces", async () => {
    render(<Sharing />);
    const note = await screen.findByText(/A cross-namespace recall is a search/);
    expect(note).toHaveTextContent(
      "A cross-namespace recall is a search that read more than the namespace it was addressed to: " +
        "all your own namespaces, or the ones you took up.",
    );
  });
});

describe("Flow: the figures of a shared namespace's use", () => {
  const agent = (name: string, more: object = {}) => ({
    agent: name,
    namespace: "team",
    writes: 3,
    recalls: 4,
    cross_namespace_recalls: 0,
    ...more,
  });
  const cells = (name: string) => {
    const tr = screen.getByText(name).closest("tr") as HTMLElement;
    return within(tr)
      .getAllByRole("cell")
      .map((c) => c.textContent);
  };
  const withAgents = (...rows: object[]) =>
    vi.mocked(getMySharingSummary).mockResolvedValueOnce({
      ...SUMMARY,
      totals: { ...SUMMARY.totals, agents: rows.length },
      agent_namespaces: rows,
    } as unknown as SharingSummary);
  const teamRow = async () => {
    const heading = await screen.findByRole("heading", { name: "What you're sharing" });
    return within(heading.closest("section") as HTMLElement)
      .getByText("team")
      .closest(".rounded-xl") as HTMLElement;
  };

  it("shows the median pack size and both taken-up sections by name", async () => {
    withAgents(
      agent("claude-code", {
        pack_tokens_p50: 1210,
        other_namespaces_tokens_max: 400,
        taken_up_memories_tokens_max: 0,
      }),
    );
    render(<Sharing />);
    await screen.findByText("claude-code");
    for (const [label, title] of [
      ["Pack size", /^Median size, in tokens, of the context packs this agent received in this namespace/],
      ["Taken up", /^Largest size, in tokens, of the two pack sections served from namespaces taken up/],
    ] as const) {
      expect(screen.getByRole("columnheader", { name: label })).toHaveAttribute("title", expect.stringMatching(title));
    }
    // After Fan-out: the size with a thousands separator, then both sections by name. Each
    // cell carries its column's label for the narrow layout.
    expect(cells("claude-code").slice(3, 6)).toEqual([
      "Fan-out0",
      "Pack size1,210",
      "Taken upother_namespaces 400 · taken_up_memories 0",
    ]);
  });

  it("a row with no figure says not recorded", async () => {
    // No pack of the agent recorded a size, and a server that answers no such field.
    withAgents(
      agent("codex", { pack_tokens_p50: null, other_namespaces_tokens_max: null, taken_up_memories_tokens_max: null }),
      agent("cursor"),
    );
    render(<Sharing />);
    await screen.findByText("codex");
    for (const name of ["codex", "cursor"]) {
      expect(cells(name).slice(4, 6)).toEqual(["Pack sizenot recorded", "Taken upnot recorded"]);
    }
  });

  it("prints the served figure beside the recalls", async () => {
    vi.mocked(getMySharingSummary).mockResolvedValueOnce({
      ...SUMMARY,
      namespaces: [{ ...row("team", "admin"), recalls_7d: 0, served_7d: 1234 }],
    } as unknown as SharingSummary);
    render(<Sharing />);
    const team = await teamRow();
    const served = within(team).getByText("1,234 served");
    expect(served).toHaveAttribute(
      "title",
      "Memories this namespace served to agents in the last 7 days, context packs included",
    );
    expect(served.previousElementSibling).toHaveTextContent("0 recalls");
    expect(screen.getByText(/Served counts each memory an agent's read returned from a namespace/)).toHaveTextContent(
      "context packs included, so a namespace that reaches sessions through packs shows served memories with no recall.",
    );
  });

  it("a namespace row with no served figure says not recorded", async () => {
    // The read failed (null), and a server that answers no such field.
    for (const more of [{ served_7d: null }, {}]) {
      vi.mocked(getMySharingSummary).mockResolvedValueOnce({
        ...SUMMARY,
        namespaces: [{ ...row("team", "admin"), ...more }],
      } as unknown as SharingSummary);
      render(<Sharing />);
      const team = await teamRow();
      expect(within(team).getByText("served: not recorded")).toBeInTheDocument();
      expect(within(team).queryByText(/\d served/)).toBeNull();
      cleanup();
    }
    // A namespace that served nothing is a number.
    vi.mocked(getMySharingSummary).mockResolvedValueOnce({
      ...SUMMARY,
      namespaces: [{ ...row("team", "admin"), served_7d: 0 }],
    } as unknown as SharingSummary);
    render(<Sharing />);
    expect(within(await teamRow()).getByText("0 served")).toBeInTheDocument();
  });
});

describe("Flow: nothing yet", () => {
  const EMPTY = {
    ...SUMMARY,
    totals: { ...SUMMARY.totals, namespaces: 0, agents: 0 },
    namespaces: [],
  } as unknown as SharingSummary;

  it("points to the picker's link to public namespaces", async () => {
    vi.mocked(getMySharingSummary).mockResolvedValueOnce(EMPTY);
    render(<Sharing />);
    expect(
      await screen.findByText(/join a public namespace from the namespace picker → Find public namespaces to join —/),
    ).toBeInTheDocument();
  });

  it("names no picker with auth off, where the header has none", async () => {
    vi.mocked(getMySharingSummary).mockResolvedValueOnce(EMPTY);
    vi.mocked(isAuthDisabled).mockReturnValue(true);
    try {
      render(<Sharing />);
      expect(await screen.findByText(/or you join a public namespace — the cross-tool flow/)).toBeInTheDocument();
      expect(screen.queryByText(/namespace picker/)).toBeNull();
    } finally {
      vi.mocked(isAuthDisabled).mockReturnValue(false);
    }
  });
});
