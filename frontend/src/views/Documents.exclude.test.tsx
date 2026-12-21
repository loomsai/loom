import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { ToastViewport } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { Documents } from "./Documents";

// The Library's row menu excludes a source's copy from its source: the item is listed
// only for a document a source wrote, sends the source's name and the row's address to
// the row's place, and a refusal keeps the row.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  listCollections: vi.fn(async (): Promise<unknown> => ({ collections: [], next_cursor: null })),
  inspectRemovalEffects: vi.fn(async () => ({ unfrozen: 0, frozen: 0 })),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
vi.mock("../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledge")>()),
  inspectRemovalEffects: api.inspectRemovalEffects,
}));
const sources = vi.hoisted(() => ({
  listKnowledgeSources: vi.fn(),
  excludeFromSource: vi.fn(),
  setSourceRules: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  ...sources,
}));
vi.mock("../api/queryHistory", () => ({
  listQueryHistory: vi.fn(async () => ({ enabled: false, sources: [] })),
  addQueryHistory: vi.fn(),
  removeQueryHistory: vi.fn(),
}));

const doc = (source_uri: string, title: string, tags: string[]) => ({
  source_uri,
  title,
  original_filename: "",
  description: "",
  tags,
  has_blob: false,
});
/** A copy the source `notes` wrote, and a document a person added. */
const COPY = doc("source-doc:11111111-2222-4333-8444-000000000005:ab12", "Runbook", [
  "source:notes",
  "source-kind:design_doc",
]);
const OWN = doc("docs/plan.md", "Plan", ["source:notes"]);
const ITEM = "Exclude from its source…";
const PLACE = { org: "acme", namespace: "team" };

const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "acme", roles: ["WRITER"], namespaces: ["team"] };

function show(role: MyNamespaceEntry["role"]) {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    view: "knowledge",
    whoami,
    myNamespaces: [{ namespace: "team", role, status: "active", kind: "memory" } as never],
  });
  render(
    <>
      <Documents />
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );
  return userEvent.setup();
}

type User = ReturnType<typeof userEvent.setup>;

