import { cleanup, render, screen, waitFor } from "../test/rtl";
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
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
const sources = vi.hoisted(() => ({ listKnowledgeSources: vi.fn(), excludeFromSource: vi.fn() }));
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
    expect(sources.excludeFromSource).toHaveBeenCalledWith(PLACE, "notes", { add: [COPY.source_uri] });
    expect(await screen.findByText("Excluded Runbook. It left search.")).toBeInTheDocument();
    // The list is read again and the retired copy's row leaves; the search takes the focus.
    await waitFor(() => expect(api.listKnowledge.mock.calls.length).toBeGreaterThan(reads));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Actions for Runbook" })).toBeNull());
    await waitFor(() => expect(screen.getByLabelText("Search library")).toHaveFocus());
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
