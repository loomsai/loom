import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { ToastViewport } from "../components/Toast";
import { Documents } from "./Documents";

// A Library delete says what it does to the decisions mined from the document before the
// person confirms, and never waits on that read; the restore's notice says what came back;
// Recently deleted lists the place's deleted documents in place of the live list.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  deleteKnowledge: vi.fn(async () => ({})),
  inspectRemovalEffects: vi.fn(),
  liveRevision: vi.fn(async () => ({
    revision: 2,
    ingested_at: "2026-09-28T12:00:00Z",
    title: "Refund escalation",
    tags: ["source-kind:design_doc", "source:drive"],
  })),
  restoreKnowledge: vi.fn(),
  getKnowledge: vi.fn(async () => ({ found: true, content: "text" })),
  fetchKnowledgePreview: vi.fn(async () => null),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
const confirm = vi.hoisted(() => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/ConfirmDialog", () => confirm);

const ROW = {
  source_uri: "docs/refunds.md",
  title: "Refund escalation",
  description: "",
  tags: ["source-kind:design_doc", "source:drive"],
  ingested_at: "2026-09-28T12:00:00Z",
  chunk_count: 3,
  superseded: false,
  has_blob: false,
  blob_size: 0,
  blob_content_type: "",
  original_filename: "",
};

async function deleteRow() {
  render(
    <>
      <ToastViewport />
      <Documents />
    </>,
  );
  await screen.findByText("Refund escalation");
  await userEvent.click(screen.getByRole("button", { name: "Actions for Refund escalation" }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
}

describe("Library removals and the decisions mined from them", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({ rows: [ROW], next_cursor: null });
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      whoami: { authenticated: false },
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null });
  });

  it("counts the decisions a delete retires and keeps, and points a source's copy to its exclusion", async () => {
    api.inspectRemovalEffects.mockResolvedValue({ unfrozen: 2, frozen: 1 });
    await deleteRow();
    await waitFor(() => expect(confirm.confirmAction).toHaveBeenCalled());
    expect(api.inspectRemovalEffects).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      ["docs/refunds.md"],
      expect.anything(),
    );
    expect(confirm.confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message:
          "Its chunks leave search at once. 2 decisions mined from it will be retired; 1 a person kept stays and is marked 'Source gone'. A copy is kept for 89 days. Restoring it within 14 days also brings back its 2 decisions; after that, only the document comes back. drive writes it again at its next sync. To keep it out, use Exclude from its source… instead.",
      }),
    );
    await waitFor(() => expect(api.deleteKnowledge).toHaveBeenCalled());
  });

  it("says what a delete does without the decisions when their read failed", async () => {
    api.inspectRemovalEffects.mockResolvedValue(null);
    await deleteRow();
    await waitFor(() =>
      expect(confirm.confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({
          message: expect.stringMatching(
            /^Its chunks leave search at once\. Undo on the notice that follows brings it back/,
          ),
        }),
      ),
    );
  });

  it("says what came back of the decisions on Undo", async () => {
    api.inspectRemovalEffects.mockResolvedValue({ unfrozen: 3, frozen: 0 });
    api.restoreKnowledge.mockResolvedValue({
      restored: true,
      reason: "",
      doc_id: "d1",
      revision: 2,
      chunks_restored: 3,
      original: "none",
      decisions_restored: 2,
      decisions_not_restored: { replaced: 1, expired: 0 },
    });
    await deleteRow();
    await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
    expect(
      await screen.findByText("Restored Refund escalation and 2 of its 3 decisions; 1 was replaced since."),
    ).toBeInTheDocument();
  });

  it("opens Recently deleted in place of the live list, and goes back to it", async () => {
    render(<Documents />);
    await screen.findByText("Refund escalation");
    api.listKnowledge.mockResolvedValueOnce({
      rows: [
        {
          ...ROW,
          source_uri: "docs/old.md",
          title: "Old plan",
          superseded: true,
          deleted_at: "2026-12-03T14:12:00Z",
          deleted_reason: "person",
        },
      ],
      next_cursor: null,
    });
    await userEvent.click(screen.getAllByRole("button", { name: "Recently deleted" })[0]);
    expect(await screen.findByText("Deleted Dec 3, 2026")).toBeInTheDocument();
    expect(api.listKnowledge).toHaveBeenLastCalledWith(
      { org: "acme", namespace: "team" },
      expect.objectContaining({ deletedOnly: true }),
    );
    expect(screen.queryByLabelText("Search documents")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Back to documents" }));
    expect(await screen.findByLabelText("Search documents")).toBeInTheDocument();
  });
});
