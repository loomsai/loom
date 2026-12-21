// The Library with a record time in the address (`?known_as_of=`): the document panel and
// the passage search read at that time, a document changed or restored since is marked,
// the panel lists the document's revisions, and nothing on the page writes.
import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage } from "../api";
import { NOT_ANSWERED } from "../lib/pastTimeWords";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { PAST_READ_ONLY, REVISIONS_NOT_READ } from "./DocumentAtTime";
import { Documents } from "./Documents";

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  getKnowledge: vi.fn(),
  fetchKnowledgePreview: vi.fn(),
  searchKnowledge: vi.fn(),
  documentRevisions: vi.fn(),
  getDatasets: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
const toastError = vi.hoisted(() => vi.fn());
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toastError,
}));

const THEN = "2030-01-01T09:00:00Z";
const URI = "docs/handbook.md";
const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: THEN,
  namespace: "team",
  complete: false,
  gaps: [{ kind: "documents", reason: "todays", count: 1 }],
  todays: ["access", "title", "tags"],
  summary: "Documents as recorded at 2030-01-01 09:00:00 UTC in namespace team: incomplete.",
};
const ROWS = [
  { source_uri: URI, title: "Handbook", original_filename: "handbook.md", description: "", tags: [], has_blob: true },
];
/** The handbook as its first ingestion wrote it: rewritten since, and restored at some point. */
const OLD = {
  found: true,
  source_uri: URI,
  title: "Handbook",
  content: null,
  revision: 1,
  as_recorded: "identified",
  passages: [
    { chunk_idx: 0, doc_version: 7, content: "Roll back with the last tag.", section_path: ["Deploys"] },
    { chunk_idx: 1, doc_version: 7, content: "Then page the owner." },
  ],
  recorded_at: "2029-12-30T10:00:00Z",
  superseded_at: "2030-01-02T08:00:00Z",
  since: "changed",
  restored_since: true,
  history_coverage: COVERAGE,
};
const REVISIONS = [
  { doc_version: 9, revision: 2, recorded_at: "2030-01-02T08:00:00Z", retired_at: null, passages: 3 },
  { doc_version: 7, revision: 1, recorded_at: "2029-12-30T10:00:00Z", retired_at: "2030-01-02T08:00:00Z", passages: 2 },
];

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

async function openHandbook(address: string): Promise<HTMLElement> {
  history.replaceState(null, "", address);
  render(<Documents />);
  await settle();
  fireEvent.click(screen.getByRole("button", { name: "Preview Handbook" }));
  await settle();
  return screen.getByRole("dialog");
}

