import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MyNamespaceEntry, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { SENSITIVE_LABEL } from "../lib/format";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";
import { must } from "../test/must";

// While a search is active the Memories view asks memory.search with `explain: true` (so
// the per-hit evidence rides above the excerpt k) and puts each ranked hit's similarity and
// score in its row's meta line and a "Why this result" button after it, whose popover holds
// the breakdown. The count is the toolbar's alone: no summary line, no "Results" heading.

const entry = (memory_key: string): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  version_text: "1",
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "claude-desktop",
  user_id: "user",
  session_id: "one",
  value: `value of ${memory_key}`,
});

// A ranked hit as the server names its row: writer in full and the revision it was read at.
const writer = { agent: "claude-desktop", user_id: "user", session_id: "one", version: 1, version_text: "1" };

// The lead-in over an answer's notes, and two notes as the server words them.
const MISSING = "Part of this answer is missing:";
const RERANK = "rerank: input_order_kept (ReadTimeout)";
const LEXICAL = "memory.search: lexical_leg_skipped (TimeoutError)";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    // The page list answers the feed; a `contains` list (the keyword half of a search)
    // answers nothing unless a test says otherwise.
    listMemories: vi.fn(async (_id: unknown, _limit?: number, opts?: { contains?: string }) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    ),
    bulkGetMemories: vi.fn(async () => ({ results: {}, missing: [] })),
    // The selection's review: a test that previews fails on a call it did not expect.
    applyMemories: vi.fn(async () => {
      throw new Error("no preview was expected");
    }),
    getMemory: vi.fn(),
    listConflicts: vi.fn(async () => ({ rows: [] })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
    searchMemory: vi.fn(async () => ({
      results: [
        {
          ...writer,
          memory_key: "coffee_pref",
          memory_type: "semantic",
          content_excerpt: "prefers oat milk in coffee",
          distance: 0.3,
          similarity: 0.7,
          rank_score: 0.8,
          confidence: 0.9,
          explanation: "fact hit from namespace alice; similarity=0.70; rank_score=0.80; mode=hybrid",
          score_components: { rank_score: 0.8, semantic: 0.7, key_match_boost_effective: 0.1 },
        },
      ],
      embedding_model: "fake",
    })),
  };
});
import { applyMemories, bulkGetMemories, conflictKeys, getMemory, listMemories, searchMemory } from "../api";

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const admin: WhoAmI = {
  authenticated: true,
  subject: "a@example.com",
  org: "dev",
  roles: ["ADMIN"],
  namespaces: ["alice"],
};

describe("Recent search why-line", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("sends explain:true and renders the ranking terms under the ranked hit", async () => {
    render(<Recent />);
    await waitFor(() => expect(listMemories).toHaveBeenCalled());
    await screen.findByText("coffee_pref");

    await userEvent.type(screen.getByLabelText("Search memories"), "milk");

    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    const [, query, opts] = must(vi.mocked(searchMemory).mock.calls.at(-1), "last searchMemory call");
    expect(query).toBe("milk");
    expect(opts).toMatchObject({ top_k: 50, explain: true, legs: ["memory"], bodies: "excerpt" });

    // The hit that did not match carries no button and no score; the ranked one shows its
    // scores inside its open button, so they open the row and are read with it.
    const button = await screen.findByRole("button", { name: "Why this result" });
    expect(screen.getAllByRole("button", { name: "Why this result" })).toHaveLength(1);
    expect(screen.queryByTestId("search-why")).toBeNull();
    expect(button.closest("[data-memory-key]")).toHaveAttribute("data-memory-key", "coffee_pref");
    const scores = screen.getAllByTestId("search-score");
    expect(scores).toHaveLength(1);
    expect(scores[0]).toHaveTextContent("similarity 0.70 · score 0.80");
    const open = screen.getByRole("button", { name: "coffee_pref" });
    expect(open).toContainElement(scores[0]);
    // jsdom drops the space that ends the similarity's own span; list-pages.spec.ts checks the
    // description a browser gives.
    expect(open).toHaveAccessibleDescription(/similarity 0\.70 · ?score 0\.80/);
    await userEvent.click(button);
    const why = await screen.findByTestId("search-why");
    expect(why).toHaveTextContent("#1");
    expect(why).toHaveTextContent("similarity 0.70");
    expect(why).toHaveTextContent("semantic +0.70");
    expect(why).toHaveTextContent("key match +0.10");
    // One count, in the toolbar; no summary line or Results heading on screen.
    expect(screen.getByLabelText("Search and filters")).toHaveTextContent("1 match");
    expect(screen.queryByRole("heading", { name: /Results/ })).toBeNull();
  });

  // A marker from an instruction-file line or a rules PR names one memory by its id: it is
  // listed by the marker, never ranked as words.
  const MARKER = "loom:0123456789ab.9e1c22ab";

  it("a pasted marker lists its memory", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.marker
        ? { entries: [entry("rules/pnpm")], total: 1, today: 0, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("coffee_pref");
    fireEvent.change(screen.getByLabelText("Search memories"), { target: { value: `  ${MARKER} ` } });
    expect(await screen.findByText("rules/pnpm")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("coffee_pref")).toBeNull());
    const opts = vi.mocked(listMemories).mock.calls.at(-1)?.[2];
    expect(opts).toMatchObject({ marker: MARKER });
    expect(opts?.contains).toBeUndefined();
    expect(vi.mocked(listMemories).mock.calls.some(([, , o]) => o?.contains)).toBe(false);
    expect(searchMemory).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Search and filters")).toHaveTextContent("1 match");
  });

  it("a marker with no memory shows the namespace text", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.marker
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("coffee_pref");
    fireEvent.change(screen.getByLabelText("Search memories"), { target: { value: MARKER } });
    expect(await screen.findByText("No memory in alice carries this marker.")).toBeInTheDocument();
    expect(
      screen.getByText("It may be in another namespace you can read; switch namespace and paste the marker again."),
    ).toBeInTheDocument();
    expect(searchMemory).not.toHaveBeenCalled();
    // The filtered state's "nothing matches" is not said beside it.
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();
  });

  it("a replica that ignores the marker searches it as words", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => ({
      entries: [entry("coffee_pref"), entry("tea_pref")],
      total: 2,
      today: 2,
      truncated: false,
      ...(opts?.marker ? { ignored_args: ["marker"] } : {}),
    }));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    fireEvent.change(screen.getByLabelText("Search memories"), { target: { value: MARKER } });
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    expect(vi.mocked(searchMemory).mock.calls.at(-1)?.[1]).toBe(MARKER);
    expect(screen.queryByText("No memory in alice carries this marker.")).toBeNull();
  });
});

