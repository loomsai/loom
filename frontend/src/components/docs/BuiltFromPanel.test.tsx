import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DerivedFromOut } from "../../api/knowledge";
import { documentDerivedInto } from "../../api/livingDocs";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { BuiltFromPanel } from "./BuiltFromPanel";

vi.mock("../../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/livingDocs")>()),
  documentDerivedInto: vi.fn(),
}));

const PLACE = { org: "acme", namespace: "team" };
const URI = "summaries/billing.md";

const source = (over: Partial<DerivedFromOut> = {}): DerivedFromOut => ({
  readable: true,
  state: "live",
  namespace: "team",
  source_uri: "specs/billing.md",
  title: "Billing spec",
  revision: 3,
  revision_now: 0,
  ...over,
});

const open = (name: string) => userEvent.click(screen.getByRole("button", { name: new RegExp(`^${name}`) }));

describe("BuiltFromPanel", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("names each source the caller reads with its revision and state, and opens a live one, with no axe violation", async () => {
    const onOpen = vi.fn();
    const { container } = render(
      <BuiltFromPanel
        place={PLACE}
        sourceUri={URI}
        derivedFrom={[
          source(),
          source({ state: "revised", source_uri: "specs/tax.md", title: "", revision: 2, revision_now: 4 }),
          source({ state: "deleted", namespace: "legal", source_uri: "terms.md", title: "", revision_now: 7 }),
          source({ state: "returned", source_uri: "specs/refunds.md", title: "Refunds", revision_now: 5 }),
        ]}
        onOpen={onOpen}
      />,
    );
    await open("Built from");
    const rows = screen.getAllByRole("listitem").map((li) => li.textContent);
    expect(rows).toEqual([
      "Billing spec · revision 3Current",
      "specs/tax.md · revision 2Revised to 4",
      // Another namespace's source is named with its namespace.
      "legal/terms.md · revision 3Deleted",
      "Refunds · revision 3Back to the text used",
    ]);
    await userEvent.click(screen.getByRole("button", { name: "specs/tax.md · revision 2" }));
    expect(onOpen).toHaveBeenCalledWith("specs/tax.md", "team");
    // A deleted source is not in the Library to open.
    expect(screen.queryByRole("button", { name: /legal\/terms\.md/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names no source the caller cannot read, nor one no longer available", async () => {
    render(
      <BuiltFromPanel
        place={PLACE}
        sourceUri={URI}
        derivedFrom={[
          { readable: false, state: "revised" },
          { readable: false, state: "gone" },
        ]}
        onOpen={vi.fn()}
      />,
    );
    await open("Built from");
    const rows = screen.getAllByRole("listitem");
    expect(rows.map((li) => li.textContent)).toEqual(["A source you can't read", "No longer available"]);
    for (const row of rows) expect(within(row).queryByRole("button")).toBeNull();
  });

  it("draws no Built from for a page built from nothing, keeping Built into, and nothing for a server that serves no sources", () => {
    const { unmount } = render(<BuiltFromPanel place={PLACE} sourceUri={URI} derivedFrom={[]} onOpen={vi.fn()} />);
    expect(screen.queryByRole("button", { name: /^Built from/ })).toBeNull();
    expect(screen.getByRole("button", { name: /^Built into/ })).toBeInTheDocument();
    unmount();
    const { container } = render(<BuiltFromPanel place={PLACE} sourceUri={URI} derivedFrom={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("reads Built into once, when it first opens, and says when it lists only some", async () => {
    vi.mocked(documentDerivedInto).mockResolvedValue({
      pages: [
        { namespace: "team", source_uri: "faq.md", title: "FAQ", revision: 3, state: "live" },
        { namespace: "team", source_uri: "old.md", title: "", revision: 2, state: "revised" },
      ],
      more: true,
    });
    const onOpen = vi.fn();
    const { container } = render(<BuiltFromPanel place={PLACE} sourceUri={URI} derivedFrom={[]} onOpen={onOpen} />);
    expect(documentDerivedInto).not.toHaveBeenCalled();
    await open("Built into");
    expect(await screen.findByText("and more")).toBeInTheDocument();
    // A dependant's `revision` is this document's it was built from: its row names none.
    expect(screen.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "FAQCurrent",
      "old.mdBuilt from an older revision",
      "and more",
    ]);
    await userEvent.click(screen.getByRole("button", { name: "FAQ" }));
    expect(onOpen).toHaveBeenCalledWith("faq.md", "team");
    await open("Built into");
    await open("Built into");
    expect(documentDerivedInto).toHaveBeenCalledTimes(1);
    expect(documentDerivedInto).toHaveBeenCalledWith(PLACE, URI);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says nothing was built from a document none was built from", async () => {
    vi.mocked(documentDerivedInto).mockResolvedValue({ pages: [], more: false });
    render(<BuiltFromPanel place={PLACE} sourceUri={URI} derivedFrom={[]} />);
    await open("Built into");
    expect(await screen.findByText("Nothing here was built from this document.")).toBeInTheDocument();
  });

  it("says Built into could not be read when the inspect serves none", async () => {
    vi.mocked(documentDerivedInto).mockResolvedValue(null);
    render(<BuiltFromPanel place={PLACE} sourceUri={URI} derivedFrom={[]} />);
    await open("Built into");
    expect(await screen.findByText("What was built from this document could not be read.")).toBeInTheDocument();
  });
});
