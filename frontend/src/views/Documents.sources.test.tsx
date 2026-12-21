import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { PHONE_QUERY } from "../lib/useMedia";
import { Documents } from "./Documents";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { listQueryHistory } from "../api/queryHistory";
import { axeViolations } from "../test/axe";

// The Library's Sources section: shared-source management for admins and own-account
// source registration for signed-in writers.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(async (..._args: unknown[]) => ({ rows: [], next_cursor: null })),
  listCollections: vi.fn(async (): Promise<unknown> => ({ collections: [], next_cursor: null })),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
const sources = vi.hoisted(() => ({
  listKnowledgeSources: vi.fn(),
  inspectKnowledgeSource: vi.fn(),
  excludeFromSource: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  ...sources,
}));

vi.mock("../api/queryHistory", () => ({
  listQueryHistory: vi.fn(),
  addQueryHistory: vi.fn(),
  removeQueryHistory: vi.fn(),
}));

const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "acme", roles: ["WRITER"], namespaces: ["team"] };
const mine = (role: MyNamespaceEntry["role"]): MyNamespaceEntry[] => [
  { namespace: "team", role, status: "active", kind: "memory" } as never,
];

function show(role: MyNamespaceEntry["role"] | null, principal: WhoAmI = whoami) {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    view: "knowledge",
    whoami: principal,
    myNamespaces: role ? mine(role) : [],
  });
  render(<Documents />);
}

// The section opens from its button in the header's actions.
async function openSources(): Promise<void> {
  await userEvent.setup().click(await screen.findByRole("button", { name: /^Sources/ }));
}

const LISTED = {
  enabled: true,
  sources: [
    {
      name: "team-notes",
      kind: "gdrive",
      credential_mode: "shared",
      access: "namespace",
      config: { folder_ids: ["1AbCdEfGhIjKlMnOp"] },
      items: [{ type: "folder", id: "1AbCdEfGhIjKlMnOp" }],
      created_by: "alice",
      created_at: "2026-01-01T00:00:00Z",
      sync: {
        requested_at: "",
        last_synced_at: "2026-01-01T00:10:00Z",
        status: "ok",
        documents_seen: 4,
        changed: 4,
        removed: 0,
        unconverted: 0,
        unconverted_reasons: {},
        skipped: 0,
        error: "",
      },
    },
  ],
};

