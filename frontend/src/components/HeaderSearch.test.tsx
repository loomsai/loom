import { act, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { HeaderSearch } from "./HeaderSearch";
import { sharedMine } from "../lib/sharedReads";
import { listKnowledge, listMemories, searchMemory } from "../api";
import { ApiError } from "../lib/errors";

// The header search is a WAI-ARIA combobox: focus stays in the input while ↑↓ move the
// highlighted option, which the input names through aria-activedescendant.

const inspect = vi.fn();
const inspectProfile = vi.fn();
// What the empty box lists: the newest memories and the profile sections.
const written = vi.hoisted(() => ({
  agent: "a",
  user_id: "u",
  session_id: "s",
  namespace: "team",
  memory_type: "semantic",
}));
const catalog = vi.hoisted(() => ({
  recent: [] as Array<{ memory_key: string; agent: string }>,
  writerRows: [] as Array<Record<string, unknown>>,
  profile: [] as Array<{ label: string; value: string }>,
  docs: [] as Array<{ source_uri: string; title: string; tags: string[]; chunk_count: number }>,
  // When set, memory.search answers these hits instead of the two coffee ones.
  hits: null as null | Array<Record<string, unknown>>,
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(async (_id, _limit, opts) => {
      const entries = opts?.prefix ? catalog.writerRows : catalog.recent;
      return { entries, truncated: false, total: entries.length, namespace_version: "1" };
    }),
    listKnowledge: vi.fn(async () => ({ rows: catalog.docs })),
    listProfile: vi.fn(async () => ({ entries: catalog.profile })),
    browseNamespaces: vi.fn(async () => []),
    searchMemory: vi.fn(async () => ({
      results: catalog.hits ?? [
        { ...written, memory_key: "coffee/order", content_excerpt: "flat white" },
        { ...written, memory_key: "coffee/shop", content_excerpt: "corner cafe" },
      ],
    })),
  };
});
vi.mock("../lib/sharedReads", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/sharedReads")>();
  return { ...actual, sharedMine: vi.fn(async () => []) };
});

afterEach(() => vi.unstubAllGlobals());

beforeEach(() => {
  inspect.mockReset();
  inspectProfile.mockReset();
  catalog.recent = [];
  catalog.writerRows = [];
  catalog.profile = [];
  catalog.docs = [];
  catalog.hits = null;
  useStore.setState({
    identity: { org: "dev", namespace: "team", agent: "dashboard" },
    view: "memories",
    inspect,
    inspectProfile,
    whoami: null,
    myNamespaces: null,
    reachedNamespaces: [],
  });
});