async function openMenu(user: User, title: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${title}` }));
  await screen.findByRole("menuitem", { name: "Delete" });
}

async function confirmExclusion(user: User) {
  const confirm = await screen.findByRole("dialog", { name: "Exclude this document from notes?" });
  expect(confirm).toHaveTextContent(
    "Runbook leaves search now and later syncs skip it. The source itself is not changed. You can let it back in from the source's details.",
  );
  await user.click(screen.getByRole("button", { name: "Exclude" }));
}

describe("Library: excluding a document from its source", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    api.listKnowledge.mockResolvedValue({ rows: [COPY, OWN], total: 2, next_cursor: null });
    sources.listKnowledgeSources.mockResolvedValue({ enabled: true, sources: [] });
    sources.excludeFromSource.mockResolvedValue({ name: "notes", excluded: 1, retired: [COPY.source_uri] });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
    history.replaceState(null, "", "/");
  });

  // Fails when a document no source wrote, which only carries a tag a person typed, is
  // offered an exclusion the server would refuse, or a source's copy is offered none.
  it("only a source's document offers Exclude from its source", async () => {
    const user = show("writer");
    await openMenu(user, "Runbook");
    const items = screen.getAllByRole("menuitem").map((item) => item.textContent);
    // Before Delete, which stays last.
    expect(items.slice(-2)).toEqual([ITEM, "Delete"]);
    await user.keyboard("{Escape}");
    await openMenu(user, "Plan");
    expect(screen.queryByRole("menuitem", { name: ITEM })).toBeNull();
  });

  // Fails when the exclusion names another source or address, goes to another place than
  // the row's, leaves the retired copy's row on the list, or says nothing.
  it("excluding from the Library sends the source's name and the row's address for the row's place", async () => {
    const user = show("writer");
    await openMenu(user, "Runbook");
    const reads = api.listKnowledge.mock.calls.length;
    api.listKnowledge.mockResolvedValue({ rows: [OWN], total: 1, next_cursor: null });
    await user.click(screen.getByRole("menuitem", { name: ITEM }));
    await confirmExclusion(user);
    await waitFor(() => expect(sources.excludeFromSource).toHaveBeenCalledTimes(1));
    expect(sources.excludeFromSource).toHaveBeenCalledWith(PLACE, "notes", { add: [COPY.source_uri] }, null);
    expect(await screen.findByText("Excluded Runbook. It left search.")).toBeInTheDocument();
    // The list is read again and the retired copy's row leaves; the search takes the focus.
    await waitFor(() => expect(api.listKnowledge.mock.calls.length).toBeGreaterThan(reads));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Actions for Runbook" })).toBeNull());
    await waitFor(() => expect(screen.getByLabelText("Search documents")).toHaveFocus());
  });

  // Fails when a caller who cannot write to the place can send an exclusion, or the item
  // is hidden from them instead of saying what it needs.
  it("a reader is told why and nothing is sent", async () => {
    const user = show("viewer");
    await openMenu(user, "Runbook");
    const item = screen.getByRole("menuitem", { name: ITEM });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    await user.click(item);
    expect(screen.queryByRole("dialog", { name: /Exclude this document/ })).toBeNull();
    expect(sources.excludeFromSource).not.toHaveBeenCalled();
  });

  // Fails when a refused exclusion drops the row, reads the list as after a write, or
  // loses the sentence that says nothing was excluded.
  it("a refusal keeps the row and says nothing was excluded", async () => {
    sources.excludeFromSource.mockRejectedValue(
      new ApiError({
        status: 403,
        code: "SOURCE_MANAGED_BY_REGISTRANT",
        message: "source 'notes' is managed by sa:host-control, which alone removes it",
        detail: { code: "SOURCE_MANAGED_BY_REGISTRANT" },
      }),
    );
    const user = show("writer");
    await openMenu(user, "Runbook");
    const reads = api.listKnowledge.mock.calls.length;
    await user.click(screen.getByRole("menuitem", { name: ITEM }));
    await confirmExclusion(user);
    expect(
      await screen.findByText(
        "Only the subject that assigned notes, or a platform administrator, can change what it excludes. Nothing was excluded.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Actions for Runbook" })).toBeInTheDocument();
    expect(api.listKnowledge.mock.calls.length).toBe(reads);
    expect(screen.queryByText(/It left search/)).toBeNull();
  });
});

describe("Library: Exclude from its source… for a namespace admin", () => {
  const HASH = "a".repeat(64);
  const DOCUMENT_RULE = { kind: "document", value: { address: COPY.source_uri }, note: "Runbook" };
  const would = (over: Record<string, unknown> = {}) => ({
    documents: 1,
    by_type: { meeting_transcript: 1 },
    decisions_deleted: 3,
    restorable: false,
    decisions_kept: 0,
    decisions_exact: true,
    documents_on_hold: 0,
    unknown_time: 0,
    as_of: "2026-12-13T13:00:00Z",
    expires_at: "2026-12-13T13:10:00Z",
    preview_sha256: HASH,
    ...over,
  });
  const probe = (over: Record<string, unknown> = {}) => ({
    name: "notes",
    rules: [],
    previews: [
      {
        index: 0,
        rule_id: "",
        kind: "document",
        matches: 1,
        partial: 0,
        sample: [],
        unchecked: { count: 0, reason: "" },
        warnings: [],
        meeting_id: "84512345678",
      },
    ],
    would_delete: would(),
    returns_now: 0,
    returns_now_exact: true,
    pending_changes: [],
    removed: "",
    changed: false,
    ...over,
  });
  const refusal = (status: number, code: string, reason = "") =>
    new ApiError({ status, code, message: code, detail: reason ? { reason } : {} });

  beforeEach(() => {
    resetNamespaceRoleCache();
    api.listKnowledge.mockResolvedValue({ rows: [COPY, OWN], total: 2, next_cursor: null });
    sources.listKnowledgeSources.mockResolvedValue({ enabled: true, sources: [] });
    sources.excludeFromSource.mockResolvedValue({ name: "notes", excluded: 1, retired: [COPY.source_uri] });
    sources.setSourceRules.mockResolvedValue(probe());
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
    history.replaceState(null, "", "/");
  });

  async function exclude(user: User) {
    await openMenu(user, "Runbook");
    await user.click(screen.getByRole("menuitem", { name: ITEM }));
  }
  const dialog = () => screen.findByRole("dialog", { name: "Exclude 'Runbook' from notes?" });

  // Fails when the dry run is not the document rule with the title as its note, goes to
  // another place, or the dialog opens on another choice than the restorable one.
  it("sends the document rule's dry run, then opens on the restorable choice", async () => {
    const user = show("admin");
    await exclude(user);
    const open = await dialog();
    expect(sources.setSourceRules).toHaveBeenCalledWith(PLACE, "notes", { add: [DOCUMENT_RULE], dry_run: true });
    expect(within(open).getByRole("radio", { name: "Keep a restorable copy for 89 days" })).toBeChecked();
    expect(
      within(open).getByRole("radio", { name: "Never read this meeting series (meeting 84512345678)" }),
    ).not.toBeChecked();
    expect(screen.queryByRole("dialog", { name: "Exclude this document from notes?" })).toBeNull();
  });

  // Fails when the restorable choice sends anything but the restorable exclusion, loses
  // its toast, or leaves the row on the list.
  it("Keep a restorable copy excludes the copy as before", async () => {
    const user = show("admin");
    await exclude(user);
    const open = await dialog();
    api.listKnowledge.mockResolvedValue({ rows: [OWN], total: 1, next_cursor: null });
    await user.click(within(open).getByRole("button", { name: "Exclude" }));
    // With the reason and requester the dialog opens on: privacy, and the signed-in person.
    await waitFor(() =>
      expect(sources.excludeFromSource).toHaveBeenCalledWith(
        PLACE,
        "notes",
        { add: [COPY.source_uri] },
        { reason: "privacy", requester: "" },
      ),
    );
    expect(await screen.findByText("Excluded Runbook. It left search.")).toBeInTheDocument();
    expect(sources.setSourceRules).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Actions for Runbook" })).toBeNull());
    await waitFor(() => expect(screen.getByLabelText("Search documents")).toHaveFocus());
  });

  // Fails when Delete for good now sends without the typed name or the dry run's hash.
  it("Delete for good now adds the document rule with the name and the hash", async () => {
    const user = show("admin");
    await exclude(user);
    const open = await dialog();
    sources.setSourceRules.mockResolvedValue(
      probe({ previews: [{ ...probe().previews[0], rule_id: "r_16" }], changed: true }),
    );
    await user.click(within(open).getByRole("radio", { name: "Delete for good now" }));
    await user.type(within(open).getByRole("textbox", { name: "Type notes to confirm" }), "notes");
    await user.click(within(open).getByRole("button", { name: "Delete for good" }));
    await waitFor(() =>
      expect(sources.setSourceRules).toHaveBeenLastCalledWith(PLACE, "notes", {
        add: [{ ...DOCUMENT_RULE, reason: "privacy" }],
        confirm: "notes",
        preview_sha256: HASH,
      }),
    );
    expect(
      await screen.findByText("Excluded Runbook and deleted it for good. notes won't read it again."),
    ).toBeInTheDocument();
    expect(sources.excludeFromSource).not.toHaveBeenCalled();
  });

  // Fails when a source that takes no rule (one whose copies live elsewhere, Slack before
  // its rules, a server without the op) loses the restorable exclusion's one-step confirm.
  it.each([
    ["a worker's source", refusal(422, "BAD_CONFIG", "not_governable")],
    ["a Slack source", refusal(422, "BAD_CONFIG", "kind_not_ready")],
    ["a server without the op", refusal(404, "")],
  ])("%s keeps the one-step confirm", async (_, error) => {
    sources.setSourceRules.mockRejectedValue(error);
    const user = show("admin");
    await exclude(user);
    await confirmExclusion(user);
    await waitFor(() =>
      expect(sources.excludeFromSource).toHaveBeenCalledWith(PLACE, "notes", { add: [COPY.source_uri] }, null),
    );
    expect(screen.queryByRole("radio", { name: "Delete for good now" })).toBeNull();
  });

  // Fails when a writer, who cannot add rules, is sent a rules call.
  it("a writer gets the one-step confirm and no rules call", async () => {
    const user = show("writer");
    await exclude(user);
    await confirmExclusion(user);
    await waitFor(() => expect(sources.excludeFromSource).toHaveBeenCalledTimes(1));
    expect(sources.setSourceRules).not.toHaveBeenCalled();
  });

  // Fails when a dry run the holds refused hides why Delete for good now is unavailable, or
  // leaves no working restorable exclusion.
  it("an unreadable hold list leaves Delete for good now unavailable and the restorable choice working", async () => {
    sources.setSourceRules.mockRejectedValue(refusal(503, "HOLDS_UNREADABLE"));
    const user = show("admin");
    await exclude(user);
    const open = await dialog();
    const del = within(open).getByRole("radio", { name: "Delete for good now" });
    expect(del).toHaveAttribute("aria-disabled", "true");
    expect(del).toHaveAccessibleDescription("Loom couldn't read this namespace's legal holds. Try again in a minute.");
    expect(within(open).getByRole("radio", { name: "Keep a restorable copy for 89 days" })).toBeChecked();
    await user.click(within(open).getByRole("button", { name: "Exclude" }));
    await waitFor(() => expect(sources.excludeFromSource).toHaveBeenCalledTimes(1));
  });
});