describe("Recent search with one key written by two sessions", () => {
  const written = (session_id: string, over: Partial<MemoryListEntry> = {}): MemoryListEntry => ({
    ...entry("deploy_note"),
    user_id: "user",
    session_id,
    value: `note of session ${session_id}`,
    ...over,
  });
  const ranked = (session_id: string, over: Record<string, unknown> = {}) => ({
    memory_key: "deploy_note",
    memory_type: "semantic",
    content_excerpt: `note of session ${session_id}`,
    distance: 0.3,
    similarity: 0.7,
    rank_score: 0.8,
    confidence: 0.9,
    agent: "claude-desktop",
    user_id: "user",
    session_id,
    version: 1,
    version_text: "1",
    use_guidance: { next_step: "validate_lead", reasons: [] },
    ...over,
  });
  const feed = (...entries: MemoryListEntry[]) =>
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => ({
      entries: opts?.contains ? [] : entries,
      total: entries.length,
      today: entries.length,
      truncated: false,
    }));
  const search = async () => {
    render(<Recent />);
    await waitFor(() => expect(listMemories).toHaveBeenCalled());
    await userEvent.type(screen.getByLabelText("Search memories"), "deploy");
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
  };

  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
      // No row is open: a test that reads what a card opened reads its own click.
      inspectedMemoryKey: null,
      inspectedAgent: "",
      inspectedOwner: null,
      inspectedScope: null,
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("opens and selects a foreign hit's preview in its own namespace, not the page's", async () => {
    // The same key and writer in the page's namespace and in bob's: the ranked hit is bob's.
    const home = written("one", { value: "home note" });
    const away = written("one", { value: "bob note", version: 2, version_text: "2" });
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => {
      const bob = (id as { namespace: string }).namespace === "bob";
      return {
        entries: opts?.contains ? [] : [bob ? away : home],
        total: 1,
        today: 1,
        truncated: false,
      };
    });
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { namespace: "bob", version: 2, version_text: "2" })],
      embedding_model: "fake",
    } as never);
    useStore.setState({ myNamespaces: [row("alice", "admin"), row("bob", "writer")] });
    await search();

    const open = await screen.findByRole("button", { name: /deploy_note/ });
    await screen.findByText("bob note");
    await userEvent.click(open);
    expect(useStore.getState().inspectedScope).toEqual({ namespace: "bob", exact: true });
  });

  it("marks only the opened row active when two namespaces hold the same key, agent, user and session", async () => {
    const home = written("one", { value: "home note", status: "conflicted" });
    const away = written("one", { value: "bob note", version: 2, version_text: "2" });
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => ({
      entries: opts?.contains ? [] : [(id as { namespace: string }).namespace === "bob" ? away : home],
      total: 1,
      today: 1,
      truncated: false,
    }));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one"), ranked("one", { namespace: "bob", version: 2, version_text: "2" })],
      embedding_model: "fake",
    } as never);
    // The page namespace's row is conflicted; bob's row of that key is not.
    useStore.setState({ myNamespaces: [row("alice", "admin"), row("bob", "writer")] });
    await search();

    await screen.findByText("bob note");
    const rows = await screen.findAllByRole("button", { name: /deploy_note/ });
    expect(rows).toHaveLength(2);
    await waitFor(() => expect(screen.getAllByText("Conflicted")).toHaveLength(1));
    await userEvent.click(rows[1]!);
    expect(useStore.getState().inspectedScope).toEqual({ namespace: "bob", exact: true });
    expect(document.querySelectorAll("[data-active]")).toHaveLength(1);
  });

  it("marks only the conflicted session's card when two sessions share a key", async () => {
    feed(written("one"), written("two", { status: "conflicted" }));
    vi.mocked(conflictKeys).mockResolvedValue(["deploy_note"]);
    render(<Recent />);
    await screen.findByText("note of session two");
    const cards = screen.getAllByRole("button", { name: "deploy_note" });
    expect(cards[0]).not.toHaveAccessibleDescription(/conflicts with/);
    expect(cards[1]).toHaveAccessibleDescription(/conflicts with/);
    expect(conflictKeys).not.toHaveBeenCalled();
  });

  it("judges a ranked preview by its own status when another writer in the namespace holds the conflict", async () => {
    // Two writers hold the key in the page's namespace: session two's row is conflicted,
    // session one's is not, and only session one is ranked.
    feed(written("one"), written("two", { status: "conflicted" }));
    vi.mocked(searchMemory).mockResolvedValue({ results: [ranked("one")], embedding_model: "fake" } as never);
    vi.mocked(conflictKeys).mockResolvedValue(["deploy_note"]);
    await search();

    await screen.findByText("note of session one");
    expect(screen.queryByText("Conflicted")).toBeNull();
  });

  it("builds a foreign hit's bulk identity in its own namespace, and holds it to that namespace's role", async () => {
    const away = written("one", { value: "bob note", version: 2, version_text: "2" });
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => ({
      entries: opts?.contains || (id as { namespace: string }).namespace !== "bob" ? [] : [away],
      total: 1,
      today: 1,
      truncated: false,
    }));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { namespace: "bob", version: 2, version_text: "2" })],
      embedding_model: "fake",
    } as never);
    vi.mocked(getMemory).mockResolvedValue({ found: false } as never);
    // A writer in alice and a viewer in bob: the page may pin, bob's row may not be.
    useStore.setState({
      whoami: { ...admin, roles: [] },
      myNamespaces: [row("alice", "writer"), row("bob", "viewer")],
    });
    await search();
    const box = await screen.findByLabelText("Select deploy_note");
    await userEvent.click(box);
    await userEvent.click(await screen.findByRole("button", { name: "Pin" }));
    await waitFor(() => expect(screen.getByLabelText("Select deploy_note")).not.toBeChecked());
    expect(getMemory).not.toHaveBeenCalled();

    // The same selection as a writer in bob reads the row in bob.
    // A role change runs the search again; select once it has answered, or its rows reset the selection.
    act(() => useStore.setState({ myNamespaces: [row("alice", "writer"), row("bob", "writer")] }));
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByText(/finding related/)).toBeNull());
    await userEvent.click(screen.getByLabelText("Select deploy_note"));
    // The first bulk pin may still be settling: a click while it is busy does nothing.
    await waitFor(() => expect(screen.getByRole("button", { name: "Pin" })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: "Pin" }));
    await waitFor(() => expect(getMemory).toHaveBeenCalled());
    expect(getMemory).toHaveBeenCalledWith(expect.objectContaining({ namespace: "bob" }), "deploy_note");
  });

  // Fails when a ticked hit of a namespace the caller cannot write is sent in a preview:
  // its refusal would take every other writer's preview with it.
  it("reviews a foreign hit its namespace's role cannot write as refused, and sends no call for it", async () => {
    const away = written("one", { value: "bob note", version: 2, version_text: "2" });
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => ({
      entries: opts?.contains || (id as { namespace: string }).namespace !== "bob" ? [] : [away],
      total: 1,
      today: 1,
      truncated: false,
    }));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { namespace: "bob", version: 2, version_text: "2" })],
      embedding_model: "fake",
    } as never);
    useStore.setState({
      whoami: { ...admin, roles: [] },
      myNamespaces: [row("alice", "writer"), row("bob", "viewer")],
    });
    await search();
    await userEvent.click(await screen.findByLabelText("Select deploy_note"));
    await userEvent.click(await screen.findByRole("button", { name: "Delete…" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete 1 memory" }, { timeout: 5000 });
    fireEvent.change(within(dialog).getByLabelText("Reason"), { target: { value: "stale" } });
    await userEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    expect(await within(dialog).findByText(/^Refused: Needs writer on bob/)).toBeInTheDocument();
    expect(within(dialog).getByRole("status")).toHaveTextContent("1 selected: 0 will be deleted, 1 refused");
    expect(applyMemories).not.toHaveBeenCalled();
  });

  // Fails when a hit of a namespace where the server decides (a `*` claim that names no
  // grant there) is called refused without the server being asked.
  it("previews a foreign hit whose namespace's role the server decides", async () => {
    const away = written("one", { value: "bob note", version: 2, version_text: "2" });
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => ({
      entries: opts?.contains || (id as { namespace: string }).namespace !== "bob" ? [] : [away],
      total: 1,
      today: 1,
      truncated: false,
    }));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { namespace: "bob", version: 2, version_text: "2" })],
      embedding_model: "fake",
    } as never);
    vi.mocked(applyMemories).mockResolvedValueOnce({
      dry_run: true,
      matched: 1,
      applied: 0,
      would_apply: 1,
      refused: 0,
      noop: 0,
      failed: 0,
      truncated: false,
      rows: [{ memory_key: "deploy_note", status: "would_apply", version_text: "2", detail: "" }],
    });
    useStore.setState({
      whoami: { ...admin, roles: [], namespaces: ["*"] },
      myNamespaces: [row("alice", "writer")],
    });
    await search();
    await userEvent.click(await screen.findByLabelText("Select deploy_note"));
    await userEvent.click(await screen.findByRole("button", { name: "Delete…" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete 1 memory" }, { timeout: 5000 });
    fireEvent.change(within(dialog).getByLabelText("Reason"), { target: { value: "stale" } });
    await userEvent.click(within(dialog).getByRole("button", { name: "Preview" }));
    expect(await within(dialog).findByText("Will delete")).toBeInTheDocument();
    expect(applyMemories).toHaveBeenCalledExactlyOnceWith(
      { org: "dev", namespace: "bob" },
      expect.objectContaining({ agent: "claude-desktop", target: { keys: ["deploy_note"] }, dry_run: true }),
    );
  });

  it("keeps both rows of the key on screen and gives the guidance to the ranked one only", async () => {
    // Both rows hold the typed word, so both stay; only session one's was ranked.
    const both = [written("one"), written("two")];
    vi.mocked(listMemories).mockResolvedValue({ entries: both, total: 2, today: 2, truncated: false });
    vi.mocked(searchMemory).mockResolvedValue({ results: [ranked("one")], embedding_model: "fake" } as never);
    await search();

    await screen.findByText("note of session one");
    expect(screen.getByText("note of session two")).toBeInTheDocument();
    const why = await screen.findAllByRole("button", { name: "Why this result" });
    expect(why).toHaveLength(2);
    const cardOf = (b: HTMLElement) => b.closest("[data-memory-key]") as HTMLElement;
    // The ranked row says why it was ranked; its namesake only that it holds the word.
    const ofSession = (text: string) => why.find((b) => cardOf(b).textContent?.includes(text)) as HTMLElement;
    await userEvent.click(ofSession("note of session two"));
    expect(await screen.findByTestId("search-why")).toHaveTextContent('Contains "deploy"');
    expect(screen.getByTestId("search-why")).not.toHaveTextContent("Suggested use");
    await userEvent.keyboard("{Escape}");
    await userEvent.click(ofSession("note of session one"));
    expect(await screen.findByTestId("search-why")).toHaveTextContent("Suggested use: validate lead");
    expect(screen.getAllByTestId("search-score")).toHaveLength(1);
  });

  // Fails when the Memories list shows a disputed definition only inside "Why this result".
  it("shows the chip on a ranked row's meta line", async () => {
    feed(written("one"));
    const use_guidance = {
      next_step: "clarify_dispute",
      reasons: ["dispute_unresolved"],
      dispute: "unresolved",
      definition_dispute: {
        state: "suspected",
        names: ["active user"],
        applies_to: {},
        others: [
          {
            memory_key: "definition/active-user-finance",
            memory_id: "m-2",
            content_sha256: "b".repeat(64),
            actor: "human:dana@example.com",
            term: "Active User",
            applies_to: {},
            body: "Signed in during the last 90 days.",
          },
        ],
        incomplete: false,
      },
    };
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { use_guidance })],
      embedding_model: "fake",
    } as never);
    await search();
    const card = (await screen.findByText("note of session one")).closest("[data-memory-key]") as HTMLElement;
    expect(await within(card).findByText("Disputed")).toBeInTheDocument();
    expect(within(card).getByTestId("search-score")).toBeInTheDocument();
    // The row holds the badge alone: the other definitions are behind "Why this result".
    expect(within(card).queryByRole("button", { name: /^Other definitions/ })).toBeNull();
    await userEvent.click(within(card).getByRole("button", { name: "Why this result" }));
    const why = await screen.findByTestId("search-why");
    expect(within(why).getByRole("button", { name: "Other definitions (1)" })).toBeInTheDocument();
  });

  it("keeps a ranked row visible but gives it no guidance or score when its revision is not the hit's", async () => {
    const oldVersion = "1800000000000000000";
    const newVersion = "1800000000000000002";
    expect(Number(oldVersion)).toBe(Number(newVersion));
    feed(written("one", { version: Number(newVersion), version_text: newVersion }));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { version: Number(oldVersion), version_text: oldVersion })],
      embedding_model: "fake",
    } as never);
    await search();

    await screen.findByText("note of session one");
    expect(screen.queryByRole("button", { name: "Why this result" })).toBeNull();
    expect(screen.queryByTestId("search-score")).toBeNull();
  });

  it("does the same for a hit or row that names no revision", async () => {
    for (const gone of ["hit", "row"] as const) {
      cleanup();
      feed(written("one", gone === "row" ? { version_text: undefined } : {}));
      vi.mocked(searchMemory).mockResolvedValue({
        results: [ranked("one", gone === "hit" ? { version_text: undefined } : {})],
        embedding_model: "fake",
      } as never);
      await search();
      await screen.findByText("note of session one");
      expect(screen.queryByTestId("search-score"), gone).toBeNull();
      expect(screen.queryByRole("button", { name: "Why this result" }), gone).toBeNull();
    }
  });

  it("ranks no loaded row of the key a hit without its writer names", async () => {
    feed(written("one"), written("two"));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { user_id: undefined, session_id: undefined })],
      embedding_model: "fake",
    } as never);
    await search();

    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText("note of session one")).toBeNull());
    expect(screen.queryByText("note of session two")).toBeNull();
    expect(screen.queryByTestId("search-score")).toBeNull();
  });

  it("gives a resolved incomplete hit's row its scores and guidance", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => ({
      entries: opts?.prefix ? [written("one")] : [],
      total: 1,
      today: 0,
      truncated: false,
      namespace_version: "1",
    }));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { user_id: undefined, session_id: undefined })],
      embedding_model: "fake",
    } as never);
    await search();

    await screen.findByText("note of session one");
    expect(await screen.findByTestId("search-score")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "Why this result" }));
    expect(await screen.findByTestId("search-why")).toHaveTextContent("Suggested use: validate lead");
  });

  it("keeps ranking in progress until a hit's writer is resolved, then shows the resolved row", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      if (opts?.prefix) {
        await gate;
        return { entries: [written("one")], total: 1, today: 0, truncated: false, namespace_version: "1" };
      }
      return { entries: opts?.contains ? [written("two")] : [], total: 1, today: 0, truncated: false };
    });
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { user_id: undefined, session_id: undefined })],
      embedding_model: "fake",
    } as never);
    await search();

    await screen.findByText("note of session two");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(screen.getByText(/finding related/)).toBeInTheDocument();
    expect(screen.queryByText("note of session one")).toBeNull();
    release();
    await screen.findByText("note of session one");
    await waitFor(() => expect(screen.queryByText(/finding related/)).toBeNull());
  });

  const gatedPrefix = (loaded: MemoryListEntry[], resolved: MemoryListEntry) => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      if (opts?.prefix) {
        await gate;
        return { entries: [resolved], total: 1, today: 0, truncated: false, namespace_version: "1" };
      }
      return { entries: opts?.contains ? [] : loaded, total: loaded.length, today: 0, truncated: false };
    });
    return release;
  };

  it("shows an already-held ranked row at once while another hit's preview is still read", async () => {
    const release = gatedPrefix([written("one"), written("two")], written("three"));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one"), ranked("three", { user_id: undefined, session_id: undefined })],
      embedding_model: "fake",
    } as never);
    await search();

    await waitFor(() => expect(screen.queryByText("note of session two")).toBeNull());
    expect(screen.getByText("note of session one")).toBeInTheDocument();
    expect(screen.getByText(/finding related/)).toBeInTheDocument();
    release();
    await screen.findByText("note of session three");
    await waitFor(() => expect(screen.queryByText(/finding related/)).toBeNull());
  });

  it("does not keep the unfiltered list while the only hit's preview is read", async () => {
    const release = gatedPrefix([written("two")], written("one"));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { user_id: undefined, session_id: undefined })],
      embedding_model: "fake",
    } as never);
    await search();

    await waitFor(() => expect(screen.queryByText("note of session two")).toBeNull());
    expect(screen.getByText(/finding related/)).toBeInTheDocument();
    release();
    await screen.findByText("note of session one");
  });

  it("shows neither the empty state nor the low-confidence note while a hit's preview is still read", async () => {
    const release = gatedPrefix([], written("one"));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("one", { user_id: undefined, session_id: undefined })],
      abstain: true,
      embedding_model: "fake",
    } as never);
    await search();

    await screen.findByText(/finding related/);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(screen.queryByText(/No memories match/)).toBeNull();
    expect(screen.queryByText(/Low confidence/)).toBeNull();
    release();
    await screen.findByText("note of session one");
    expect(screen.getByText(/Low confidence/)).toBeInTheDocument();
  });

  it("finds a ranked row's preview past pages the server caps below the page size", async () => {
    const all = [
      ...Array.from({ length: 10 }, (_, i) => written(`other${i}`)),
      written("one", { sensitivity: "high", version: 2, version_text: "2", value: null }),
      ...Array.from({ length: 4 }, (_, i) => written(`late${i}`)),
    ];
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      if (!opts?.prefix)
        return { entries: opts?.contains ? [] : [written("two")], total: 1, today: 0, truncated: false };
      const offset = opts.offset ?? 0;
      return {
        entries: all.slice(offset, offset + 10),
        total: all.length,
        today: 0,
        truncated: false,
        namespace_version: "1",
      };
    });
    vi.mocked(searchMemory).mockResolvedValue({ results: [ranked("one")], embedding_model: "fake" } as never);
    await search();
    expect(await screen.findByText(SENSITIVE_LABEL)).toBeInTheDocument();
  });

  it("reads the previews of several unseen hits a few at a time", async () => {
    const keys = Array.from({ length: 12 }, (_, i) => `hit${i}`);
    let running = 0;
    let peak = 0;
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      if (!opts?.prefix) return { entries: [], total: 0, today: 0, truncated: false };
      running++;
      peak = Math.max(peak, running);
      await new Promise((resolve) => setTimeout(resolve, 5));
      running--;
      return { entries: keys.map((k) => written(k)), total: 12, today: 0, truncated: false };
    });
    vi.mocked(searchMemory).mockResolvedValue({
      results: keys.map((k) => ranked(k)),
      embedding_model: "fake",
    } as never);
    await search();
    await screen.findByText(`note of session ${keys[11]}`);
    expect(peak).toBeLessThanOrEqual(4);
    expect(vi.mocked(listMemories).mock.calls.filter(([, , o]) => o?.prefix)).toHaveLength(12);
  });

  it("pages past a page whose rows the server read but no longer serves", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      if (!opts?.prefix)
        return { entries: opts?.contains ? [] : [written("two")], total: 1, today: 0, truncated: false };
      const offset = opts.offset ?? 0;
      const entries =
        offset === 0 ? [] : [written("one", { sensitivity: "high", version: 2, version_text: "2", value: null })];
      return {
        entries,
        rows_read: offset === 0 ? 10 : 1,
        total: 11,
        today: 0,
        truncated: offset === 0,
        namespace_version: "1",
      };
    });
    vi.mocked(searchMemory).mockResolvedValue({ results: [ranked("one")], embedding_model: "fake" } as never);
    await search();
    expect(await screen.findByText(SENSITIVE_LABEL)).toBeInTheDocument();
  });

  it("uses a list preview when an unloaded ranked writer's row becomes high sensitivity", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      const entries = opts?.prefix
        ? [written("one", { sensitivity: "high", version: 2, version_text: "2", value: null })]
        : opts?.contains
          ? []
          : [written("two")];
      return { entries, total: entries.length, today: 0, truncated: false };
    });
    vi.mocked(searchMemory).mockResolvedValue({ results: [ranked("one")], embedding_model: "fake" } as never);
    await search();
    expect(await screen.findByText(SENSITIVE_LABEL)).toBeInTheDocument();
    expect(listMemories).toHaveBeenCalledWith(
      expect.objectContaining({ user_id: "user", session_id: "one" }),
      expect.any(Number),
      expect.objectContaining({ agent: "claude-desktop", prefix: "deploy_note" }),
    );
    expect(bulkGetMemories).not.toHaveBeenCalled();
    expect(getMemory).not.toHaveBeenCalled();
    expect(screen.queryByText("note of session one")).toBeNull();
  });
  it("shows a ranked chunk's excerpt, which the server serves only when the search asks for one", async () => {
    // The real server clears `content_excerpt` on every hit under bodies "none".
    vi.mocked(searchMemory).mockImplementation((async (_id: unknown, _q: string, opts?: { bodies?: string }) => ({
      results: [
        ranked("one", {
          memory_key: "chunk:abc",
          source: "chunk",
          agent: undefined,
          user_id: undefined,
          session_id: undefined,
          content_excerpt: opts?.bodies === "none" ? "" : "the deploy runs at noon",
        }),
      ],
      embedding_model: "fake",
    })) as never);
    await search();

    expect(await screen.findByText("the deploy runs at noon")).toBeInTheDocument();
    // A chunk has no writer or revision, so it is neither a box nor part of Select All.
    expect(screen.queryByRole("checkbox", { name: "Select chunk:abc" })).toBeNull();
    expect(screen.queryByRole("checkbox", { name: /select all/i })).toBeNull();
  });

  it("leaves a chunk preview out of Select All beside a writable hit", async () => {
    feed(written("one"));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [
        ranked("one"),
        ranked("one", {
          memory_key: "chunk:abc",
          source: "chunk",
          agent: undefined,
          user_id: undefined,
          session_id: undefined,
          content_excerpt: "the deploy runs at noon",
        }),
      ],
      embedding_model: "fake",
    } as never);
    await search();

    await screen.findByText("the deploy runs at noon");
    await userEvent.click(screen.getByRole("checkbox", { name: "Select deploy_note" }));
    expect(screen.queryByRole("checkbox", { name: "Select chunk:abc" })).toBeNull();
    expect(screen.getByRole("checkbox", { name: "Select all 1 on this page" })).toBeInTheDocument();
  });

  it("joins a ranked hit to its listed row when both carry the placeholder writer", async () => {
    const shared = written("-", { agent: "-", user_id: "-", value: "namespace-wide note" });
    feed(shared);
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("-", { agent: "-", user_id: "-", content_excerpt: "namespace-wide note" })],
      embedding_model: "fake",
    } as never);
    await search();

    expect(await screen.findByRole("button", { name: "Why this result" })).toBeInTheDocument();
    expect(screen.getAllByText("namespace-wide note")).toHaveLength(1);
  });

  it("shows a rank-only hit that carries the placeholder writer", async () => {
    feed();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => ({
      entries: opts?.prefix ? [written("-", { agent: "-", user_id: "-", value: "namespace-wide note" })] : [],
      total: opts?.prefix ? 1 : 0,
      today: 0,
      truncated: false,
      namespace_version: "1",
    }));
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("-", { agent: "-", user_id: "-", content_excerpt: "" })],
      embedding_model: "fake",
    } as never);
    await search();

    expect(await screen.findByText("namespace-wide note")).toBeInTheDocument();
  });

  // A chunk preview names no writer, so the drawer could only read its key under the page's
  // namespace: the card opens nothing, from this namespace or another, and says so.
  it("opens no drawer for a chunk preview and says why; the fact hit beside it opens", async () => {
    feed(written("one"));
    const chunk = {
      source: "chunk",
      agent: undefined,
      user_id: undefined,
      session_id: undefined,
    };
    vi.mocked(searchMemory).mockResolvedValue({
      results: [
        ranked("one"),
        ranked("one", { ...chunk, memory_key: "chunk:s1:0", namespace: "bob", content_excerpt: "bob deploys at noon" }),
        ranked("one", { ...chunk, memory_key: "chunk:s2:4", content_excerpt: "alice deploys at one" }),
      ],
      embedding_model: "fake",
    } as never);
    useStore.setState({ myNamespaces: [row("alice", "admin"), row("bob", "writer")] });
    await search();

    await screen.findByText("bob deploys at noon");
    for (const key of ["chunk:s1:0", "chunk:s2:4"]) {
      const card = screen.getByRole("button", { name: key });
      expect(card).toHaveAttribute("aria-disabled", "true");
      expect(card).toHaveAccessibleDescription(/Preview only: this passage has no memory of its own to open\./);
      await userEvent.click(card);
      card.focus();
      await userEvent.keyboard("{Enter}");
      expect(useStore.getState().inspectedMemoryKey).toBeNull();
    }
    expect(getMemory).not.toHaveBeenCalled();
    // The fact hit opens as its writer's row, in the namespace it was read in.
    const fact = screen.getByRole("button", { name: "deploy_note" });
    expect(fact).not.toHaveAttribute("aria-disabled");
    await userEvent.click(fact);
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy_note",
      inspectedAgent: "claude-desktop",
      inspectedOwner: { user_id: "user", session_id: "one" },
      inspectedScope: { namespace: "alice", exact: true },
    });
  });

  // A namespace-wide row (`-`) and a shared one (`_shared`) name no writer to hold the read
  // to, so they open by key: in the namespace the hit was read in, never the page's.
  it.each([
    ["-", "namespace-wide note"],
    ["_shared", "shared note"],
  ])("opens another namespace's %s hit in that namespace", async (agent, value) => {
    const away = written("-", { agent, user_id: "-", value });
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => {
      const bob = (id as { namespace: string }).namespace === "bob" && !!opts?.prefix;
      return { entries: bob ? [away] : [], total: bob ? 1 : 0, today: 0, truncated: false, namespace_version: "1" };
    });
    vi.mocked(searchMemory).mockResolvedValue({
      results: [ranked("-", { agent, user_id: "-", namespace: "bob", content_excerpt: value })],
      embedding_model: "fake",
    } as never);
    useStore.setState({ myNamespaces: [row("alice", "admin"), row("bob", "writer")] });
    await search();

    await screen.findByText(value);
    await userEvent.click(screen.getByRole("button", { name: "deploy_note" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy_note",
      inspectedAgent: agent,
      inspectedScope: { namespace: "bob", exact: false },
    });
  });

  it.each([
    ["user", "-"],
    ["-", "one"],
    ["user", "one"],
  ])("opens only the selected row under agent - for user %s and session %s", async (user_id, session_id) => {
    feed(
      written("-", { agent: "-", user_id: "-", value: "namespace-wide note" }),
      written(session_id, { agent: "-", user_id, value: "personal note" }),
    );
    render(<Recent />);
    await userEvent.click(await screen.findByText("personal note"));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy_note",
      inspectedAgent: "-",
      inspectedOwner: { user_id, session_id },
      inspectedScope: { namespace: "alice", exact: true },
    });
    expect(document.querySelectorAll("[data-active]")).toHaveLength(1);
    await userEvent.click(screen.getByText("namespace-wide note"));
    expect(useStore.getState().inspectedOwner).toBeNull();
    expect(document.querySelectorAll("[data-active]")).toHaveLength(1);
  });

  it("opens the page's own namespace-wide row by key in the page's namespace", async () => {
    feed(written("-", { agent: "-", user_id: "-", value: "namespace-wide note" }));
    render(<Recent />);
    await userEvent.click(await screen.findByRole("button", { name: "deploy_note" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy_note",
      inspectedAgent: "-",
      inspectedOwner: null,
      inspectedScope: { namespace: "alice", exact: false },
    });
  });
});