describe("Library sources", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    sources.listKnowledgeSources.mockResolvedValue(LISTED);
    vi.mocked(listQueryHistory).mockResolvedValue({ enabled: false, sources: [] });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    history.replaceState(null, "", "/");
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
  });

  it.each([false, true])(
    "keeps query history in the header and portals its focused panel (phone=%s)",
    async (phone) => {
      vi.stubGlobal("matchMedia", (query: string) => ({
        matches: phone && query === PHONE_QUERY,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }));
      show("admin");
      const user = userEvent.setup();
      const toggle = await screen.findByRole("button", { name: "Query history" });
      const header = toggle.closest("[data-page-header]");
      expect(header).not.toBeNull();
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByRole("region", { name: "Query history" })).toBeNull();
      if (phone) expect(toggle).not.toHaveTextContent("Query history");
      await user.click(toggle);
      const panel = await screen.findByRole("region", { name: "Query history" });
      const heading = within(panel).getByRole("heading", { name: "Query history" });
      expect(header).not.toContainElement(panel);
      expect(toggle).toHaveAttribute("aria-controls", panel.id);
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      await waitFor(() => expect(heading).toHaveFocus());
      await within(panel).findByText("No query-history sources");
      expect(listQueryHistory).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, expect.anything());
      expect(await axeViolations(panel)).toEqual([]);
      await user.click(toggle);
      expect(panel).not.toBeInTheDocument();
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(toggle).toHaveFocus();
    },
  );

  it("lists the namespace's sources and offers Add to its admins", async () => {
    show("admin");
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(sources.listKnowledgeSources).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, expect.anything());
    expect(screen.getByRole("button", { name: "Add a source" })).toBeInTheDocument();
  });

  it.each(["viewer", null] as const)("offers no Add to a role of %s", async (role) => {
    show(role);
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
  });

  it("offers a personal writer Add without actions on the listed shared source", async () => {
    show("writer");
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add a source" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Actions for team-notes" })).toBeNull();
  });

  it.each([{ is_service_account: true }, { org: "another-org" }])(
    "offers no connected-source Add to an ineligible principal (%j)",
    async (over) => {
      show("writer", { ...whoami, ...over });
      await openSources();
      expect(await screen.findByText("team-notes")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Actions for team-notes" })).toBeNull();
    },
  );

  it.each([
    ["admin", true],
    ["viewer", false],
  ] as const)("on a collection, takes the collection's own role (%s)", async (role, add) => {
    api.listCollections.mockResolvedValue({
      collections: [{ namespace: "col-plans", parent: "", personal: false, role, description: "", title: "Plans" }],
      next_cursor: null,
    });
    history.replaceState(null, "", "/documents?collection=col-plans");
    // The header namespace's role is the opposite, so only the collection's can decide.
    show(add ? "viewer" : "admin");
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    await waitFor(() =>
      expect(sources.listKnowledgeSources).toHaveBeenLastCalledWith(
        { org: "acme", namespace: "col-plans" },
        expect.anything(),
      ),
    );
    expect(!!screen.queryByRole("button", { name: "Add a source" })).toBe(add);
  });

  it("offers no Add on a viewer's collection to a token with an admin claim", async () => {
    api.listCollections.mockResolvedValue({
      collections: [
        { namespace: "col-plans", parent: "", personal: false, role: "viewer", description: "", title: "Plans" },
      ],
      next_cursor: null,
    });
    history.replaceState(null, "", "/documents?collection=col-plans");
    show("admin");
    useStore.setState({ whoami: { ...whoami, roles: ["ADMIN"] } });
    await waitFor(() =>
      expect(sources.listKnowledgeSources).toHaveBeenLastCalledWith(
        { org: "acme", namespace: "col-plans" },
        expect.anything(),
      ),
    );
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
  });

  it("shows no Sources section on a place that takes no source and holds none", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ enabled: true, sources: [], accepts_sources: false });
    useStore.setState({
      identity: { org: "acme", namespace: "alice-notes", agent: "loom-ui" },
      view: "knowledge",
      whoami,
      myNamespaces: [{ namespace: "alice-notes", role: "admin", status: "active", kind: "memory" } as never],
    });
    render(<Documents />);
    await waitFor(() => expect(sources.listKnowledgeSources).toHaveBeenCalled());
    await act(async () => {
      await sources.listKnowledgeSources.mock.results[0]?.value;
    });
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
  });

  it("shows no Sources button while the list loads", async () => {
    sources.listKnowledgeSources.mockReturnValue(new Promise(() => {}));
    show("admin");
    await waitFor(() => expect(sources.listKnowledgeSources).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
  });

  it("still lists the active sources of a place that takes no new one", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ ...LISTED, accepts_sources: false });
    show("admin");
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(screen.getByText(/takes no new document sources/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
  });

  it("shows an admin the Sources section and Add on an empty place that takes sources", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ ...LISTED, sources: [] });
    show("admin");
    await openSources();
    expect(await screen.findByRole("heading", { name: "Sources" })).toBeInTheDocument();
    expect(screen.getByText(/No document sources\./)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add a source" })).toBeInTheDocument();
  });

  it("shows an admin the list's error under the Sources heading", async () => {
    sources.listKnowledgeSources.mockRejectedValue(new Error("boom"));
    show("admin");
    await openSources();
    expect(await screen.findByText("Couldn't load document sources")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Sources" })).toBeInTheDocument();
  });

  it("shows a viewer no Sources section when the list cannot be read", async () => {
    sources.listKnowledgeSources.mockRejectedValue(new Error("boom"));
    show("viewer");
    await waitFor(() => expect(sources.listKnowledgeSources).toHaveBeenCalled());
    await act(async () => {
      await sources.listKnowledgeSources.mock.results[0]?.value.catch(() => {});
    });
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
  });

  it.each([
    ["*", "memory"],
    ["", "memory"],
    ["code-loom", "code"],
  ])("shows no Sources section and lists none on the no-place view of %j", async (ns, kind) => {
    useStore.setState({
      identity: { org: "acme", namespace: ns, agent: "loom-ui" },
      view: "knowledge",
      whoami: { ...whoami, roles: ["ADMIN"] },
      myNamespaces: ns ? [{ namespace: ns, role: "admin", status: "active", kind } as never] : [],
    });
    render(<Documents />);
    await act(async () => {});
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
  });

  it("makes no source read on a person's own collection", async () => {
    api.listCollections.mockResolvedValue({
      collections: [
        { namespace: "col-me-1", parent: "", personal: true, role: "admin", description: "", title: "Mine" },
      ],
      next_cursor: null,
    });
    history.replaceState(null, "", "/documents?collection=col-me-1");
    show("admin");
    await waitFor(() => expect(api.listKnowledge.mock.calls.at(-1)?.[0]).toMatchObject({ namespace: "col-me-1" }));
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
  });

  it("offers Add a source on a person's own Library and reads no source there", async () => {
    api.listCollections.mockResolvedValue({
      collections: [
        { namespace: "col-me-1", parent: "", personal: true, role: "admin", description: "", title: "Mine" },
        { namespace: "col-plans", parent: "", personal: false, role: "admin", description: "", title: "Plans" },
      ],
      next_cursor: null,
    });
    history.replaceState(null, "", "/documents?collection=col-me-1");
    show("admin");
    const add = await screen.findByRole("button", { name: "Add a source" });
    expect(add.closest("[data-page-header]")).not.toBeNull();
    await waitFor(() => expect(api.listKnowledge.mock.calls.at(-1)?.[0]).toMatchObject({ namespace: "col-me-1" }));
    // The button stands on no read: the page loads without one, and shows no Sources section.
    expect(sources.listKnowledgeSources).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
    await userEvent.setup().click(add);
    // The dialog asks the own place's list once whether this deployment adds sources, and
    // opens with no destination picked.
    const dialog = await screen.findByRole("dialog", { name: "Add a document source" });
    expect(await within(dialog).findByText("Pick where the copies go.")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: /Destination/ })).toHaveTextContent("Pick a collection");
    expect(within(dialog).getByRole("button", { name: "New collection" })).toBeInTheDocument();
    expect(sources.listKnowledgeSources.mock.calls.map(([id]) => id)).toEqual([{ org: "acme", namespace: "col-me-1" }]);
    expect(within(dialog).getByRole("button", { name: "Check" })).toBeDisabled();
  });

  it("offers no Add a source in the header of a collection or a namespace", async () => {
    // There the Sources section holds it, behind the place's own source list.
    show("admin");
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(
      within(document.querySelector("[data-page-header]") as HTMLElement).queryByRole("button", {
        name: "Add a source",
      }),
    ).toBeNull();
  });

  it("shows a viewer no Sources section on a place with no source", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ ...LISTED, sources: [] });
    show("viewer");
    await waitFor(() => expect(sources.listKnowledgeSources).toHaveBeenCalled());
    await act(async () => {
      await sources.listKnowledgeSources.mock.results[0]?.value;
    });
    expect(screen.queryByRole("button", { name: /^Sources/ })).toBeNull();
  });

  it("tells a viewer a closed place takes no new source, with no retire hint or menu", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ ...LISTED, accepts_sources: false });
    show("viewer");
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(screen.getByText(/takes no new document sources\./)).toBeInTheDocument();
    expect(screen.queryByText(/retire these/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Actions for team-notes" })).toBeNull();
  });

  it("offers only Check, Privacy and retention… and Retire on a source of a place that takes no new one", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ ...LISTED, accepts_sources: false });
    show("admin");
    await openSources();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Actions for team-notes" }));
    const menu = await screen.findByRole("menu", { name: "Actions for team-notes" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual(["Check", "Privacy and retention…", "Retire"]);
  });

  it("offers no Add and no Rotate where the deployment turned self-service off", async () => {
    sources.listKnowledgeSources.mockResolvedValue({ ...LISTED, self_service: false });
    show("admin");
    await openSources();
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    expect(screen.getByText("Adding document sources is turned off on this deployment.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add a source" })).toBeNull();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Actions for team-notes" }));
    const menu = await screen.findByRole("menu", { name: "Actions for team-notes" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual(["Check", "Edit items", "Sync now", "Push notifications", "Rate…", "Privacy and retention…", "Retire"]);
  });

  it("keeps the list closed, counted on its button, until it is pressed, and closes again", async () => {
    show("viewer");
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Sources (1)" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("team-notes")).toBeNull();
    await user.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
    // The toggle keeps the focus, so a second press closes what the first opened.
    expect(button).toHaveFocus();
    await user.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("team-notes")).toBeNull();
  });

  it("opens the list below the header, not inside its actions", async () => {
    show("viewer");
    await openSources();
    const section = (await screen.findByRole("heading", { name: "Sources" })).closest("section");
    const button = screen.getByRole("button", { name: "Sources (1)" });
    expect(section).not.toBeNull();
    expect(section?.contains(button)).toBe(false);
    expect(document.querySelector("[data-page-header]")?.contains(section as Node)).toBe(false);
  });

  it("is an icon button named with the count on a phone, and still opens the list", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === PHONE_QUERY,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    show("viewer");
    const button = await screen.findByRole("button", { name: "Sources (1)" });
    expect(button).not.toHaveTextContent("Sources");
    await userEvent.setup().click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText("team-notes")).toBeInTheDocument();
  });
});

