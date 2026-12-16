import { cleanup, render, renderHook, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeEntry, MemoryListEntry } from "../../api";
import { DeletedMemoryFooter, PRIVACY_LINE, RETIRED_LINE, useDocumentsOfDecisions } from "./DeletedMemoryFooter";

// The line and actions under a deleted memory: a decision deleted for good for privacy
// offers nothing; one retired with a document that can still bring it back offers that
// document's restore first.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  restoreKnowledge: vi.fn(),
  restoreMemory: vi.fn(async () => ({ restored: true })),
}));
vi.mock("../../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../../api")>()), ...api }));
const confirm = vi.hoisted(() => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/ConfirmDialog", () => confirm);

const PLACE = { org: "acme", namespace: "eng", agent: "loom-ui" };

function memory(over: Partial<MemoryListEntry> = {}): MemoryListEntry {
  return {
    memory_key: "decision:rollout",
    memory_id: "m1",
    memory_type: "decision",
    confidence: 1,
    version: 3,
    created_at: "2026-12-01T10:00:00Z",
    expires_at: null,
    tombstoned_at: "2026-12-03T14:12:00Z",
    pinned: false,
    tags: [],
    agent: "loom-decisions",
    source_trace: "decision_cascade:deleted",
    ...over,
  };
}

const DOC = {
  source_uri: "docs/q4.md",
  title: "Q4 review",
  tags: [],
  ingested_at: "2026-11-01T10:00:00Z",
  chunk_count: 0,
  superseded: true,
  decisions_restorable_until: "2026-12-17T14:12:00Z",
  decisions_restorable_ids: ["m1"],
} as KnowledgeEntry;

function footer(entry: MemoryListEntry, docs: Map<string, KnowledgeEntry> | null, onRestored = vi.fn()) {
  render(<DeletedMemoryFooter entry={entry} place={PLACE} restoreReason={null} docs={docs} onRestored={onRestored} />);
  return onRestored;
}

describe("a deleted decision's footer", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if a repository's trunk, whose review restores nothing, offers a Restore.
  it("on a trunk says when the row was deleted and offers no Restore", () => {
    render(
      <DeletedMemoryFooter
        entry={memory({ source_trace: "" })}
        place={PLACE}
        restoreReason={null}
        restores={false}
        docs={null}
        onRestored={vi.fn()}
      />,
    );
    expect(screen.getByText(/^Deleted/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("offers nothing for a decision deleted for good for privacy", () => {
    footer(memory({ source_trace: "decision_cascade:privacy:retention" }), new Map());
    expect(screen.getByText(PRIVACY_LINE)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("restores the document that brings the decision back", async () => {
    api.restoreKnowledge.mockResolvedValue({
      restored: true,
      reason: "",
      decisions_restored: 3,
      decisions_not_restored: { replaced: 0, expired: 0 },
    });
    const onRestored = footer(memory(), new Map([["m1", DOC]]));
    expect(
      screen.getByText(
        "Retired because its source document Q4 review was deleted. Restoring the document by Dec 17, 2026 brings this decision back with it.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Restore its document…" }));
    expect(confirm.confirmAction).toHaveBeenCalledWith(expect.objectContaining({ confirmLabel: "Restore document" }));
    await waitFor(() =>
      expect(api.restoreKnowledge).toHaveBeenCalledWith({ org: "acme", namespace: "eng" }, "docs/q4.md"),
    );
    await waitFor(() => expect(onRestored).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: "Restore this decision only…" })).toBeInTheDocument();
  });

  it("keeps the restore of the decision alone when no document maps", async () => {
    footer(memory(), new Map());
    expect(screen.getByText(RETIRED_LINE)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Restore…" }));
    expect(confirm.confirmAction).toHaveBeenCalledWith(expect.objectContaining({ title: "Restore this decision?" }));
    await waitFor(() => expect(api.restoreMemory).toHaveBeenCalled());
  });

  it("reads the deleted documents while the last one read can still bring decisions back", async () => {
    const recent = new Date(Date.now() - 2 * 24 * 3600 * 1000).toISOString();
    const old = new Date(Date.now() - 30 * 24 * 3600 * 1000).toISOString();
    api.listKnowledge
      .mockResolvedValueOnce({ rows: [{ ...DOC, deleted_at: recent }], next_cursor: "c1" })
      .mockResolvedValueOnce({
        rows: [{ ...DOC, source_uri: "b.md", deleted_at: old, decisions_restorable_ids: ["m2"] }],
        next_cursor: "c2",
      });
    const { result } = renderHook(() => useDocumentsOfDecisions("acme", "eng", true, 0));
    await waitFor(() => expect(result.current?.get("m2")?.source_uri).toBe("b.md"));
    expect(api.listKnowledge).toHaveBeenCalledTimes(2);
    expect(api.listKnowledge).toHaveBeenLastCalledWith(
      { org: "acme", namespace: "eng" },
      expect.objectContaining({ deletedOnly: true, limit: 500, cursor: "c1" }),
    );
  });

  // Fails when a decision offers to restore a document past its source's retention, whose
  // restore the next retention pass would delete for good.
  it("maps no decision to a document past its source's retention", async () => {
    api.listKnowledge.mockResolvedValueOnce({
      rows: [{ ...DOC, past_retention: true, retention_days: 30 }],
      next_cursor: null,
    });
    const { result } = renderHook(() => useDocumentsOfDecisions("acme", "eng", true, 0));
    await waitFor(() => expect(result.current).not.toBeNull());
    expect(result.current?.get("m1")).toBeUndefined();
  });
});