describe("Recent search under a tag filter", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("asks the keyword half for the rows that pass the tag filter too", async () => {
    vi.mocked(listMemories).mockImplementation(async () => ({
      entries: [entry("coffee_pref")],
      total: 1,
      today: 0,
      truncated: false,
    }));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "tag:work coffee");
    await waitFor(() =>
      expect(
        vi.mocked(listMemories).mock.calls.some(([, , o]) => o?.contains === "coffee" && o.tags?.[0] === "work"),
      ).toBe(true),
    );
    // One ranked search for the query: the filter landing a moment later re-sends only the
    // keyword read, whose last call carries the tag.
    await new Promise((r) => setTimeout(r, 400));
    expect(vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "coffee")).toHaveLength(1);
    const keyword = vi.mocked(listMemories).mock.calls.filter(([, , o]) => o?.contains === "coffee");
    expect(keyword.at(-1)?.[2]?.tags).toEqual(["work"]);
  });
});

describe("Recent search after a local write", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("keeps the ranked hits on screen while a write ranks again, then shows the hits as they now are", async () => {
    let written = false;
    let answerRanked: (v: unknown) => void = () => {};
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [entry("milk_note")], total: 1, today: 0, truncated: false }
        : { entries: [entry("milk_note"), entry("oat_pref"), entry("old_pref")], total: 3, today: 0, truncated: false },
    );
    const hit = (memory_key: string) => ({
      ...writer,
      memory_key,
      memory_type: "semantic",
      content_excerpt: memory_key,
      distance: 0.3,
      similarity: 0.7,
      rank_score: 0.8,
      confidence: 0.9,
    });
    vi.mocked(searchMemory).mockImplementation(async () => {
      if (!written) return { results: [hit("oat_pref"), hit("old_pref")], embedding_model: "m" } as never;
      return new Promise((r) => (answerRanked = r)) as never;
    });
    render(<Recent />);
    await screen.findByText("old_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    await waitFor(() => expect(screen.getByLabelText("Search and filters")).toHaveTextContent("3 matches"));
    // A write here (old_pref deleted): the search runs again and its ranking is in flight.
    written = true;
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "milk")).toHaveLength(2));
    expect(screen.getByText("oat_pref")).toBeInTheDocument();
    // Its scoring stays while the new ranking reads.
    expect(screen.getAllByRole("button", { name: "Why this result" }).length).toBeGreaterThan(0);
    await act(async () => answerRanked({ results: [hit("oat_pref")], embedding_model: "m" }));
    await waitFor(() => expect(screen.queryByText("old_pref")).toBeNull());
    expect(screen.getByText("oat_pref")).toBeInTheDocument();
  });

  it("while a write ranks again, keeps no hit read from outside the page before the write", async () => {
    let written = false;
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => ({
      entries: [entry(opts?.prefix || "milk_note")],
      total: 1,
      today: 0,
      truncated: false,
    }));
    vi.mocked(searchMemory).mockImplementation(async () => {
      if (written) return new Promise(() => {}) as never;
      return {
        results: [
          {
            ...writer,
            memory_key: "far_pref",
            memory_type: "semantic",
            content_excerpt: "far_pref",
            distance: 0.3,
            similarity: 0.7,
          },
        ],
        embedding_model: "m",
      } as never;
    });
    render(<Recent />);
    await screen.findByText("milk_note");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    expect((await screen.findAllByText("far_pref")).length).toBeGreaterThan(0);
    // A write (far_pref may be gone): its copy from before the write is not drawn again.
    written = true;
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "milk")).toHaveLength(2));
    await waitFor(() => expect(screen.queryAllByText("far_pref")).toHaveLength(0));
    expect(screen.getAllByText("milk_note").length).toBeGreaterThan(0);
  });

  it("a failed re-rank that kept nothing still forgets its ranking for the next run", async () => {
    let phase = 0;
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.prefix
        ? { entries: [entry(opts.prefix)], total: 1, today: 0, truncated: false }
        : opts?.contains || phase < 2
          ? { entries: [entry("milk_note")], total: 1, today: 0, truncated: false }
          : { entries: [entry("milk_note"), entry("far_pref")], total: 2, today: 0, truncated: false },
    );
    vi.mocked(searchMemory).mockImplementation(async () => {
      if (phase === 1) throw new Error("search down");
      if (phase === 2) return new Promise(() => {}) as never;
      return {
        results: [
          {
            ...writer,
            memory_key: "far_pref",
            memory_type: "semantic",
            content_excerpt: "far_pref",
            distance: 0.3,
            similarity: 0.7,
          },
        ],
        embedding_model: "m",
      } as never;
    });
    render(<Recent />);
    await screen.findByText("milk_note");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    expect((await screen.findAllByText("far_pref")).length).toBeGreaterThan(0);
    const runs = () => vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "milk").length;
    // A write; the ranking fails, and far_pref (outside the page) is not kept.
    phase = 1;
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(runs()).toBe(2));
    await waitFor(() => expect(screen.queryAllByText("far_pref")).toHaveLength(0));
    // far_pref joins the page; another write ranks again and is still reading.
    phase = 2;
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(runs()).toBe(3));
    // The run's keyword read answers at once; let it draw before the negative check.
    await act(async () => {});
    expect(screen.queryAllByText("far_pref")).toHaveLength(0);
    expect(screen.getAllByText("milk_note").length).toBeGreaterThan(0);
  });

  it("says no memory matches the typed words, bare", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("milk_note")], total: 1, today: 0, truncated: false },
    );
    vi.mocked(searchMemory).mockResolvedValue({ results: [], embedding_model: "m" } as never);
    render(<Recent />);
    await screen.findByText("milk_note");
    await userEvent.type(screen.getByLabelText("Search memories"), "zebra");
    expect(await screen.findByText((_, el) => el?.textContent === "No memories match zebra")).toBeInTheDocument();
    // Its Clear takes the words too.
    await userEvent.click(screen.getAllByRole("button", { name: "Clear filters" }).at(-1) as HTMLElement);
    expect(screen.getByLabelText("Search memories")).toHaveValue("");
    expect(await screen.findByText("milk_note")).toBeInTheDocument();
  });

  // The row names the words the results were read for, not a retype whose search has not run.
  it("names the searched words until the retyped search answers", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("milk_note")], total: 1, today: 0, truncated: false },
    );
    vi.mocked(searchMemory).mockResolvedValue({ results: [], embedding_model: "m" } as never);
    render(<Recent />);
    await screen.findByText("milk_note");
    const box = screen.getByLabelText("Search memories");
    await userEvent.type(box, "zebra");
    const noMatch = (words: string) => (_: string, el: Element | null) =>
      el?.textContent === `No memories match ${words}`;
    expect(await screen.findByText(noMatch("zebra"))).toBeInTheDocument();
    fireEvent.change(box, { target: { value: "zzq" } });
    expect(screen.getByText(noMatch("zebra"))).toBeInTheDocument();
    expect(await screen.findByText(noMatch("zzq"))).toBeInTheDocument();
  });

  // Fails when a search with no strong match counts its nearest rows as matches beside the
  // note that says none matched.
  it("counts no match and the nearest rows when the search finds no strong match", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("milk_note")], total: 1, today: 0, truncated: false },
    );
    vi.mocked(searchMemory).mockResolvedValue({
      results: [
        {
          ...writer,
          memory_key: "milk_note",
          memory_type: "semantic",
          content_excerpt: "milk_note",
          similarity: 0.1,
          rank_score: 0.1,
        },
      ],
      abstain: true,
      embedding_model: "m",
    } as never);
    render(<Recent />);
    await screen.findByText("milk_note");
    await userEvent.type(screen.getByLabelText("Search memories"), "zebra");
    await waitFor(() => expect(screen.getByLabelText("Search and filters")).toHaveTextContent("0 matches · 1 nearest"));
    expect(screen.getByLabelText("Search and filters")).not.toHaveTextContent("1 match");
  });

  it("names the searched words in the low-confidence note until the retyped search answers", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("milk_note")], total: 1, today: 0, truncated: false },
    );
    vi.mocked(searchMemory).mockResolvedValue({
      results: [{ memory_key: "milk_note", memory_type: "semantic", similarity: 0.1, rank_score: 0.1 }],
      abstain: true,
      embedding_model: "m",
    } as never);
    render(<Recent />);
    await screen.findByText("milk_note");
    const box = screen.getByLabelText("Search memories");
    await userEvent.type(box, "zebra");
    const note = (words: string) => (_: string, el: Element | null) =>
      el?.tagName !== "STRONG" && (el?.textContent ?? "").startsWith(`Low confidence. No strong match for "${words}"`);
    expect((await screen.findAllByText(note("zebra"))).length).toBeGreaterThan(0);
    fireEvent.change(box, { target: { value: "zzq" } });
    expect(screen.getAllByText(note("zebra")).length).toBeGreaterThan(0);
    expect((await screen.findAllByText(note("zzq"))).length).toBeGreaterThan(0);
  });

  it("a search that failed outright brings none of its earlier ranked hits back on the next run", async () => {
    let phase = 0;
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? phase === 1
          ? { entries: [], total: 0, today: 0, truncated: false }
          : { entries: [entry("milk_note")], total: 1, today: 0, truncated: false }
        : { entries: [entry("milk_note"), entry("oat_pref")], total: 2, today: 0, truncated: false },
    );
    const hit = (memory_key: string) => ({
      ...writer,
      memory_key,
      memory_type: "semantic",
      content_excerpt: memory_key,
      distance: 0.3,
      similarity: 0.7,
      rank_score: 0.8,
      confidence: 0.9,
    });
    vi.mocked(searchMemory).mockImplementation(async () => {
      if (phase === 1) throw new Error("search down");
      if (phase === 2) return new Promise(() => {}) as never;
      return { results: [hit("oat_pref")], embedding_model: "m" } as never;
    });
    render(<Recent />);
    await screen.findByText("oat_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    await waitFor(() => expect(screen.getByLabelText("Search and filters")).toHaveTextContent("2 matches"));
    const runs = () => vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "milk").length;
    // A write; no keyword rows and the ranking fails: the search fails as a whole.
    phase = 1;
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(runs()).toBe(2));
    await waitFor(() => expect(screen.queryByText("milk_note")).toBeNull());
    // Another write: keyword rows again, the ranking still reading.
    phase = 2;
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(runs()).toBe(3));
    expect(await screen.findByText("milk_note")).toBeInTheDocument();
    expect(screen.queryByText("oat_pref")).toBeNull();
  });

  it("goes back to the keyword rows when the ranking after a write fails", async () => {
    let written = false;
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [entry("milk_note")], total: 1, today: 0, truncated: false }
        : { entries: [entry("milk_note"), entry("oat_pref")], total: 2, today: 0, truncated: false },
    );
    const hit = (memory_key: string) => ({
      ...writer,
      memory_key,
      memory_type: "semantic",
      content_excerpt: memory_key,
      distance: 0.3,
      similarity: 0.7,
      rank_score: 0.8,
      confidence: 0.9,
      score_components: { semantic: 0.7 },
    });
    vi.mocked(searchMemory).mockImplementation(async () => {
      if (written) throw new Error("search down");
      return { results: [hit("oat_pref")], embedding_model: "m" } as never;
    });
    render(<Recent />);
    await screen.findByText("oat_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    await waitFor(() => expect(screen.getByLabelText("Search and filters")).toHaveTextContent("2 matches"));
    written = true;
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "milk")).toHaveLength(2));
    await waitFor(() => expect(screen.queryByText("oat_pref")).toBeNull());
    expect(screen.getByText("milk_note")).toBeInTheDocument();
  });

  it.each([
    [false, "Search failed (The namespace is too large to search whole.)."],
    [true, "Ranked search failed (The namespace is too large to search whole.); showing the keyword matches only."],
  ])("says why a refused ranked search shows what it shows (keyword rows: %s)", async (keyword, line) => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? keyword
          ? { entries: [entry("milk_note")], total: 1, today: 0, truncated: false }
          : { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("milk_note"), entry("oat_pref")], total: 2, today: 0, truncated: false },
    );
    vi.mocked(searchMemory).mockRejectedValue(
      new ApiError({ status: 422, code: "SCOPE_TOO_LARGE", message: "The namespace is too large to search whole." }),
    );
    render(<Recent />);
    await screen.findByText("oat_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    expect(await screen.findByText(line)).toBeInTheDocument();
    expect(screen.queryByText("oat_pref")).toBeNull();
    if (keyword) expect(screen.getByText("milk_note")).toBeInTheDocument();
    else expect(screen.queryByText(/No memories match/)).toBeNull();
  });

  it("searches again after a write here, so a deleted or pinned hit shows as it now is", async () => {
    vi.mocked(listMemories).mockImplementation(async () => ({
      entries: [entry("coffee_pref")],
      total: 1,
      today: 0,
      truncated: false,
    }));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "milk")).toHaveLength(1));
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.filter(([, q]) => q === "milk")).toHaveLength(2));
  });
});

