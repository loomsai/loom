import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type CodeRepoSummary, listCodeRepos } from "../api";
import { listLegalHolds, placeLegalHold, updateLegalHold, type LegalHold } from "../api/legalHolds";
import { listKnowledgeSources } from "../api/knowledgeSources";
import {
  coverageLine,
  NOT_IN_RELEASE,
  NOT_READY,
  PlaceLegalHoldDialog,
  placeErrorCopy,
  repositoriesIn,
  TARGETS_NOT_READY,
} from "./PlaceLegalHoldDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listCodeRepos: vi.fn(),
}));

vi.mock("../api/legalHolds", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/legalHolds")>()),
  placeLegalHold: vi.fn(),
  updateLegalHold: vi.fn(),
  listLegalHolds: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(),
}));

const DRAFT: LegalHold = {
  hold_id: "",
  namespace: "eng",
  state: "active",
  reason: "Matter 2026-14",
  targets: [{ kind: "source", value: "weekly-planning", source_state: "live", title: "" }],
  placed_by: "human:ana@acme.com",
  placed_at: null,
  updated_by: "",
  updated_at: null,
  released_by: "",
  released_at: null,
  coverage: [{ target: "source:weekly-planning", documents: 31 }],
  documents: 31,
};

const source = (name: string, extra: Record<string, unknown> = {}) =>
  ({ name, credential_mode: "shared", access: "namespace", ...extra }) as never;

const refusal = (status: number, code: string, detail: Record<string, unknown>, message = "server words") =>
  new ApiError({ status, code, message, detail });

const repo = (namespace: string, docs: Record<string, unknown> | null) =>
  ({ namespace, repo: "acme/handbook", repo_key: "git.example/acme/handbook", documents: docs }) as never;

