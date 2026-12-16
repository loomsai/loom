/**
 * Edit details: a save that committed with only lists and search behind closes the dialog and
 * reads the list again, as after a success; a failure keeps the dialog open. The edit is
 * guarded by the revision read as the dialog opens, which must be the one the list row
 * showed, and a conflict stores nothing.
 */
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";

// Revision 3, as the list row shows it: its text written at LISTED_AT, its title and tags.
const LISTED_AT = vi.hoisted(() => "2026-12-12T10:04:00");
const OPENED = vi.hoisted(() => ({ revision: 3, ingested_at: LISTED_AT, title: "Refunds", tags: [] as string[] }));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  updateKnowledgeMetadata: vi.fn(),
  liveRevision: vi.fn(async () => OPENED),
}));

import { liveRevision, updateKnowledgeMetadata, type KnowledgeEntry } from "../api";
import { ToastViewport } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { EditDocumentMetadataDialog } from "./EditDocumentMetadataDialog";

const ENTRY = {
  source_uri: "docs/refunds.md",
  title: "Refunds",
  description: "",
  tags: [],
  ingested_at: LISTED_AT,
} as unknown as KnowledgeEntry;

function open() {
  const onSaved = vi.fn();
  const onOpenChange = vi.fn();
  const onReload = vi.fn();
  render(
    <>
      <ToastViewport />
      <EditDocumentMetadataDialog
        open
        onOpenChange={onOpenChange}
        identity={{ org: "acme", namespace: "team" }}
        entry={ENTRY}
        onSaved={onSaved}
        onReload={onReload}
      />
    </>,
  );
  return { onSaved, onOpenChange, onReload };
}

async function mount() {
  const mounted = open();
  fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Refund escalation" } });
  const save = screen.getByRole("button", { name: "Save" });
  // Save waits for the revision the edit is guarded by.
  await waitFor(() => expect(save).toBeEnabled());
  fireEvent.click(save);
  return mounted;
}

describe("EditDocumentMetadataDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("closes and reads the list again on a save that committed with only search behind", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(
      new ApiError({ status: 503, code: "PUBLICATION_PENDING", detail: { retryable: false } }),
    );
    const { onSaved, onOpenChange } = await mount();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(await screen.findByText(/^Done, but lists and search have not caught up yet/)).toBeInTheDocument();
  });

  it("stays open on a failure", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    const { onSaved, onOpenChange } = await mount();
    // The failure is said: only then is it known that nothing closed.
    expect(await screen.findByText(/^Save failed: /)).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });

  it("saves over the revision read as it opened", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({
      updated: true,
      title: "Refund escalation",
      description: "",
      tags: [],
      chunks_reindexed: 0,
      outcome: "updated",
      revision: 3,
    });
    const { onSaved, onOpenChange } = await mount();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(liveRevision).toHaveBeenCalledWith({ org: "acme", namespace: "team" }, "docs/refunds.md", expect.anything());
    expect(vi.mocked(updateKnowledgeMetadata).mock.calls[0][2]).toMatchObject({
      title: "Refund escalation",
      expected_revision: 3,
    });
  });

  it("a failed revision read says why and saves nothing", async () => {
    vi.mocked(liveRevision).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Refund escalation" } });
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    // Enter in a field submits the form: still nothing is sent.
    fireEvent.submit(save);
    expect(updateKnowledgeMetadata).not.toHaveBeenCalled();
  });

  it("a document no write numbered is edited without a guard", async () => {
    vi.mocked(liveRevision).mockResolvedValueOnce({ ...OPENED, revision: 0 });
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({
      updated: true,
      title: "Refund escalation",
      description: "",
      tags: [],
      chunks_reindexed: 0,
    });
    const { onOpenChange } = await mount();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect("expected_revision" in vi.mocked(updateKnowledgeMetadata).mock.calls[0][2]).toBe(false);
  });

  it("a revision written since stores nothing, keeps the edit and offers Reload", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({
      updated: false,
      title: "Refunds",
      description: "",
      tags: [],
      chunks_reindexed: 0,
      outcome: "conflict",
      revision: 4,
      current: { revision: 4, content_sha256: "c", actor: "process:ci-bot", written_at: "2026-12-12T10:04:00Z" },
    });
    const { onSaved, onOpenChange, onReload } = await mount();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("docs/refunds.md changed since you opened it. Nothing was saved.");
    expect(alert).toHaveTextContent("Live now: revision 4 by ci-bot (agent)");
    expect(screen.getByLabelText("Title")).toHaveValue("Refund escalation");
    expect(onSaved).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledWith(true);
  });

  it("a document whose text was written since the list was read is not edited from the row", async () => {
    // Revision 4's text, newer than the row's title the form shows.
    vi.mocked(liveRevision).mockResolvedValueOnce({ ...OPENED, revision: 4, ingested_at: "2026-12-12T11:30:00" });
    const { onReload } = open();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("docs/refunds.md changed since the list was read.");
    expect(alert).toHaveTextContent("Live now: revision 4");
    // Nothing was sent, so the notice does not say nothing was saved.
    expect(alert).not.toHaveTextContent("Nothing was saved.");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledWith(true);
    expect(updateKnowledgeMetadata).not.toHaveBeenCalled();
  });

  it.each([{ title: "Refunds, by an agent" }, { tags: ["billing"] }])(
    "a document whose details were edited since the list was read is not edited from the row: %o",
    async (edited) => {
      // An edit of details keeps the revision and the text's write time.
      vi.mocked(liveRevision).mockResolvedValueOnce({ ...OPENED, ...edited });
      open();
      expect(await screen.findByRole("alert")).toHaveTextContent("docs/refunds.md changed since the list was read.");
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
      expect(updateKnowledgeMetadata).not.toHaveBeenCalled();
    },
  );

  it("a save that drops a held document's source tag says why, keeps the edit and opens the hold", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(
      new ApiError({
        status: 423,
        code: "LEGAL_HOLD",
        message: "'Refunds' is on legal hold H-7 (Matter 2026-14), so its source tags can't be removed.",
        detail: { hold_ids: ["H-7"], held: ["docs/refunds.md"], held_count: 1, namespace: "team" },
      }),
    );
    const { onSaved, onOpenChange } = await mount();
    expect(
      await screen.findByText("'Refunds' is on legal hold H-7 (Matter 2026-14), so its source tags can't be removed."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open the hold" })).toBeInTheDocument();
    expect(screen.queryByText(/^Save failed: /)).toBeNull();
    expect(screen.getByLabelText("Title")).toHaveValue("Refund escalation");
    expect(onSaved).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });

  it("a save the holds could not be checked for says nothing was saved", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(
      new ApiError({ status: 503, code: "HOLDS_UNREADABLE", message: "x", detail: { retryable: true } }),
    );
    await mount();
    expect(
      await screen.findByText("Loom couldn't check legal holds, so nothing was saved. Try again in a minute."),
    ).toBeInTheDocument();
  });

  it("a document deleted since the dialog opened says so and offers Reload", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(
      new ApiError({ status: 404, code: "NOT_FOUND", message: "no live document with source_uri='docs/refunds.md'" }),
    );
    const { onSaved, onReload } = await mount();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("docs/refunds.md is no longer in the Library. Nothing was saved.");
    expect(screen.queryByText(/^Save failed: /)).toBeNull();
    expect(onSaved).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalledWith(false);
  });
});