describe("Recent across a namespace switch", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("drops the old namespace's search results while the new one's search reads", async () => {
    const pending = new Promise<never>(() => {});
    vi.mocked(listMemories).mockImplementation(async (id, _limit, opts) => {
      const bob = (id as { namespace: string }).namespace === "bob";
      if (opts?.contains)
        return bob ? pending : { entries: [entry("alice_only")], total: 1, today: 0, truncated: false };
      return {
        entries: bob ? [entry("bob_row")] : [entry("coffee_pref"), entry("tea_pref")],
        total: 2,
        today: 0,
        truncated: false,
      };
    });
    vi.mocked(searchMemory).mockImplementation(async (id) => {
      if ((id as { namespace: string }).namespace === "bob") return pending;
      return { results: [], embedding_model: "fake" } as never;
    });
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    expect(await screen.findByText("alice_only")).toBeInTheDocument();
    act(() =>
      useStore.setState({
        identity: { org: "dev", namespace: "bob", agent: "loom-ui" },
        myNamespaces: [row("bob", "admin")],
      }),
    );
    await waitFor(() => expect(screen.queryByText("alice_only")).toBeNull());
  });

  // The agents seen in alice are not bob's: bob's first read sends the agent as typed.
  it("sends a typed agent as typed in the new namespace's first read", async () => {
    vi.mocked(listMemories).mockImplementation(async (id) => ({
      entries: (id as { namespace: string }).namespace === "bob" ? [] : [{ ...entry("bot_row"), agent: "bot" }],
      total: 1,
      today: 0,
      truncated: false,
    }));
    render(<Recent />);
    await screen.findByText("bot_row");
    await userEvent.type(screen.getByLabelText("Search memories"), "agent:Bot");
    const reads = (ns: string) =>
      vi
        .mocked(listMemories)
        .mock.calls.filter(([id, , o]) => (id as { namespace: string }).namespace === ns && !o?.contains);
    await waitFor(() => expect(reads("alice").at(-1)?.[2]?.agent).toBe("bot"));
    act(() =>
      useStore.setState({
        identity: { org: "dev", namespace: "bob", agent: "loom-ui" },
        myNamespaces: [row("bob", "admin")],
      }),
    );
    await waitFor(() => expect(reads("bob").length).toBeGreaterThan(0));
    expect(reads("bob")[0][2]?.agent).toBe("Bot");
  });

  it("clearing the box while a search reads gives the count back", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? new Promise<never>(() => {})
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("coffee_pref");
    const box = screen.getByLabelText("Search memories");
    await userEvent.type(box, "milk");
    await waitFor(() =>
      expect(vi.mocked(listMemories).mock.calls.some(([, , o]) => o?.contains === "milk")).toBe(true),
    );
    await userEvent.clear(box);
    const bar = screen.getByLabelText("Search and filters");
    await waitFor(() => expect(bar.querySelector("[aria-busy]")).toBeNull());
    expect(bar).toHaveTextContent("1–2 of 2");
  });

  it("shows no conflict chip from the old namespace when the key is also in the new one", async () => {
    vi.mocked(listMemories).mockImplementation(async (id) => ({
      entries: [{ ...entry("tea_pref"), status: id.namespace === "alice" ? "conflicted" : "active" }],
      total: 1,
      today: 0,
      truncated: false,
    }));
    render(<Recent />);
    await screen.findByText("tea_pref");
    await waitFor(() => expect(screen.getAllByText("Conflicted").length).toBeGreaterThan(0));
    act(() =>
      useStore.setState({
        identity: { org: "dev", namespace: "bob", agent: "loom-ui" },
        myNamespaces: [row("bob", "admin")],
      }),
    );
    await screen.findByText("tea_pref");
    expect(screen.queryByText("Conflicted")).toBeNull();
  });
});

