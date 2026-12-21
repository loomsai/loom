import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type ReplacesOut, listKnowledge, updateKnowledgeMetadata } from "../api";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { ReplacesDialog } from "./ReplacesDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listKnowledge: vi.fn(),
  updateKnowledgeMetadata: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const PLACE = { org: "acme", namespace: "team" };
const URI = "adr/12.md";
const SAVED = { updated: true, title: "", description: "", tags: [], chunks_reindexed: 0, outcome: "updated" as const };

const target = (over: Partial<ReplacesOut> = {}): ReplacesOut => ({
  readable: true,
  declared_by: "field",
  namespace: "team",
  source_uri: "adr/7.md",
  title: "ADR 7",
  live: true,
  ...over,
});

function open(replaces: ReplacesOut[], props: { onSaved?: () => void; onReload?: () => void } = {}) {
  return render(
    <ReplacesDialog
      onOpenChange={() => {}}
      place={PLACE}
      sourceUri={URI}
      revision={4}
      replaces={replaces}
      onSaved={props.onSaved ?? (() => {})}
      onReload={props.onReload ?? (() => {})}
    />,
  );
}

const save = () => userEvent.click(screen.getByRole("button", { name: "Save" }));

describe("ReplacesDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists frontmatter targets read-only and saves the edited list over the revision read, with no axe violation", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({ rows: [], next_cursor: null });
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue(SAVED);
    const onSaved = vi.fn();
    const { baseElement } = open(
      [
        target(),
        target({ declared_by: "frontmatter", source_uri: "adr/3.md", title: "", live: false }),
        target({ declared_by: "frontmatter", namespace: "legal", source_uri: "old.md", title: "" }),
      ],
      { onSaved },
    );
    const dialog = screen.getByRole("dialog", { name: "Documents this one replaces" });
    expect(within(dialog).getByText("adr/3.md").parentElement).toHaveTextContent(
      "adr/3.md · set in this document's frontmatter · deleted",
    );
    expect(within(dialog).getByText("legal/old.md")).toBeInTheDocument();
    // Only the list set here has remove buttons.
    expect(within(dialog).getAllByRole("button", { name: /^Remove / })).toHaveLength(1);
    await userEvent.type(within(dialog).getByLabelText("Document address"), "knowledge:legal/terms.md{Enter}");
    await userEvent.click(within(dialog).getByRole("button", { name: "Remove adr/7.md" }));
    await save();
    expect(updateKnowledgeMetadata).toHaveBeenCalledWith(PLACE, URI, {
      replaces: ["knowledge:legal/terms.md"],
      expected_revision: 4,
    });
    expect(onSaved).toHaveBeenCalled();
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  it("says which document of the list a rename deleted, and describes the address field by its form", () => {
    open([target(), target({ source_uri: "adr/5.md", title: "", live: false })]);
    expect(screen.getByText("adr/5.md").parentElement).toHaveTextContent(/^adr\/5\.md · deleted$/);
    expect(screen.getByText("adr/7.md").parentElement).toHaveTextContent(/^adr\/7\.md$/);
    expect(screen.getByLabelText("Document address")).toHaveAccessibleDescription(
      "An address in this namespace, or knowledge:<namespace>/<address>.",
    );
  });

  it("offers the documents of the namespace whose address starts with what is typed", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [{ source_uri: "adr/9.md", title: "ADR 9" } as never, { source_uri: URI, title: "Itself" } as never],
      next_cursor: null,
    });
    open([]);
    await userEvent.type(screen.getByLabelText("Document address"), "adr/");
    await userEvent.click(await screen.findByRole("button", { name: "ADR 9 · adr/9.md" }));
    expect(listKnowledge).toHaveBeenCalledWith(PLACE, expect.objectContaining({ uriPrefix: ["adr/"] }));
    expect(screen.queryByRole("button", { name: /Itself/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Remove adr/9.md" })).toBeInTheDocument();
  });

  it("marks the entry the server names as no document the caller can write", async () => {
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "Not written: replaces[1] names no document you can write.",
        detail: { reason: "replaces_unknown", index: 1 },
      }),
    );
    open([target(), target({ source_uri: "adr/8.md", title: "ADR 8" })]);
    await save();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("No document you can write is at this address.");
    expect(alert.closest("li")).toHaveTextContent("adr/8.md");
  });

  it("adds past ten documents and shows the server's refusal of a list past its setting, with no axe violation", async () => {
    const message =
      "Not written: replaces names 11 documents; a write may replace at most 10 (setting knowledge_replaces_max).";
    vi.mocked(listKnowledge).mockResolvedValue({ rows: [], next_cursor: null });
    vi.mocked(updateKnowledgeMetadata).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message,
        detail: { reason: "replaces_limit", count: 11, limit: 10 },
      }),
    );
    const { baseElement } = open(Array.from({ length: 10 }, (_, i) => target({ source_uri: `adr/${i}.md` })));
    await userEvent.type(screen.getByLabelText("Document address"), "adr/10.md{Enter}");
    expect(screen.getAllByRole("button", { name: /^Remove / })).toHaveLength(11);
    await save();
    expect(updateKnowledgeMetadata).toHaveBeenCalledWith(PLACE, URI, {
      replaces: Array.from({ length: 11 }, (_, i) => `adr/${i}.md`),
      expected_revision: 4,
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  it("says when the server did not apply the list", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({ ...SAVED, ignored_args: ["replaces"] });
    const onSaved = vi.fn();
    open([target()], { onSaved });
    await save();
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Not applied by this server: Documents this one replaces. Try again after the upgrade.",
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("shows what is live when the document changed since it was read, and reloads", async () => {
    vi.mocked(updateKnowledgeMetadata).mockResolvedValue({
      ...SAVED,
      updated: false,
      outcome: "conflict",
      current: { revision: 5, content_sha256: "", actor: "human:dana", written_at: "2026-12-01T10:00:00Z" },
    });
    const onReload = vi.fn();
    open([target()], { onReload });
    await save();
    expect(await screen.findByText(/adr\/12\.md changed since you opened it/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(onReload).toHaveBeenCalled();
  });

  it("names no target the caller cannot read and keeps the list it holds", async () => {
    open([target(), target({ readable: false, namespace: "", source_uri: "", title: "" })]);
    expect(screen.getByText("A document you can't read")).toBeInTheDocument();
    expect(screen.getByText("adr/7.md")).toBeInTheDocument();
    // The list is not saved, so it offers no edit: no address field, no Remove.
    expect(screen.queryByLabelText("Document address")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Remove/ })).toBeNull();
    const button = screen.getByRole("button", { name: "Save" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await save();
    expect(updateKnowledgeMetadata).not.toHaveBeenCalled();
  });
});
