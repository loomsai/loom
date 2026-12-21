// A legal hold in the Library: a held row's badge, and a bulk delete a hold refused, whose
// held rows can be deselected and the rest deleted.
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { ApiError } from "../lib/errors";
import { forgetPlacements } from "../lib/legalHolds";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Documents } from "./Documents";

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  listCollections: vi.fn(),
  bulkDeleteKnowledge: vi.fn(),
  listMine: vi.fn(),
  listGrants: vi.fn(),
  getKnowledge: vi.fn(async () => ({ found: true, content: "text" })),
  fetchKnowledgePreview: vi.fn(async () => null),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
const holds = vi.hoisted(() => ({ listLegalHolds: vi.fn() }));
vi.mock("../api/legalHolds", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/legalHolds")>()),
  ...holds,
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
const toasts = vi.hoisted(() => ({ toast: vi.fn(), toastError: vi.fn(), toastWithId: vi.fn() }));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  ...toasts,
}));

const doc = (source_uri: string, title: string, held = false) => ({
  namespace: "team",
  source_uri,
  title,
  description: "",
  tags: [],
  ingested_at: "2026-09-28T12:00:00Z",
  chunk_count: 2,
  superseded: false,
  has_blob: false,
  ...(held ? { on_hold: true, hold_ids: ["H-7"] } : {}),
});

const ROWS = [doc("q4.md", "Q4 pricing review", true), doc("plan.md", "Team plan"), doc("drain.md", "Drain a lane")];

const HELD = new ApiError({
  status: 423,
  code: "LEGAL_HOLD",
  message: "1 of these 3 documents is preserved by a namespace admin, so nothing was deleted.",
  detail: { held_count: 1, held: ["q4.md"], hold_ids: ["H-7"] },
});

describe("Legal holds in the Library", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    api.listKnowledge.mockResolvedValue({ rows: ROWS, next_cursor: null });
    holds.listLegalHolds.mockResolvedValue({
      holds: [
        {
          hold_id: "H-7",
          namespace: "team",
          state: "active",
          reason: "Matter 2026-14",
          targets: [],
          placed_by: "human:ana@acme.com",
          placed_at: "2025-12-03 10:00:00",
          coverage: [],
          documents: 1,
        },
      ],
      next_cursor: null,
      partial: false,
      placement: "not_in_release",
    });
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "ana", org: "acme", roles: ["ADMIN"], namespaces: ["team"] },
      myNamespaces: [{ namespace: "team", role: "admin", status: "active", kind: "memory" } as never],
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      pendingDocSourceUri: null,
    });
    history.replaceState(null, "", "/documents");
  });
  afterEach(() => {
    cleanup();
    forgetPlacements();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
    history.replaceState(null, "", "/");
  });

  it("links a held row to its hold, with the hold's facts read once for the page", async () => {
    render(<Documents />);
    const badge = await screen.findByRole("link", { name: "On legal hold H-7, open the hold" });
    expect(badge.getAttribute("href")).toContain("hold=H-7");
    await waitFor(() =>
      expect(holds.listLegalHolds).toHaveBeenCalledWith(
        { org: "acme", namespace: "team" },
        { namespaces: ["team"], limit: 200 },
        expect.anything(),
      ),
    );
  });

  it.each([
    ["open", true],
    ["not_in_release", false],
  ] as const)("offers Place legal hold to the namespace's admin by the placement (%s)", async (placement, shown) => {
    // No row is held, so the page reads no hold: the menu asks as it opens.
    api.listKnowledge.mockResolvedValue({ rows: ROWS.slice(1), next_cursor: null });
    holds.listLegalHolds.mockResolvedValue({ holds: [], next_cursor: null, partial: false, placement });
    render(<Documents />);
    await screen.findByText("Team plan");
    expect(holds.listLegalHolds).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Actions for Team plan" }));
    expect(await screen.findByRole("menuitem", { name: /Preview/ })).toBeInTheDocument();
    await waitFor(() => expect(holds.listLegalHolds).toHaveBeenCalledTimes(1));
    if (shown) expect(await screen.findByRole("menuitem", { name: /Place legal hold/ })).toBeInTheDocument();
    else {
      await act(async () => {
        await new Promise((r) => setTimeout(r, 30));
      });
      expect(screen.queryByRole("menuitem", { name: /Place legal hold/ })).toBeNull();
    }
  });

  it("deletes nothing when a hold refuses, then deselects the held row and deletes the rest", async () => {
    api.bulkDeleteKnowledge
      .mockRejectedValueOnce(HELD)
      .mockImplementationOnce(async (_id: unknown, uris: string[]) => ({ results: [], total_tombstoned: uris.length }));
    render(<Documents />);
    await screen.findByText("Team plan");
    for (const title of ["Q4 pricing review", "Team plan", "Drain a lane"])
      await userEvent.click(screen.getByRole("checkbox", { name: `Select ${title}` }));
    await userEvent.click(within(screen.getByLabelText("Search and filters")).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(toasts.toast).toHaveBeenCalledWith(
        "Nothing was deleted: 1 of 3 documents is preserved by a namespace admin (H-7).",
        "error",
        expect.objectContaining({ action: expect.objectContaining({ label: "Deselect it and delete 2" }) }),
      ),
    );
    const refusal = toasts.toast.mock.calls.find((c) => c[1] === "error");
    await act(async () => refusal?.[2].action.run());
    await waitFor(() => expect(api.bulkDeleteKnowledge).toHaveBeenCalledTimes(2));
    expect(api.bulkDeleteKnowledge.mock.calls[1][1]).toEqual(["plan.md", "drain.md"]);
    await waitFor(() => expect(toasts.toast).toHaveBeenCalledWith("Deleted 2 documents", "ok"));
    expect(screen.getByRole("checkbox", { name: "Select Q4 pricing review" })).not.toBeChecked();
  });
});