describe("Recent search asks for what it can show", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("one character is not a query; two are", async () => {
    render(<Recent />);
    await waitFor(() => expect(listMemories).toHaveBeenCalled());
    const box = screen.getByLabelText("Search memories");
    fireEvent.change(box, { target: { value: "m" } });
    await new Promise((r) => setTimeout(r, 350));
    expect(searchMemory).not.toHaveBeenCalled();
    fireEvent.change(box, { target: { value: "mi" } });
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(1));
  });

  it("a retype before the answer aborts the stale search", async () => {
    let release: () => void = () => {};
    const signals: AbortSignal[] = [];
    vi.mocked(searchMemory).mockImplementation(async (_id, _q, opts) => {
      signals.push(must(opts?.signal, "search signal"));
      await new Promise<void>((r) => {
        release = r;
      });
      return { results: [], embedding_model: "fake" };
    });
    render(<Recent />);
    await waitFor(() => expect(listMemories).toHaveBeenCalled());
    const box = screen.getByLabelText("Search memories");
    fireEvent.change(box, { target: { value: "milk" } });
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(1));
    expect(signals[0].aborted).toBe(false);
    fireEvent.change(box, { target: { value: "milk oat" } });
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(2));
    expect(signals[0].aborted).toBe(true); // the first search is cancelled…
    expect(signals[1].aborted).toBe(false); // …the current one is not
    release();
  });
});

