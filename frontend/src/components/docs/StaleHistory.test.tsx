import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DerivedFromOut } from "../../api/knowledge";
import { staleHistory } from "../../api/livingDocs";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { mark, part } from "./fixtures";
import { howLine, StaleHistory } from "./StaleHistory";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  staleHistory: vi.fn(),
}));

const PLACE = { org: "acme", namespace: "team" };

describe("StaleHistory", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("reads the history on first open and names how and by whom each episode closed, with no axe violation", async () => {
    vi.mocked(staleHistory).mockResolvedValue({
      marks: [
        mark({
          mark_id: "m-2",
          section: "Setup > Load",
          trust: "back",
          parts: [part({ declared: "load" })],
          closed: {
            at: "2026-12-03T10:00:00Z",
            how: "confirmed",
            by: "human:dana",
            by_kind: "person",
            by_channel: "cli",
            note: "Only the log line moved.",
          },
        }),
        mark(),
      ],
      more: true,
    });
    const { container } = render(<StaleHistory place={PLACE} sourceUri="loom://docs/setup.md" />);
    expect(staleHistory).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: /Stale history/ }));
    expect(await screen.findByText("Only the log line moved.")).toBeInTheDocument();
    expect(staleHistory).toHaveBeenCalledWith(PLACE, "loom://docs/setup.md");
    expect(screen.getByText("dana (person, via CLI)").parentElement).toHaveTextContent(
      /^Confirmed dana \(person, via CLI\)$/,
    );
    expect(screen.getByText(/Still open/)).toBeInTheDocument();
    // Only the open episode names a class; the closed one, served as `back`, names none.
    expect(screen.getAllByText("Possibly stale")).toHaveLength(1);
    expect(screen.queryByText("Code back to anchored text")).toBeNull();
    expect(screen.getByText("Setup > Load").parentElement).toHaveTextContent(/^Setup > Load$/);
    expect(screen.getByText("Older episodes are not shown.")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names a built-from episode's sources the caller reads, never an edge id", async () => {
    const source = (key: string, over: Partial<DerivedFromOut>) =>
      part({ key, kind: "derived_from", declared: "", source: { readable: true, state: "revised", ...over } });
    vi.mocked(staleHistory).mockResolvedValue({
      marks: [
        mark({
          cause: "source",
          section: "",
          parts: [
            source("edge-1", { namespace: "team", source_uri: "specs/billing.md", title: "Billing spec" }),
            source("edge-2", { namespace: "legal", source_uri: "terms.md" }),
            source("edge-3", { readable: false }),
            source("edge-4", { readable: false, state: "gone" }),
          ],
        }),
      ],
      more: false,
    });
    render(<StaleHistory place={PLACE} sourceUri="summaries/billing.md" />);
    await userEvent.click(screen.getByRole("button", { name: /Stale history/ }));
    const names = (await screen.findByText("Billing spec")).parentElement;
    expect(names?.children).toHaveLength(2);
    expect(names).toHaveTextContent(/^Billing speclegal\/terms\.md$/);
    expect(screen.queryByText(/edge-/)).toBeNull();
  });

  it("says no section was marked when the served history is empty", async () => {
    vi.mocked(staleHistory).mockResolvedValue({ marks: [], more: false });
    render(<StaleHistory place={PLACE} sourceUri="loom://docs/setup.md" />);
    await userEvent.click(screen.getByRole("button", { name: /Stale history/ }));
    expect(await screen.findByText("No section of this document was marked.")).toBeInTheDocument();
  });

  it("says the history could not be read when the server served none, never that it is empty", async () => {
    vi.mocked(staleHistory).mockResolvedValue(null);
    render(<StaleHistory place={PLACE} sourceUri="loom://docs/setup.md" />);
    await userEvent.click(screen.getByRole("button", { name: /Stale history/ }));
    expect(await screen.findByText("The stale history could not be read.")).toBeInTheDocument();
    expect(screen.queryByText("No section of this document was marked.")).toBeNull();
  });
});

describe("howLine", () => {
  it("names a text change's revision and the commit that closed an episode", () => {
    expect(howLine({ at: "", how: "text_changed", by: "", by_kind: "", revision: 4 })).toBe(
      "Text changed in revision 4",
    );
    expect(
      howLine({ at: "", how: "anchor_changed", by: "", by_kind: "", commit: "0123456789abcdef", commit_author: "li" }),
    ).toBe("Anchor changed · Commit 0123456789ab by li");
    expect(howLine({ at: "", how: "a_later_way", by: "", by_kind: "" })).toBe("a_later_way");
  });
});