describe("Library sources: a source's documents and exclusions", () => {
  /** A source assigned to a worker subject by another subject than the caller. */
  const HANDBOOK = {
    ...LISTED.sources[0]!,
    name: "handbook",
    kind: "mcp",
    credential_mode: "worker",
    config: {},
    items: [{ id: "space-1" }],
    created_by: "",
    worker_subject: "sa:docs-sync",
    managed_by: "sa:host-control",
    reader: "wiki",
    paused: false,
    uri_prefix: "source-doc:11111111-2222-4333-8444-000000000005:",
  };
  const BOTH = { ...LISTED, sources: [LISTED.sources[0]!, HANDBOOK] };
  const COPY = {
    source_uri: "drive/runbook.md",
    title: "Runbook",
    original_filename: "",
    description: "",
    tags: ["source:team-notes", "source-kind:design_doc"],
    has_blob: false,
  };

  beforeEach(() => {
    resetNamespaceRoleCache();
    sources.listKnowledgeSources.mockResolvedValue(BOTH);
    sources.inspectKnowledgeSource.mockImplementation(async (_id: unknown, name: string) =>
      name === "handbook"
        ? { ...HANDBOOK, documents: [], exclusions: [] }
        : {
            ...LISTED.sources[0]!,
            documents: [{ source_uri: COPY.source_uri, title: "Runbook", source_revision: "1", ingested_at: "" }],
            exclusions: [],
          },
    );
    sources.excludeFromSource.mockResolvedValue({ name: "team-notes", excluded: 1, retired: [COPY.source_uri] });
    api.listKnowledge.mockResolvedValue({ rows: [COPY], next_cursor: null } as never);
    vi.mocked(listQueryHistory).mockResolvedValue({ enabled: false, sources: [] });
  });
  afterEach(() => {
    history.replaceState(null, "", "/");
    cleanup();
    vi.clearAllMocks();
    api.listKnowledge.mockImplementation(async () => ({ rows: [], next_cursor: null }));
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
  });

  // Fails when an assigned source's details leave their reader with no list of its
  // documents: the search must hold the source's tag, the list must be read with it, and
  // the focus must not stay on a dialog that is gone.
  it("Show its documents filters the Library to the source", async () => {
    show("viewer");
    const user = userEvent.setup();
    await openSources();
    await user.click(await screen.findByRole("button", { name: "handbook" }));
    const dialog = await screen.findByRole("dialog", { name: "handbook" });
    await user.click(await within(dialog).findByRole("button", { name: "Show its documents" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "handbook" })).toBeNull());
    const search = screen.getByLabelText("Search documents");
    await waitFor(() => expect(search).toHaveValue("tag:source:handbook"));
    await waitFor(() => expect(search).toHaveFocus());
    await waitFor(() =>
      expect(api.listKnowledge).toHaveBeenLastCalledWith(
        { org: "acme", namespace: "team" },
        expect.objectContaining({ tags: ["source:handbook"] }),
      ),
    );
    // The Sources section stays as it was.
    expect(screen.getByRole("heading", { name: "Sources" })).toBeInTheDocument();
  });

  // Fails when a copy an exclusion retired stays on the Library's list until a reload, or
  // when reading the list again takes the focus out of the details that are still open.
  it("an exclusion made in a source's details reads the Library's list again", async () => {
    show("admin");
    render(<ConfirmViewport />);
    const user = userEvent.setup();
    await openSources();
    await user.click(await screen.findByRole("button", { name: "team-notes" }));
    const dialog = await screen.findByRole("dialog", { name: "team-notes" });
    await user.click(await within(dialog).findByRole("button", { name: "Exclude Runbook" }));
    const confirm = await screen.findByRole("dialog", { name: "Exclude this document from team-notes?" });
    // The copy's row is on the list behind the dialog.
    const listedRow = () => screen.queryByRole("button", { name: "Actions for Runbook", hidden: true });
    expect(listedRow()).not.toBeNull();
    const reads = api.listKnowledge.mock.calls.length;
    api.listKnowledge.mockResolvedValue({ rows: [], next_cursor: null } as never);
    await user.click(within(confirm).getByRole("button", { name: "Exclude" }));
    await waitFor(() => expect(sources.excludeFromSource).toHaveBeenCalledTimes(1));
    expect(sources.excludeFromSource).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      "team-notes",
      { add: [COPY.source_uri] },
      null,
    );
    await waitFor(() => expect(api.listKnowledge.mock.calls.length).toBe(reads + 1));
    await waitFor(() => expect(listedRow()).toBeNull());
    // The details stay open and keep the focus: on the heading of the list the row moved to.
    expect(screen.getByRole("dialog", { name: "team-notes" })).toBeInTheDocument();
    await waitFor(() => expect(within(dialog).getByRole("heading", { name: "Excluded" })).toHaveFocus());
  });
});