describe("Recent search finds every row that names the word", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
    // An earlier describe leaves searchMemory on a never-resolving implementation.
    vi.mocked(searchMemory).mockImplementation(async () => ({
      results: [
        {
          ...writer,
          memory_key: "coffee_pref",
          memory_type: "semantic",
          content_excerpt: "prefers oat milk in coffee",
          distance: 0.3,
          similarity: 0.7,
          rank_score: 0.8,
          confidence: 0.9,
          explanation: "fact hit; similarity=0.70",
          score_components: { rank_score: 0.8, semantic: 0.7 },
        },
      ],
      embedding_model: "fake",
    }));
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("puts the rows holding the text first, newest first, even outside the loaded page", async () => {
    // `azure_new` is in neither the loaded page nor the ranked top k — the row a ranked
    // search alone would never show.
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [entry("azure_new"), entry("coffee_pref")], total: 146, today: 1, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    // coffee_pref and tea_pref are ranked; azure_new holds the word and is not.
    const ranked = (key: string, similarity: number) => ({
      ...writer,
      memory_key: key,
      memory_type: "semantic",
      content_excerpt: "",
      distance: 0.3,
      similarity,
      rank_score: similarity + 0.1,
      confidence: 0.9,
    });
    vi.mocked(searchMemory).mockImplementation(async () => ({
      results: [ranked("coffee_pref", 0.7), ranked("tea_pref", 0.6)],
      embedding_model: "fake",
    }));
    render(<Recent />);
    await screen.findByText("coffee_pref");

    await userEvent.type(screen.getByLabelText("Search memories"), "Azure");

    await screen.findByText("azure_new");
    const kw = must(
      vi.mocked(listMemories).mock.calls.find((c) => c[2]?.contains),
      "keyword list call",
    );
    expect(kw[2]).toMatchObject({ contains: "Azure" });
    // A row that holds the text and was not ranked shows no score; the ranked rows do, the
    // one that holds the text too (coffee_pref) included.
    const scores = await screen.findAllByTestId("search-score");
    expect(scores.map((n) => n.closest("[data-memory-key]")?.getAttribute("data-memory-key")).sort()).toEqual([
      "coffee_pref",
      "tea_pref",
    ]);
    expect(screen.getAllByRole("button", { name: "Why this result" })).toHaveLength(3);
    await userEvent.click(screen.getAllByRole("button", { name: "Why this result" })[0]);
    expect(await screen.findByTestId("search-why")).toHaveTextContent('Contains "Azure"');
    // The toolbar's count says the keyword rows are the newest of more.
    expect(screen.getByText(/· the newest 2 of 146 holding "Azure"/).closest("[aria-live]")).not.toBeNull();
    // The keyword rows lead: the newest match is the first card.
    const keys = screen.getAllByText(/^(azure_new|coffee_pref|tea_pref)$/).map((n) => n.textContent);
    expect(keys[0]).toBe("azure_new");
  });

  it("paints the keyword rows before the ranked search answers", async () => {
    let answer: () => void = () => {};
    vi.mocked(searchMemory).mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = () =>
            resolve({
              results: [
                {
                  ...writer,
                  memory_key: "tea_pref",
                  memory_type: "semantic",
                  content_excerpt: "green tea",
                  distance: 0.3,
                  similarity: 0.7,
                  rank_score: 0.8,
                  confidence: 0.9,
                  explanation: "fact hit; similarity=0.70",
                  score_components: { rank_score: 0.8, semantic: 0.7 },
                },
              ],
              embedding_model: "fake",
            });
        }),
    );
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [entry("azure_new")], total: 1, today: 1, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("coffee_pref");

    await userEvent.type(screen.getByLabelText("Search memories"), "Azure");

    // The ranked search is still pending: the keyword row is already on screen.
    await screen.findByText("azure_new");
    expect(screen.getByText(/finding related/)).toBeInTheDocument();
    expect(screen.queryByText("tea_pref")).not.toBeInTheDocument();

    answer();
    await screen.findByText("tea_pref");
    await waitFor(() => expect(screen.queryByText(/finding related/)).not.toBeInTheDocument());
    const keys = screen.getAllByText(/^(azure_new|tea_pref)$/).map((n) => n.textContent);
    expect(keys).toEqual(["azure_new", "tea_pref"]);
  });

  it("a failed ranked search keeps the keyword rows", async () => {
    vi.mocked(searchMemory).mockRejectedValue(new Error("search down"));
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [entry("azure_new")], total: 1, today: 1, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("coffee_pref");

    await userEvent.type(screen.getByLabelText("Search memories"), "Azure");

    await screen.findByText("azure_new");
    await waitFor(() => expect(screen.queryByText(/finding related/)).not.toBeInTheDocument());
    expect(screen.getByText("azure_new")).toBeInTheDocument();
  });

  it("a failed keyword read leaves the ranked hits standing", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) => {
      if (opts?.contains) throw new Error("boom");
      return { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false };
    });
    render(<Recent />);
    await screen.findByText("coffee_pref");

    await userEvent.type(screen.getByLabelText("Search memories"), "milk");

    await userEvent.click(await screen.findByRole("button", { name: "Why this result" }));
    expect(await screen.findByTestId("search-why")).toHaveTextContent("similarity 0.70");
    // No row holds the word: the count is the ranked matches alone.
    expect(screen.getByText(/^\d+ match(es)?$/).closest("[aria-live]")).not.toBeNull();
  });
});

