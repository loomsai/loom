import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { axeViolations } from "../../test/axe";
import { DELETED_EMPTY, DELETED_NOT_AVAILABLE, RecentlyDeleted } from "./RecentlyDeleted";

// The Library's Recently deleted view: one place's deleted documents, each with why it was
// deleted and its one action; a search over the rows read so far; Load more.

const api = vi.hoisted(() => ({ listKnowledge: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../../api")>()), ...api }));
const confirm = vi.hoisted(() => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/ConfirmDialog", () => confirm);
const exclusion = vi.hoisted(() => ({ sendExclusion: vi.fn(async () => true) }));
vi.mock("../../lib/sourceExclusion", () => exclusion);

const PLACE = { org: "acme", namespace: "eng" };

function entry(uri: string, over: Record<string, unknown> = {}) {
  return {
    source_uri: uri,
    title: uri.replace(".md", ""),
    tags: [],
    ingested_at: "2026-11-01T10:00:00Z",
    chunk_count: 0,
    superseded: true,
    deleted_at: "2026-12-03T14:12:00Z",
    deleted_reason: "person",
    deleted_source: "",
    deleted_by: "",
    decisions_retired: 0,
    decisions_restorable: 0,
    decisions_restorable_until: null,
    decisions_restorable_ids: [],
    ...over,
  };
}

function view(onRestore = vi.fn(async () => {}), writeReason: string | null = null) {
  return render(
    <RecentlyDeleted place={PLACE} placeName="eng" writeReason={writeReason} onBack={vi.fn()} onRestore={onRestore} />,
  );
}

describe("Recently deleted", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({
      rows: [
        entry("q4.md", {
          decisions_retired: 4,
          decisions_restorable: 4,
          decisions_restorable_until: "2026-12-17T14:12:00Z",
          deleted_by: "ana",
        }),
        entry("calls.md", { deleted_reason: "excluded", deleted_source: "board-calls" }),
        entry("gone.md", { deleted_reason: "store_retired", deleted_source: "board-calls" }),
      ],
      next_cursor: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    api.listKnowledge.mockReset();
  });

  it("reads the place's deleted documents and says why each went", async () => {
    const { container } = view();
    expect(
      await screen.findByText("Deleted Dec 3, 2026 by ana · 4 decisions come back if restored by Dec 17, 2026"),
    ).toBeInTheDocument();
    expect(screen.getByText("Excluded from board-calls on Dec 3, 2026")).toBeInTheDocument();
    expect(api.listKnowledge).toHaveBeenCalledWith(PLACE, expect.objectContaining({ deletedOnly: true, limit: 200 }));
    expect(screen.getByText(/Deleted documents of eng, newest first/)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("restores a document, asking first when its source may delete it again", async () => {
    const onRestore = vi.fn(async () => {});
    view(onRestore);
    await userEvent.click(await screen.findByRole("button", { name: "Restore q4" }));
    expect(confirm.confirmAction).not.toHaveBeenCalled();
    expect(onRestore).toHaveBeenCalledWith(PLACE, "q4.md", "q4");
    await userEvent.click(await screen.findByRole("button", { name: "Restore gone" }));
    expect(confirm.confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ message: "board-calls no longer lists it, so its next sync may delete it again." }),
    );
    await waitFor(() => expect(onRestore).toHaveBeenCalledWith(PLACE, "gone.md", "gone"));
  });

  it("lets an excluded copy back in through its source, never restores it", async () => {
    const onRestore = vi.fn(async () => {});
    view(onRestore);
    await userEvent.click(await screen.findByRole("button", { name: "Let back in calls" }));
    await waitFor(() =>
      expect(exclusion.sendExclusion).toHaveBeenCalledWith(
        PLACE,
        "board-calls",
        { source_uri: "calls.md", title: "calls" },
        "let-in",
      ),
    );
    expect(onRestore).not.toHaveBeenCalled();
  });

  it("filters the rows read by title, filename and address, and reads more", async () => {
    api.listKnowledge.mockResolvedValueOnce({ rows: [entry("a.md")], next_cursor: "c1" });
    api.listKnowledge.mockResolvedValueOnce({ rows: [entry("zeta.md")], next_cursor: null });
    view();
    await screen.findByText("a");
    await userEvent.type(screen.getByLabelText("Search recently deleted"), "zeta tag:x");
    expect(
      screen.getByText("No match among the 1 most recently deleted documents. Load more to search older ones."),
    ).toBeInTheDocument();
    expect(screen.getByText(/tag:… is not applied here/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("zeta")).toBeInTheDocument();
    expect(api.listKnowledge).toHaveBeenLastCalledWith(PLACE, expect.objectContaining({ cursor: "c1" }));
  });

  it("says when nothing was deleted, and when the server does not know the view", async () => {
    api.listKnowledge.mockResolvedValueOnce({ rows: [], next_cursor: null });
    view();
    expect(await screen.findByText(DELETED_EMPTY)).toBeInTheDocument();
    cleanup();
    api.listKnowledge.mockResolvedValueOnce({ rows: [], next_cursor: null, ignored_args: ["deleted_only"] });
    view();
    expect(await screen.findByText(DELETED_NOT_AVAILABLE)).toBeInTheDocument();
  });

  it("keeps Restore in view, unavailable with why, for a reader", async () => {
    view(
      vi.fn(async () => {}),
      "You can read this namespace but not write to it.",
    );
    const button = await screen.findByRole("button", { name: "Restore q4" });
    expect(button).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when a copy past its source's retention offers a restore the next retention pass
  // would delete for good, or when its button does not say why.
  it("keeps Restore and Let back in unavailable on a copy past its source's retention", async () => {
    const past = { past_retention: true, retention_days: 30, tags: ["source:board-calls"] };
    api.listKnowledge.mockReset();
    api.listKnowledge.mockResolvedValue({
      rows: [
        entry("q4.md", { ...past, deleted_reason: "source_retired", deleted_source: "board-calls" }),
        entry("calls.md", { ...past, deleted_reason: "excluded", deleted_source: "board-calls" }),
      ],
      next_cursor: null,
    });
    const onRestore = vi.fn(async () => {});
    view(onRestore);
    const reason =
      "Past board-calls's 30-day retention: restoring it would delete it for good at the next retention pass";
    const restore = await screen.findByRole("button", { name: "Restore q4" });
    const letIn = screen.getByRole("button", { name: "Let back in calls" });
    for (const button of [restore, letIn]) {
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(reason);
      await userEvent.click(button);
    }
    expect(onRestore).not.toHaveBeenCalled();
    expect(exclusion.sendExclusion).not.toHaveBeenCalled();
  });
});