beforeEach(() => {
  vi.mocked(listCodeRepos).mockResolvedValue([]);
  vi.mocked(listKnowledgeSources).mockResolvedValue({
    sources: [
      source("weekly-planning"),
      source("mirror", { access: "mirrored" }),
      source("worker-drive", { kind: "mcp" }),
    ],
    enabled: true,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function fillIn() {
  const user = userEvent.setup();
  const onPlaced = vi.fn();
  render(<PlaceLegalHoldDialog org="acme" namespace="eng" onClose={() => {}} onPlaced={onPlaced} />);
  const dialog = await screen.findByRole("dialog", { name: "New legal hold" });
  await user.type(within(dialog).getByLabelText("Matter or reason"), "Matter 2026-14");
  await user.click(await within(dialog).findByLabelText("weekly-planning"));
  return { user, dialog, onPlaced };
}

describe("PlaceLegalHoldDialog", () => {
  it("checks the coverage, then places", async () => {
    vi.mocked(placeLegalHold)
      .mockResolvedValueOnce({ hold: DRAFT, placed: false })
      .mockResolvedValueOnce({ hold: { ...DRAFT, hold_id: "H-1" }, placed: true });
    const { user, dialog, onPlaced } = await fillIn();
    expect(within(dialog).getByLabelText("mirror (its copies live elsewhere)")).toBeDisabled();
    // A worker's source, as the server's `served`: it refuses the target.
    expect(within(dialog).getByLabelText("worker-drive (its copies live elsewhere)")).toBeDisabled();
    await user.click(within(dialog).getByRole("button", { name: "Check coverage" }));
    expect(await within(dialog).findByText("Covers 31 documents: weekly-planning 31")).toBeInTheDocument();
    expect(vi.mocked(placeLegalHold).mock.calls[0][1]).toEqual({
      reason: "Matter 2026-14",
      targets: [{ kind: "source", value: "weekly-planning" }],
      dry_run: true,
    });
    await user.click(within(dialog).getByRole("button", { name: "Place" }));
    await waitFor(() => expect(onPlaced).toHaveBeenCalledWith(expect.objectContaining({ hold_id: "H-1" })));
  });

  // Fails when the dry run's count of documents past their source's retention is not
  // said before the hold is placed, or when a zero or unread count says anything.
  it("warns of the documents past their source's retention the hold would keep", async () => {
    vi.mocked(placeLegalHold).mockResolvedValueOnce({
      hold: { ...DRAFT, conflicts: { past_retention: 3 } },
      placed: false,
    });
    const { user, dialog } = await fillIn();
    await user.click(within(dialog).getByRole("button", { name: "Check coverage" }));
    expect(
      await within(dialog).findByText(
        "3 of these documents are past their source's retention. The hold keeps them until it is released; then they are deleted.",
      ),
    ).toBeInTheDocument();
    cleanup();
    for (const conflicts of [{ past_retention: 0 }, null]) {
      vi.mocked(placeLegalHold).mockResolvedValueOnce({ hold: { ...DRAFT, conflicts }, placed: false });
      const again = await fillIn();
      await again.user.click(within(again.dialog).getByRole("button", { name: "Check coverage" }));
      await within(again.dialog).findByText("Covers 31 documents: weekly-planning 31");
      expect(within(again.dialog).queryByText(/past (its|their) source's retention/)).toBeNull();
      cleanup();
    }
  });

  // Fails when the dry run's count of documents an exclusion rule matched is not said
  // beside the retention count before the hold is placed.
  it("warns of the documents an exclusion rule matched the hold would keep", async () => {
    vi.mocked(placeLegalHold).mockResolvedValueOnce({
      hold: { ...DRAFT, conflicts: { past_retention: 3, rule_matched: 1 } },
      placed: false,
    });
    const { user, dialog } = await fillIn();
    await user.click(within(dialog).getByRole("button", { name: "Check coverage" }));
    expect(
      await within(dialog).findByText(
        "3 of these documents are past their source's retention and 1 matches an exclusion rule. The hold keeps them until it is released; then they are deleted.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [refusal(409, "PRECONDITION_FAILED", { reason: "holds_not_in_release" }), NOT_IN_RELEASE],
    [refusal(503, "OVERLOADED", { reason: "holds_not_ready", retry_after_s: 30 }), NOT_READY],
  ])("replaces Place with the placement refusal and keeps the coverage", async (err, copy) => {
    vi.mocked(placeLegalHold).mockResolvedValueOnce({ hold: DRAFT, placed: false }).mockRejectedValueOnce(err);
    const { user, dialog } = await fillIn();
    await user.click(within(dialog).getByRole("button", { name: "Check coverage" }));
    await user.click(await within(dialog).findByRole("button", { name: "Place" }));
    expect(await within(dialog).findByText(copy)).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Place" })).toBeNull();
    expect(within(dialog).getByText("Covers 31 documents: weekly-planning 31")).toBeInTheDocument();
  });

  it("words the limits and a table TTL by its kind, never the server's message", () => {
    expect(placeErrorCopy(refusal(400, "BAD_CONFIG", { reason: "hold_limit" })).text).toMatch(/200 active legal holds/);
    expect(placeErrorCopy(refusal(400, "BAD_CONFIG", { reason: "target_limit" })).text).toMatch(/up to 500 targets/);
    const ns = placeErrorCopy(
      refusal(400, "BAD_CONFIG", { reason: "table_ttl", ttl: "namespace", retention_days: 30 }),
    );
    expect(ns.text).toBe(
      "This namespace deletes documents after 30 days (namespace retention), which can't honour a legal hold. Turn namespace retention off first, or use a source's retention.",
    );
    const deployment = placeErrorCopy(refusal(400, "BAD_CONFIG", { reason: "table_ttl", ttl: "deployment" }));
    expect(deployment.text).toMatch(/^This deployment deletes documents or their chunks by age/);
    expect(deployment.text).not.toContain("server words");
    expect(placeErrorCopy(refusal(503, "OVERLOADED", {})).text).toBe("Loom is busy. Try again in a minute.");
  });

  it("from a document's menu, adds it to an active hold", async () => {
    const h7 = { ...DRAFT, hold_id: "H-7" };
    vi.mocked(listLegalHolds).mockResolvedValue({
      holds: [h7, { ...DRAFT, hold_id: "H-2", state: "released" }],
      next_cursor: null,
      partial: false,
      placement: "open",
    });
    const added = { ...h7, documents: 32 };
    const noneRuns = {} as never;
    vi.mocked(updateLegalHold)
      .mockResolvedValueOnce({ hold: added, would_run: noneRuns, changed: false })
      .mockResolvedValueOnce({ hold: added, would_run: noneRuns, changed: true });
    const user = userEvent.setup();
    const onPlaced = vi.fn();
    render(
      <PlaceLegalHoldDialog
        org="acme"
        namespace="eng"
        from={{ kind: "document", value: "docs://q4.md", title: "Q4 pricing review" }}
        onClose={() => {}}
        onPlaced={onPlaced}
      />,
    );
    const dialog = await screen.findByRole("dialog", { name: "Place a legal hold on 'Q4 pricing review'?" });
    expect(within(dialog).getByLabelText("Matter or reason")).toBeInTheDocument();
    // A released hold takes no target.
    expect(within(dialog).queryByRole("radio", { name: /H-2/ })).toBeNull();
    await user.click(await within(dialog).findByRole("radio", { name: "Add to H-7 · Matter 2026-14" }));
    expect(within(dialog).queryByLabelText("Matter or reason")).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Check coverage" }));
    expect(vi.mocked(updateLegalHold).mock.calls[0][1]).toEqual({
      hold_id: "H-7",
      add_targets: [{ kind: "document", value: "docs://q4.md" }],
      dry_run: true,
    });
    await user.click(await within(dialog).findByRole("button", { name: "Add to hold" }));
    await waitFor(() => expect(onPlaced).toHaveBeenCalledWith(expect.objectContaining({ hold_id: "H-7" })));
    expect(placeLegalHold).not.toHaveBeenCalled();
  });
});

describe("PlaceLegalHoldDialog: mirrored sources and repository documents", () => {
  // Fails when a source synced into the namespace's mirror cannot be held, or when a
  // repository whose documents live in the namespace is not offered as a target.
  it("offers a mirrored source and the namespace's repository documents", async () => {
    vi.mocked(listKnowledgeSources).mockResolvedValue({
      sources: [source("drive", { access: "mirrored", kind: "gdrive" }), source("mirror", { access: "mirrored" })],
      enabled: true,
    });
    vi.mocked(listCodeRepos).mockResolvedValue([
      repo("eng", { repo_id: "9dc8f06881", namespace: "eng", count: 12 }),
      repo("eng-feature", { repo_id: "9dc8f06881", namespace: "eng", count: 12 }),
      repo("other", { repo_id: "0123456789", namespace: "other", count: 3 }),
    ]);
    const hold: LegalHold = {
      ...DRAFT,
      targets: [
        { kind: "source", value: "drive", source_state: "live", title: "" },
        { kind: "repository", value: "9dc8f06881", title: "" },
      ],
      coverage: [
        { target: "source:drive", documents: 0, mirrored: true },
        { target: "repository:9dc8f06881", documents: 12, mirrored: false },
      ],
      documents: 12,
    };
    vi.mocked(placeLegalHold).mockResolvedValueOnce({ hold, placed: false });
    const user = userEvent.setup();
    render(<PlaceLegalHoldDialog org="acme" namespace="eng" onClose={() => {}} onPlaced={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "New legal hold" });
    await user.type(within(dialog).getByLabelText("Matter or reason"), "Matter 2026-14");
    await user.click(await within(dialog).findByLabelText("drive (copies in the mirror)"));
    expect(within(dialog).getByLabelText("mirror (its copies live elsewhere)")).toBeDisabled();
    await user.click(await within(dialog).findByLabelText("git.example/acme/handbook (12 documents)"));
    expect(within(dialog).queryByText(/0123456789|3 documents/)).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Check coverage" }));
    expect(vi.mocked(placeLegalHold).mock.calls[0][1]).toEqual({
      reason: "Matter 2026-14",
      targets: [
        { kind: "source", value: "drive" },
        { kind: "repository", value: "repo:9dc8f06881" },
      ],
      dry_run: true,
    });
    expect(
      await within(dialog).findByText(
        "Covers 12 documents: drive: copies in the mirror are kept (not counted), git.example/acme/handbook 12",
      ),
    ).toBeInTheDocument();
  });

  it("offers no repository where none keeps its documents, or when the read fails", async () => {
    vi.mocked(listCodeRepos).mockRejectedValueOnce(new Error("forbidden"));
    render(<PlaceLegalHoldDialog org="acme" namespace="eng" onClose={() => {}} onPlaced={() => {}} />);
    const dialog = await screen.findByRole("dialog", { name: "New legal hold" });
    await within(dialog).findByLabelText("weekly-planning");
    expect(within(dialog).queryByText("Repository documents")).toBeNull();
    expect(
      repositoriesIn(
        [repo("eng", null), repo("eng", { repo_id: "", namespace: "eng", count: 1 })] as CodeRepoSummary[],
        "eng",
      ),
    ).toEqual([]);
  });

  it("words the fleet refusal of the new targets without blocking the others", () => {
    const copy = placeErrorCopy(refusal(503, "OVERLOADED", { reason: "rollout_incomplete", retry_after_s: 30 }));
    expect(copy).toEqual({ text: TARGETS_NOT_READY, blocks: false });
    expect(
      coverageLine({
        ...DRAFT,
        coverage: [{ target: "repository:9dc8f06881", documents: 2 }],
        documents: 2,
      }),
    ).toBe("Covers 2 documents: repository 9dc8f06881 2");
  });
});