describe("Recent search with a hit that names no session", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("does not rank or show another user's loaded row of the same key", async () => {
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    vi.mocked(searchMemory).mockResolvedValueOnce({
      results: [
        {
          agent: "claude-desktop",
          user_id: "other",
          version: 1,
          version_text: "1",
          memory_key: "coffee_pref",
          memory_type: "semantic",
          content_excerpt: "prefers oat milk in coffee",
          distance: 0.3,
          similarity: 0.7,
          rank_score: 0.8,
          confidence: 0.9,
        },
      ],
      embedding_model: "fake",
    } as never);
    render(<Recent />);
    await screen.findByText("coffee_pref");

    await userEvent.type(screen.getByLabelText("Search memories"), "milk");
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());

    // The loaded row is user "user"'s; the hit is user "other"'s and is not resolved.
    await waitFor(() => expect(screen.queryByText("coffee_pref")).toBeNull());
    expect(screen.queryByText("tea_pref")).toBeNull();
  });
});

// Click UI's Select items carry no option role; they are addressed by value.
const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
const toolbar = () => screen.getByLabelText("Search and filters");
async function pickStatus(value: string) {
  await userEvent.click(within(toolbar()).getByRole("button", { name: "Status" }));
  await waitFor(() => expect(item(value)).not.toBeNull());
  await userEvent.click(item(value) as HTMLElement);
}