describe("The Library at a record time", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({ rows: ROWS, next_cursor: null });
    api.getKnowledge.mockResolvedValue(OLD);
    api.fetchKnowledgePreview.mockResolvedValue(null);
    api.documentRevisions.mockResolvedValue(REVISIONS);
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "w", org: "acme", roles: ["WRITER"], namespaces: ["team"] },
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      pendingDocSourceUri: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    history.replaceState(null, "", "/");
  });

  // Fails if the panel's read leaves the time out or fetches the original file, if a
  // document changed or restored since is drawn unmarked, if today's title is not named
  // as today's, or if the panel of then offers a write.
  it("reads the panel at the time, marks the document and takes no write", async () => {
    const dialog = await openHandbook(`/documents?known_as_of=${THEN}`);
    expect(api.getKnowledge).toHaveBeenLastCalledWith(expect.objectContaining({ namespace: "team" }), URI, {
      knownAsOf: THEN,
    });
    expect(api.fetchKnowledgePreview).not.toHaveBeenCalled();
    expect(screen.getByLabelText("As recorded at")).toHaveValue(THEN);
    expect(within(dialog).getByText("changed since")).toBeInTheDocument();
    expect(within(dialog).getByText("may have been deleted then")).toBeInTheDocument();
    expect(within(dialog).getByText(/The title and tags are today's/)).toBeInTheDocument();
    const passages = within(dialog).getByRole("list", { name: "Passages recorded then" });
    expect(within(passages).getAllByRole("listitem")).toHaveLength(2);
    expect(within(passages).getByText("Roll back with the last tag.")).toBeInTheDocument();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);
    const edit = within(dialog).getByRole("button", { name: "Edit content" });
    expect(edit).toHaveAttribute("aria-disabled", "true");
    expect(edit).toHaveAccessibleDescription(PAST_READ_ONLY);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if two ingestions live at the time, whose passages share an index, are drawn
  // as rows React cannot tell apart, or under one label that does not say which
  // ingestion wrote which.
  it("draws the passages of two live ingestions as rows of their own", async () => {
    api.getKnowledge.mockResolvedValue({
      ...OLD,
      passages: [
        { chunk_idx: 0, doc_version: 5, revision: 1, content: "Roll back with the last tag." },
        { chunk_idx: 0, doc_version: 7, revision: 2, content: "Roll back with the tag before." },
      ],
    });
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      const dialog = await openHandbook(`/documents?known_as_of=${THEN}`);
      const passages = within(dialog).getByRole("list", { name: "Passages recorded then" });
      expect(within(passages).getAllByRole("listitem")).toHaveLength(2);
      expect(within(passages).getByText("Passage 1 · revision 1")).toBeInTheDocument();
      expect(within(passages).getByText("Passage 1 · revision 2")).toBeInTheDocument();
      const sameKey = logged.mock.calls.filter((call) => String(call[0]).includes("same key"));
      expect(sameKey).toEqual([]);
    } finally {
      logged.mockRestore();
    }
  });

  // Fails if the list is not read for the one document, if a retired ingestion reads as
  // live, or if choosing a row asks for a time instead of that revision.
  it("lists the revisions and opens the one chosen", async () => {
    const dialog = await openHandbook(`/documents?known_as_of=${THEN}`);
    // Read when the list is opened, not with the panel.
    expect(api.documentRevisions).not.toHaveBeenCalled();
    const list = within(dialog).getByRole("region", { name: "Revisions" });
    fireEvent.click(within(list).getByRole("button", { name: "Revisions" }));
    await settle();
    expect(api.documentRevisions).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, URI, expect.anything());
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("live");
    expect(rows[0]).toHaveTextContent("3 passages");
    expect(rows[1]).toHaveTextContent("retired");
    fireEvent.click(within(list).getByRole("button", { name: "Revision 1" }));
    await settle();
    expect(api.getKnowledge).toHaveBeenLastCalledWith(expect.objectContaining({ namespace: "team" }), URI, {
      revision: 1,
    });
  });

  // Fails if the search runs on today's passages, searches other places, draws a hit of
  // a document changed since without its mark, or folding Dates hides the time and the
  // coverage of the hits, or takes the time's field, and the focus in it, away once the
  // time is cleared.
  it("finds passages at the time and marks the hits", async () => {
    api.searchKnowledge.mockResolvedValue({
      results: [
        {
          source_uri: URI,
          chunk_idx: 0,
          content: "Roll back with the last tag.",
          section: "",
          score: 1,
          since: "changed",
        },
      ],
      coverage: COVERAGE,
    });
    history.replaceState(null, "", `/documents?known_as_of=${THEN}`);
    render(<Documents />);
    await settle();
    fireEvent.click(screen.getAllByRole("button", { name: "Find a passage" })[0]);
    fireEvent.change(screen.getByLabelText("Passage to find"), { target: { value: "roll back" } });
    fireEvent.click(screen.getByRole("button", { name: "Find" }));
    await settle();
    expect(api.searchKnowledge).toHaveBeenCalledTimes(1);
    expect(api.searchKnowledge).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      "roll back",
      10,
      expect.objectContaining({ knownAsOf: THEN, namespaces: [] }),
    );
    const hits = screen.getByRole("list", { name: "Passages found" });
    expect(within(hits).getByText("changed since")).toBeInTheDocument();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);

    // Folded, Dates hides the empty date range; the time and its coverage stay.
    const dates = screen.getAllByRole("button", { name: "Dates, some in force" })[0];
    fireEvent.click(dates);
    expect(dates).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("group", { name: "Document dates" })).toBeNull();
    expect(screen.getByLabelText("As recorded at")).toHaveValue(THEN);
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);

    // Another time whose search fails: the hits of the first time go, and so does the
    // coverage that described them.
    api.searchKnowledge.mockRejectedValue(new Error("down"));
    fireEvent.change(screen.getByLabelText("As recorded at"), { target: { value: "2030-02-01T09:00:00Z" } });
    fireEvent.click(screen.getByRole("button", { name: "Show" }));
    await settle();
    expect(api.searchKnowledge).toHaveBeenLastCalledWith(
      expect.anything(),
      "roll back",
      10,
      expect.objectContaining({ knownAsOf: "2030-02-01T09:00:00Z" }),
    );
    expect(screen.queryByRole("list", { name: "Passages found" })).toBeNull();
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();

    // Folded again and the time cleared there: its field stays, with the focus in it.
    fireEvent.click(screen.getAllByRole("button", { name: "Dates, some in force" })[0]);
    expect(screen.queryByRole("group", { name: "Document dates" })).toBeNull();
    const show = screen.getByRole("button", { name: "Show" });
    fireEvent.change(screen.getByLabelText("As recorded at"), { target: { value: "" } });
    show.focus();
    fireEvent.click(show);
    await settle();
    expect(screen.getByLabelText("As recorded at")).toHaveValue("");
    expect(show).toHaveFocus();
  });

  // Fails if a list the server did not answer (a failed read, a copy with no history)
  // reads as a document that has no revision.
  it("says when the revisions could not be read", async () => {
    api.documentRevisions.mockResolvedValue(null);
    const dialog = await openHandbook(`/documents?known_as_of=${THEN}`);
    const list = within(dialog).getByRole("region", { name: "Revisions" });
    fireEvent.click(within(list).getByRole("button", { name: "Revisions" }));
    await settle();
    expect(within(list).getByRole("alert")).toHaveTextContent(REVISIONS_NOT_READ);
    expect(within(list).queryByText("No stored revision.")).toBeNull();
  });

  // Fails if an answer with no block (today's document, from a server that did not read
  // the time) is drawn as the document of then.
  it("shows nothing of an answer that carries no coverage", async () => {
    api.getKnowledge.mockResolvedValue({ found: true, source_uri: URI, content: "today's text" });
    const dialog = await openHandbook(`/documents?known_as_of=${THEN}`);
    expect(toastError).toHaveBeenCalledWith("Open failed", expect.objectContaining({ message: NOT_ANSWERED }), {
      read: true,
    });
    expect(within(dialog).getByText("The document could not be read at the time set.")).toBeInTheDocument();
    expect(within(dialog).queryByText("today's text")).toBeNull();
  });

  // The control: with no time the panel is today's read and its writes are offered.
  it("reads today's document and offers the writes with no time set", async () => {
    api.getKnowledge.mockResolvedValue({ found: true, source_uri: URI, content: "today's text" });
    const dialog = await openHandbook("/documents");
    expect(api.getKnowledge).toHaveBeenLastCalledWith(expect.objectContaining({ namespace: "team" }), URI, {});
    expect(api.fetchKnowledgePreview).toHaveBeenCalled();
    expect(within(dialog).getByRole("button", { name: "Edit content" })).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
  });
});
