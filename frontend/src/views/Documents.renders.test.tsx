import { act, cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeEntry } from "../api";
import { useStore } from "../lib/state";
import { Documents } from "./Documents";

// The rows are memoised and filter by the text a render behind the box: a keystroke that
// leaves the rows as they were renders none of them again. Each row renders its upload
// time, so ListTime counts the rows rendered.

const renders = { count: 0 };
vi.mock("../components/ui/ListTime", () => ({
  ListTime: ({ iso }: { iso: string }) => {
    renders.count += 1;
    return <time>{iso}</time>;
  },
}));

const doc = (i: number): KnowledgeEntry => ({
  source_uri: `docs/handbook-${i}.md`,
  title: `Handbook ${i}`,
  original_filename: `handbook-${i}.md`,
  description: "",
  tags: ["ops", "runbook"],
  ingested_at: "2026-09-19T00:00:00Z",
  chunk_count: 3,
  superseded: false,
  has_blob: false,
});
// What the list answers; a test sets other rows before it renders.
const listed: { rows: KnowledgeEntry[] } = { rows: [] };
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listKnowledge: vi.fn(async () => ({ rows: listed.rows, next_cursor: null })),
  getKnowledge: vi.fn(async () => ({ found: true, source_uri: "", content: "text" })),
}));

describe("Library row renders", () => {
  beforeEach(() => {
    renders.count = 0;
    listed.rows = [doc(1), doc(2), doc(3)];
    useStore.setState({ authed: true, identity: { org: "dev", namespace: "ns", agent: "loom-ui" }, view: "knowledge" });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null });
  });

  it("a keystroke whose search every row still matches renders no row again", async () => {
    render(<Documents />);
    await screen.findByText("Handbook 3");
    renders.count = 0;
    await act(async () => {
      fireEvent.change(screen.getByLabelText("Search documents"), { target: { value: "handbook" } });
    });
    expect(screen.getByText("Handbook 3")).toBeInTheDocument();
    expect(renders.count).toBe(0);
  });

  it("a document with a source link shows it with rel noopener", async () => {
    listed.rows = [
      { ...doc(1), source_link: "https://wiki.example.com/handbook", source_modified_at: "2024-05-01T10:00:00+00:00" },
      // A link the check refuses is never an href, whatever answered it.
      { ...doc(2), source_link: "javascript:alert(1)", source_modified_at: null },
      doc(3),
    ];
    render(<Documents />);
    const first = await screen.findByRole("button", { name: "Preview Handbook 1" });
    // The row shows the source's date, and a row without one its upload time as before.
    expect(first).toHaveTextContent("Source date");
    expect(screen.getByRole("button", { name: "Preview Handbook 3" })).not.toHaveTextContent("Source date");

    fireEvent.click(first);
    const detail = await screen.findByRole("dialog");
    const link = within(detail).getByRole("link", { name: /^Source link/ });
    expect(link).toHaveAttribute("href", "https://wiki.example.com/handbook");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(within(detail).getByText(/Source date/)).toBeInTheDocument();
    fireEvent.keyDown(detail, { key: "Escape" });

    fireEvent.click(await screen.findByRole("button", { name: "Preview Handbook 2" }));
    const bare = await screen.findByRole("dialog");
    // No file and no owner named: the time it was added, with no claim it was uploaded.
    expect(within(bare).getByText(/Added/)).toBeInTheDocument();
    expect(within(bare).queryByRole("link", { name: /Source link/ })).toBeNull();
    expect(within(bare).queryByText(/Source date/)).toBeNull();
  });
});