// The Status choice "Verified by another person": the page asks the search for the filter
// and shows that answer's rows alone. Nothing the server did not filter stands under it.
describe("Recent search under Verified by another person", () => {
  const hit = (memory_key: string, over: Record<string, unknown> = {}) => ({
    ...writer,
    memory_key,
    memory_type: "semantic",
    content_excerpt: `excerpt of ${memory_key}`,
    distance: 0.3,
    similarity: 0.7,
    rank_score: 0.8,
    confidence: 0.9,
    ...over,
  });
  const answer = (over: Record<string, unknown> = {}) =>
    ({ results: [hit("coffee_pref")], embedding_model: "fake", ...over }) as never;
  const keywordReads = () => vi.mocked(listMemories).mock.calls.filter(([, , opts]) => opts?.contains);
  const lastSearch = () => must(vi.mocked(searchMemory).mock.calls.at(-1), "last searchMemory call")[2];

  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    // The keyword read holds a row the filtered search does not: it must never show.
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [entry("tea_pref")], total: 1, today: 0, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    vi.mocked(searchMemory).mockImplementation(async () => answer());
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("the choice sends reviewed_only and hides keyword rows", async () => {
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    expect(lastSearch()).toMatchObject({ reviewed_only: true, top_k: 50, explain: true, legs: ["memory"] });
    // The ranked hit is the list; the row that only holds the word is not read or shown.
    expect(await screen.findByText("coffee_pref")).toBeInTheDocument();
    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match"));
    expect(screen.queryByText("tea_pref")).toBeNull();
    expect(keywordReads()).toHaveLength(0);
    expect(screen.getByText("Keyword matches are hidden while this filter is on")).toBeInTheDocument();
  });

  it("shows no count while the filtered search is on its way", async () => {
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");
    await waitFor(() => expect(toolbar()).toHaveTextContent("match"));
    // The filtered search is held: neither the unfiltered search's count nor the browse
    // range stands for a list that shows no row yet.
    let release: (value: never) => void = () => {};
    vi.mocked(searchMemory).mockImplementation(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    await pickStatus("reviewed");
    await waitFor(() => expect(lastSearch()).toMatchObject({ reviewed_only: true }));
    expect(toolbar()).not.toHaveTextContent(/match| of \d/);
    release(answer());
    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match"));
  });

  it("says the filter was not applied when the server ignored it and shows no row", async () => {
    vi.mocked(searchMemory).mockImplementation(async () => answer({ ignored_args: ["reviewed_only"] }));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    const notice = await screen.findByText("This server did not apply the filter.");
    expect(notice.closest("[role=status]")).toHaveTextContent(
      'Its search does not know "Verified by another person" yet.',
    );
    // No ranked row of the unfiltered answer is rendered, counted or selectable.
    expect(screen.queryByText("coffee_pref")).toBeNull();
    expect(screen.queryByText("tea_pref")).toBeNull();
    expect(toolbar()).not.toHaveTextContent("match");
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByText("No memory here was verified by another person")).toBeNull();
  });

  it("says reviews could not be checked and offers retry", async () => {
    vi.mocked(searchMemory).mockImplementationOnce(async () =>
      answer({ degraded: ["memory.search: review_check_rows_dropped (TimeoutError)"] }),
    );
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    const said = await screen.findByText("Reviews could not be checked, so no memory is shown.");
    expect(screen.queryByText("coffee_pref")).toBeNull();
    let release: (value: never) => void = () => {};
    vi.mocked(searchMemory).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    const calls = vi.mocked(searchMemory).mock.calls.length;
    await userEvent.click(within(must(said.parentElement, "notice")).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.length).toBe(calls + 1));
    expect(lastSearch()).toMatchObject({ reviewed_only: true });
    // The retry is held: the browse range from before the choice does not stand over a
    // list that shows no row.
    expect(toolbar()).not.toHaveTextContent(/match| of \d/);
    // Its answer is filtered, so its row shows.
    release(answer());
    expect(await screen.findByText("coffee_pref")).toBeInTheDocument();
    expect(screen.queryByText("Reviews could not be checked, so no memory is shown.")).toBeNull();
  });

  it("a failed filtered search says so and offers retry", async () => {
    vi.mocked(searchMemory).mockRejectedValueOnce(new Error("search down"));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    const said = await screen.findByText(/^Search failed/);
    expect(screen.queryByText("coffee_pref")).toBeNull();
    // The count reads as it does for a failed search without the choice.
    expect(toolbar()).toHaveTextContent("0 matches");
    const calls = vi.mocked(searchMemory).mock.calls.length;
    await userEvent.click(within(said).getByRole("button", { name: "Retry" }));
    // Retry runs the filtered search again; its answer's row shows.
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.length).toBe(calls + 1));
    expect(lastSearch()).toMatchObject({ reviewed_only: true });
    expect(await screen.findByText("coffee_pref")).toBeInTheDocument();
    expect(screen.queryByText(/^Search failed/)).toBeNull();
  });

  it("the empty state names the filter", async () => {
    vi.mocked(searchMemory).mockImplementation(async () => answer({ results: [] }));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    expect(await screen.findByText("No memory here was verified by another person")).toBeInTheDocument();
    expect(screen.queryByText("coffee_pref")).toBeNull();
    // A filtered answer with no hit is an answer: it is counted.
    expect(toolbar()).toHaveTextContent("0 matches");
    // Clearing the search keeps the choice, which then asks for a search.
    await userEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(await screen.findByText("Search to see the memories another person verified")).toBeInTheDocument();
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent("Verified by another person");
  });

  it("switching the choice runs the search again", async () => {
    // Unfiltered, the search ranks both rows; filtered, only the reviewed one.
    vi.mocked(searchMemory).mockImplementation(async (_id, _q, opts) =>
      answer({ results: opts?.reviewed_only ? [hit("coffee_pref")] : [hit("coffee_pref"), hit("tea_pref")] }),
    );
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");
    await waitFor(() => expect(toolbar()).toHaveTextContent("2 matches"));
    expect(lastSearch()).not.toHaveProperty("reviewed_only");
    const before = vi.mocked(searchMemory).mock.calls.length;

    await pickStatus("reviewed");
    // The unfiltered answer's rows leave at once, before the filtered search answers.
    expect(screen.queryByText("tea_pref")).toBeNull();
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.length).toBe(before + 1));
    expect(lastSearch()).toMatchObject({ reviewed_only: true });
    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match"));
    expect(screen.getByText("coffee_pref")).toBeInTheDocument();
    expect(screen.queryByText("tea_pref")).toBeNull();

    // And back: the filtered answer is not reused for the unfiltered list.
    await pickStatus("live");
    await waitFor(() => expect(vi.mocked(searchMemory).mock.calls.length).toBe(before + 2));
    expect(lastSearch()).not.toHaveProperty("reviewed_only");
    await waitFor(() => expect(toolbar()).toHaveTextContent("2 matches"));
  });

  it("shows the hit's writer's row when two writers share a key", async () => {
    // Two rows under one key: the writer's own, which another person verified, and another
    // session's, which nobody did. A third hit names no writer at all.
    const reviewed = { ...entry("shared_pref"), session_id: "two", value: "the reviewed value" };
    const other = { ...entry("shared_pref"), value: "the unreviewed value" };
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [other], total: 1, today: 0, truncated: false }
        : { entries: [other, reviewed, entry("tea_pref")], total: 3, today: 3, truncated: false },
    );
    vi.mocked(searchMemory).mockImplementation(async () =>
      answer({
        results: [
          hit("shared_pref", { session_id: "two" }),
          hit("tea_pref", { agent: undefined, user_id: undefined, session_id: undefined }),
        ],
      }),
    );
    render(<Recent />);
    await screen.findByText("the reviewed value");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match"));
    expect(screen.getByText("the reviewed value")).toBeInTheDocument();
    expect(screen.queryByText("the unreviewed value")).toBeNull();
    // A hit that names no writer could only be matched by its key: it is not shown.
    expect(screen.queryByText("tea_pref")).toBeNull();
    expect(keywordReads()).toHaveLength(0);
  });

  it("a search without the choice sends no reviewed_only", async () => {
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    expect(lastSearch()).not.toHaveProperty("reviewed_only");
    // The keyword half runs as it does for any search.
    await waitFor(() => expect(keywordReads().length).toBeGreaterThan(0));
    expect(screen.queryByText("Keyword matches are hidden while this filter is on")).toBeNull();
  });

  // Fails when an answer whose rows are withheld loses the note that says why.
  it("an unchecked review filter keeps its note", async () => {
    const dropped = "memory.search: review_check_rows_dropped (TimeoutError)";
    vi.mocked(searchMemory).mockImplementation(async () => answer({ degraded: [dropped] }));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    expect(await screen.findByText("Reviews could not be checked, so no memory is shown.")).toBeInTheDocument();
    const notes = must((await screen.findByText(MISSING)).closest<HTMLElement>("[role=status]"), "notes");
    expect(within(notes).getByText(dropped)).toBeInTheDocument();
    expect(screen.queryByText("coffee_pref")).toBeNull();
    expect(screen.queryByText("No memory here was verified by another person")).toBeNull();
  });

  // Fails when a filtered answer with a note and no hit reads as "nobody verified one".
  it("a filtered search with a note and no hit shows no empty state", async () => {
    vi.mocked(searchMemory).mockImplementation(async () => answer({ results: [], degraded: [RERANK] }));
    render(<Recent />);
    await screen.findByText("coffee_pref");
    await pickStatus("reviewed");
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    expect(await screen.findByText(RERANK)).toBeInTheDocument();
    await waitFor(() => expect(toolbar()).toHaveTextContent("0 matches"));
    expect(screen.queryByText("No memory here was verified by another person")).toBeNull();
  });
});

describe("Recent search with an answer that left something out", () => {
  const noMatch = (_: string, el: Element | null) => (el?.textContent ?? "").startsWith("No memories match");
  const ranked = (over: Record<string, unknown> = {}) =>
    ({
      results: [{ ...writer, memory_key: "coffee_pref", memory_type: "semantic", similarity: 0.7, rank_score: 0.8 }],
      embedding_model: "fake",
      ...over,
    }) as never;

  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [row("alice", "admin")],
      identity: { org: "dev", namespace: "alice", agent: "loom-ui" },
      view: "memories",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  // Fails when a search whose answer carries notes shows none, rewords one, or draws
  // them above the count.
  it("shows what a search's answer is missing under the toolbar", async () => {
    vi.mocked(searchMemory).mockImplementation(async () => ranked({ degraded: [RERANK, LEXICAL] }));
    render(<Recent />);
    await screen.findByText("tea_pref");
    expect(screen.queryByText(MISSING)).toBeNull();
    await userEvent.type(screen.getByLabelText("Search memories"), "pref");

    const notes = must((await screen.findByText(MISSING)).closest<HTMLElement>("[role=status]"), "notes");
    expect(
      within(notes)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([RERANK, LEXICAL]);
    expect(toolbar().compareDocumentPosition(notes) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The hit is still listed and counted.
    expect(screen.getByText("coffee_pref")).toBeInTheDocument();
    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match"));
  });

  // Fails when a partial answer with no hit says no memory matches.
  it("a degraded search with no hit shows the notes and never the empty state", async () => {
    vi.mocked(searchMemory).mockImplementation(async () => ranked({ results: [], degraded: [RERANK] }));
    render(<Recent />);
    await screen.findByText("tea_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "zebra");

    expect(await screen.findByText(RERANK)).toBeInTheDocument();
    await waitFor(() => expect(toolbar()).toHaveTextContent("0 matches"));
    expect(screen.queryByText(noMatch)).toBeNull();
    expect(screen.queryByText("tea_pref")).toBeNull();

    // The same search with a complete answer is the empty state.
    cleanup();
    vi.mocked(searchMemory).mockImplementation(async () => ranked({ results: [] }));
    render(<Recent />);
    await screen.findByText("tea_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "zebra");
    expect((await screen.findAllByText(noMatch)).length).toBeGreaterThan(0);
    expect(screen.queryByText(MISSING)).toBeNull();
  });

  // Fails when a partial answer under Recently deleted says that nothing was deleted.
  it("a degraded search under Recently deleted shows the notes and never the empty state", async () => {
    const gone = { ...entry("gone_pref"), tombstoned_at: new Date().toISOString() };
    vi.mocked(listMemories).mockImplementation(async (_id, _limit, opts) =>
      opts?.contains
        ? { entries: [], total: 0, today: 0, truncated: false }
        : opts?.include_tombstoned
          ? { entries: [gone], total: 1, today: 0, truncated: false }
          : { entries: [entry("coffee_pref"), entry("tea_pref")], total: 2, today: 2, truncated: false },
    );
    vi.mocked(searchMemory).mockImplementation(async () => ranked({ results: [], degraded: [RERANK] }));
    render(<Recent />);
    await screen.findByText("tea_pref");
    await pickStatus("deleted");
    await screen.findByText("gone_pref");
    await userEvent.type(screen.getByLabelText("Search memories"), "zebra");

    expect(await screen.findByText(RERANK)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("gone_pref")).toBeNull());
    expect(screen.queryByText("No recently deleted memories")).toBeNull();
  });

  // Fails when a search's notes stand over the browse list.
  it("the notes leave when the box is cleared", async () => {
    vi.mocked(searchMemory).mockImplementation(async () => ranked({ degraded: [RERANK] }));
    render(<Recent />);
    await screen.findByText("tea_pref");
    const box = screen.getByLabelText("Search memories");
    await userEvent.type(box, "pref");
    expect(await screen.findByText(RERANK)).toBeInTheDocument();
    await userEvent.clear(box);
    await waitFor(() => expect(screen.queryByText(MISSING)).toBeNull());
    expect(screen.queryByText(RERANK)).toBeNull();
    expect(await screen.findByText("tea_pref")).toBeInTheDocument();
  });
});