describe("HeaderSearch", () => {
  it.each([false, true])("opens a legacy hit only when its writer is unique (ambiguous: %s)", async (ambiguous) => {
    catalog.hits = [{ agent: "a", memory_key: "legacy/note", content_excerpt: "old replica", version_text: "v1" }];
    const row = { ...written, memory_key: "legacy/note", version_text: "v1" };
    catalog.writerRows = ambiguous ? [row, { ...row, session_id: "another" }] : [row];
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.type(screen.getByRole("combobox", { name: "Search Loom" }), "legacy");
    const option = await screen.findByRole("option", { name: /legacy\/note/ });
    await waitFor(() =>
      expect(listMemories).toHaveBeenCalledWith(
        expect.objectContaining({ user_id: "*", session_id: "*" }),
        expect.any(Number),
        expect.objectContaining({ prefix: "legacy/note", agent: "a" }),
      ),
    );
    if (ambiguous) expect(option).toHaveAttribute("aria-disabled", "true");
    else await waitFor(() => expect(option).not.toHaveAttribute("aria-disabled"));
    await user.click(option);
    if (ambiguous) expect(inspect).not.toHaveBeenCalled();
    else
      expect(inspect).toHaveBeenCalledWith("legacy/note", {
        agent: "a",
        userId: "u",
        sessionId: "s",
        namespace: "team",
        exact: true,
      });
  });

  // The group heading names the type, so a row leads with the type's icon instead of a
  // coloured "memory" badge and carries no memory-type label (the inspector shows it); line
  // 1 is the key, line 2 the excerpt.
  it("leads each memory row with its type icon, with no badge or memory-type label", async () => {
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.type(screen.getByRole("combobox", { name: "Search Loom" }), "coffee");
    await screen.findByRole("group", { name: "Best matches" });
    const [first] = screen.getAllByRole("option");
    expect(first).not.toHaveTextContent(/^memory/);
    expect(first.querySelector('[class*="badge"]')).toBeNull();
    expect(first.querySelector("svg")).not.toBeNull();
    expect(first).toHaveTextContent("coffee/order");
    expect(first).not.toHaveTextContent("semantic");
    expect(first).toHaveTextContent("flat white");
  });

  // A Library result draws its tags as the outlined chips a row draws, and "Best matches"
  // has an icon of its own, not the clock of "Recent memories".
  it("draws a document's tags as the rows do, and tells Best matches from Recent by icon", async () => {
    catalog.recent = [{ memory_key: "coffee/old", agent: "a" }];
    catalog.docs = [{ source_uri: "s3://coffee.md", title: "Coffee guide", tags: ["beans", "brew"], chunk_count: 2 }];
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    const recent = await screen.findByRole("group", { name: "Recent memories" });
    const recentIcon = recent.querySelector("svg")?.outerHTML;
    await user.type(input, "coffee");
    const best = await screen.findByRole("group", { name: "Best matches" });
    expect(best.querySelector("svg")?.outerHTML).not.toBe(recentIcon);
    const library = await screen.findByRole("group", { name: "Documents" });
    expect(library).not.toHaveTextContent("#beans");
    // The outlined chip a row's TagList draws.
    expect(screen.getByText("beans").closest(".chip")).toHaveClass("chip-outline");
  });

  it("draws a Jump to namespace as a button: the switch keeps the page, so it has no href", async () => {
    vi.mocked(sharedMine).mockResolvedValueOnce([
      { namespace: "coffee-team", visibility: "private", description: "", role: "writer", status: "active" },
    ] as never);
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    await user.type(input, "coffee");
    const jump = await screen.findByRole("group", { name: "Jump to" });
    const option = within(jump).getByText("coffee-team").closest("button, a");
    expect(option?.tagName).toBe("BUTTON");
    expect(option).not.toHaveAttribute("href");
  });

  it("offers a namespace the platform admin role reached to jump to, though list_mine has no row, while whoami holds the role", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "ada", org: "dev", roles: ["PLATFORM_ADMIN"] },
      reachedNamespaces: [
        {
          namespace: "coffee-ops",
          role: "jwt",
          kind: "memory",
          visibility: "private",
          description: "",
          joined_at: null,
          is_new: false,
        },
      ],
    });
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    await user.type(input, "coffee");
    const jump = await screen.findByRole("group", { name: "Jump to" });
    expect(within(jump).getByText("coffee-ops")).toBeInTheDocument();
    act(() => useStore.getState().setWhoami({ authenticated: true, subject: "ada", org: "dev", roles: ["ADMIN"] }));
    expect(screen.queryByText("coffee-ops")).not.toBeInTheDocument();
  });

  it("saves a jump to a namespace only platform reach opened in this browser, never as the server default", async () => {
    const listed = [
      { namespace: "coffee-team", visibility: "private", description: "", role: "writer", status: "active" },
    ] as never[];
    const posted: string[] = [];
    let reads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("namespace.list_mine")) reads++;
        if (url.includes("me/set-default-namespace")) posted.push(JSON.parse(String(init?.body)).namespace);
        // A fresh list_mine decides whether a platform admin's pick is the server default.
        return new Response(JSON.stringify({ rows: listed }), { headers: { "Content-Type": "application/json" } });
      }),
    );
    vi.mocked(sharedMine).mockResolvedValueOnce(listed);
    useStore.setState({
      whoami: { authenticated: true, subject: "ada", org: "dev", roles: ["PLATFORM_ADMIN"] },
      reachedNamespaces: [
        {
          namespace: "coffee-ops",
          role: "jwt",
          kind: "memory",
          visibility: "private",
          description: "",
          joined_at: null,
          is_new: false,
        },
      ],
    });
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const jumpTo = async (ns: string) => {
      const input = screen.getByRole("combobox", { name: "Search Loom" });
      await user.click(input);
      await user.type(input, "coffee");
      const jump = await screen.findByRole("group", { name: "Jump to" });
      const option = within(jump).getByText(ns).closest("button");
      if (option) await user.click(option);
    };
    await jumpTo("coffee-ops");
    expect(localStorage.getItem("loom_namespace_v1")).toBe("coffee-ops");
    // Once its list_mine has answered, nothing was posted for it.
    await waitFor(() => expect(reads).toBe(1));
    await act(async () => {});
    expect(posted).toEqual([]);
    // A namespace list_mine names is the server default too.
    await jumpTo("coffee-team");
    expect(localStorage.getItem("loom_namespace_v1")).toBe("coffee-team");
    await waitFor(() => expect(posted).toEqual(["coffee-team"]));
  });

  it("offers no collection as a namespace to jump to", async () => {
    vi.mocked(sharedMine).mockResolvedValueOnce([
      { namespace: "coffee-team", visibility: "private", description: "", role: "writer", status: "active" },
      {
        namespace: "col-coffee",
        kind: "collection",
        title: "Coffee",
        visibility: "private",
        description: "",
        role: "admin",
        status: "active",
      },
    ] as never);
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    await user.type(input, "coffee");
    const jump = await screen.findByRole("group", { name: "Jump to" });
    expect(within(jump).getByText("coffee-team")).toBeInTheDocument();
    expect(within(jump).queryByText("col-coffee")).toBeNull();
  });

  it("rings the option the keys move to, and only tints the one the pointer is on", async () => {
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    await user.type(input, "coffee");
    const best = await screen.findByRole("group", { name: "Best matches" });
    const [first, second] = within(best).getAllByRole("option");
    await user.hover(second);
    expect(second).toHaveAttribute("aria-selected", "true");
    expect(second).not.toHaveAttribute("data-by-keys");
    await user.keyboard("{ArrowUp}");
    const active = screen.getAllByRole("option").find((o) => o.getAttribute("aria-selected") === "true");
    expect(active).toHaveAttribute("data-by-keys");
    expect(first).toBeInTheDocument();
  });

  // Fails when the header search drops the dispute object on the way to the label, or
  // puts a control inside the option.
  it("renders the chip from the hit's guidance", async () => {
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
    catalog.hits = [{ ...written, memory_key: "definition/active-user", content_excerpt: "30 days", use_guidance }];
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.type(screen.getByRole("combobox", { name: "Search Loom" }), "active");
    await screen.findByRole("group", { name: "Best matches" });
    const [first] = screen.getAllByRole("option");
    expect(within(first).getByText("Disputed")).toBeInTheDocument();
    expect(within(first).queryByRole("button")).toBeNull();
    expect(first).not.toHaveTextContent("Signed in during the last 90 days.");
  });

  it("names each best match's agent, so two agents' rows of one key tell apart", async () => {
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    await user.type(input, "coffee");
    const best = await screen.findByRole("group", { name: "Best matches" });
    expect(within(best).getAllByText(/^a · /).length).toBeGreaterThan(0);
  });

  it("says what to narrow when the namespace is too large to search whole, until the next query", async () => {
    const refusal = "The namespace holds more than 1,000,000 vector rows, too many to search whole.";
    vi.mocked(searchMemory).mockRejectedValueOnce(
      new ApiError({ status: 422, code: "SCOPE_TOO_LARGE", message: refusal, detail: { field: "read_scope" } }),
    );
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    await user.type(input, "coffee");
    expect(
      await screen.findByText("This namespace is too large to search whole; filter the Memories list by agent."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No matches/)).not.toBeInTheDocument();
    expect(screen.queryByText(/read_scope|vector rows/)).not.toBeInTheDocument();
    await user.type(input, "s");
    expect(await screen.findByRole("group", { name: "Best matches" })).toBeInTheDocument();
    expect(screen.queryByText(/too large to search whole/)).not.toBeInTheDocument();
  });

  it("shows why any other memory search failed, not an empty list", async () => {
    vi.mocked(searchMemory).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VECTOR_INPUT_TOO_LARGE",
        message: "entity_filter accepts at most 64 raw names",
      }),
    );
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.click(input);
    await user.type(input, "coffee");
    expect(
      await screen.findByText(/^Memory search failed: .*entity_filter accepts at most 64 raw names/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No matches/)).not.toBeInTheDocument();
  });

  it("highlights options with the arrow keys and opens the highlighted one on Enter", async () => {
    const user = userEvent.setup();
    render(<HeaderSearch />);
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await user.type(input, "coffee");
    const listbox = await screen.findByRole("listbox", { name: "Search results" });
    expect(input).toHaveAttribute("aria-expanded", "true");
    expect(input).toHaveAttribute("aria-controls", listbox.id);
    await screen.findByRole("group", { name: "Best matches" });

    // The two matches, then the row that asks the assistant instead.
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(3);
    expect(options[2]).toHaveAccessibleName('Ask AI about "coffee"');
    await waitFor(() => expect(input).toHaveAttribute("aria-activedescendant", options[0].id));
    expect(options[0]).toHaveAttribute("aria-selected", "true");

    await user.keyboard("{ArrowDown}");
    expect(input).toHaveAttribute("aria-activedescendant", options[1].id);
    expect(options[1]).toHaveAttribute("aria-selected", "true");
    expect(input).toHaveFocus();

    await user.keyboard("{Enter}");
    expect(inspect).toHaveBeenCalledWith("coffee/shop", {
      agent: "a",
      userId: "u",
      sessionId: "s",
      namespace: "team",
      exact: true,
    });
  });

  it("opens the panel on focus and keeps it open", async () => {
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.tab();
    expect(screen.getByRole("combobox", { name: "Search Loom" })).toHaveFocus();
    expect(await screen.findByText("Syntax")).toBeInTheDocument();
    // In a browser the focus that opened the panel reaches Radix's outside-focus listener
    // once the panel has mounted; the field is the panel's anchor, so the panel stays.
    fireEvent.focusIn(screen.getByRole("combobox", { name: "Search Loom" }));
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getByText("Syntax")).toBeInTheDocument();
  });

  it("closes the panel when focus leaves the field for another control", async () => {
    const user = userEvent.setup();
    render(
      <>
        <HeaderSearch />
        <button type="button">New</button>
      </>,
    );
    await user.tab();
    expect(await screen.findByText("Syntax")).toBeInTheDocument();
    // A combobox's popup closes when focus leaves the combobox (WAI-ARIA), however fast.
    await user.tab();
    expect(screen.getByRole("button", { name: "New" })).toHaveFocus();
    await waitFor(() => expect(screen.queryByText("Syntax")).toBeNull());
  });

  it("moves through the empty box's recent memories and profile with the arrow keys", async () => {
    catalog.recent = [
      { memory_key: "notes/one", agent: "a" },
      { memory_key: "notes/two", agent: "b" },
    ];
    catalog.profile = [{ label: "timezone", value: "UTC" }];
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.tab();
    const input = screen.getByRole("combobox", { name: "Search Loom" });
    await screen.findByRole("group", { name: "Recent memories" });
    await screen.findByRole("group", { name: "Your profile" });
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(3);
    // Nothing is highlighted until ↓, so Enter in an empty box opens nothing.
    expect(input).not.toHaveAttribute("aria-activedescendant");

    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(input).toHaveAttribute("aria-activedescendant", options[1].id);
    await user.keyboard("{Enter}");
    expect(inspect).toHaveBeenCalledWith("notes/two", { agent: "b" });

    await user.click(input);
    await user.keyboard("{ArrowDown}{ArrowDown}{ArrowDown}{Enter}");
    expect(inspectProfile).toHaveBeenCalledWith("timezone");
  });

  // Two rows of one key differ by their writer's session: the one clicked opens, exactly.
  it("opens a hit as the row of its own agent, user and session", async () => {
    catalog.hits = [
      {
        memory_key: "deploy_note",
        agent: "claude-code",
        user_id: "user",
        session_id: "one",
        namespace: "team",
        memory_type: "semantic",
        content_excerpt: "first session",
      },
      {
        memory_key: "deploy_note",
        agent: "claude-code",
        user_id: "user",
        session_id: "two",
        namespace: "team",
        memory_type: "semantic",
        content_excerpt: "second session",
      },
    ];
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.type(screen.getByRole("combobox", { name: "Search Loom" }), "deploy");
    expect(await screen.findByRole("option", { name: /first session/ })).toBeInTheDocument();
    await user.click(await screen.findByRole("option", { name: /second session/ }));
    expect(inspect).toHaveBeenCalledWith("deploy_note", {
      agent: "claude-code",
      userId: "user",
      sessionId: "two",
      namespace: "team",
      exact: true,
    });
  });

  it("labels chunk, shared and writer-less hits as previews", async () => {
    const full = { user_id: "u", session_id: "s", memory_type: "semantic" };
    catalog.hits = [
      { ...full, memory_key: "chunk:doc/1", agent: "claude-code", content_excerpt: "a doc chunk" },
      { ...full, memory_key: "policy", agent: "_shared", content_excerpt: "a shared row" },
      { memory_key: "legacy", agent: "claude-code", memory_type: "semantic", content_excerpt: "an older hit" },
    ];
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.type(screen.getByRole("combobox", { name: "Search Loom" }), "deploy");
    for (const name of [/a doc chunk/, /a shared row/, /an older hit/]) {
      const option = await screen.findByRole("option", { name });
      expect(option).toHaveAttribute("aria-disabled", "true");
      expect(option).toHaveTextContent("Preview only");
      await user.click(option);
    }
    expect(inspect).not.toHaveBeenCalled();
  });

  // A row is read in one namespace and opens under the header's: after a switch the rows
  // of the namespace left are gone at once, before the new namespace's reads answer.
  describe("after a namespace switch", () => {
    const never = () => new Promise<never>(() => {});
    const switchTo = (namespace: string) =>
      act(() => useStore.setState({ identity: { org: "dev", namespace, agent: "dashboard" } }));

    it("offers none of the previous namespace's recent memories", async () => {
      catalog.recent = [{ ...written, memory_key: "notes/one" }];
      const user = userEvent.setup();
      render(<HeaderSearch />);
      await user.tab();
      await screen.findByRole("option", { name: /notes\/one/ });
      vi.mocked(listMemories).mockImplementationOnce(never);
      switchTo("other");
      expect(screen.queryByRole("option", { name: /notes\/one/ })).toBeNull();
      expect(inspect).not.toHaveBeenCalled();
    });

    it("reads the recent memories again after a switch away and back with the palette closed", async () => {
      catalog.recent = [{ ...written, memory_key: "notes/one" }];
      const user = userEvent.setup();
      render(<HeaderSearch />);
      const input = screen.getByRole("combobox", { name: "Search Loom" });
      await user.click(input);
      await screen.findByRole("option", { name: /notes\/one/ });
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("option", { name: /notes\/one/ })).toBeNull());
      switchTo("other");
      switchTo("team");
      await user.click(input);
      expect(await screen.findByRole("option", { name: /notes\/one/ })).toBeInTheDocument();
    });

    it("offers none of the previous namespace's profile sections", async () => {
      catalog.profile = [{ label: "timezone", value: "UTC" }];
      const user = userEvent.setup();
      render(<HeaderSearch />);
      await user.tab();
      await screen.findByRole("option", { name: /timezone/ });
      const { listProfile } = await import("../api");
      vi.mocked(listProfile).mockImplementationOnce(never);
      switchTo("other");
      expect(screen.queryByRole("option", { name: /timezone/ })).toBeNull();
    });

    // A document is listed only under a query, so it is checked beside the hits.
    it("offers none of the previous namespace's hits or documents", async () => {
      catalog.docs = [{ source_uri: "doc://coffee", title: "coffee guide", tags: [], chunk_count: 1 }];
      const user = userEvent.setup();
      render(<HeaderSearch />);
      await user.type(screen.getByRole("combobox", { name: "Search Loom" }), "coffee");
      await screen.findByRole("option", { name: /coffee\/order/ });
      await screen.findByRole("option", { name: /coffee guide/ });
      vi.mocked(searchMemory).mockImplementationOnce(never);
      vi.mocked(listKnowledge).mockImplementationOnce(never);
      switchTo("other");
      expect(screen.queryByRole("option", { name: /coffee\/order/ })).toBeNull();
      expect(screen.queryByRole("option", { name: /coffee\/shop/ })).toBeNull();
      expect(screen.queryByRole("option", { name: /coffee guide/ })).toBeNull();
    });
  });
});
