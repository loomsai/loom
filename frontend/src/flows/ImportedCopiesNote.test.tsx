/** What a change of who reaches a place does to the documents its sources imported there:
 *  one sentence per rule the sources state, and never nothing when a rule is not known. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor } from "../test/rtl";
import { axeViolations } from "../test/axe";
import * as api from "../api";
import * as sources from "../api/knowledgeSources";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { invalidateShared } from "../lib/sharedReads";
import { ImportedCopiesNote, useImportedCopies } from "./ImportedCopiesNote";

vi.mock("../api/knowledgeSources", () => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, listCollections: vi.fn() };
});

const PLACE = "col-plans";
const WHO = "Anyone you add";

const source = (name: string, policy?: string, credential_mode = "shared"): KnowledgeSource => ({
  name,
  kind: "gdrive",
  credential_mode,
  access: "namespace",
  access_rule: policy === undefined ? undefined : { reader_policy: policy },
  config: {},
  created_by: "",
  created_at: "2026-01-01T00:00:00Z",
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
});

const listed = (...rows: KnowledgeSource[]) =>
  vi.mocked(sources.listKnowledgeSources).mockResolvedValue({ enabled: true, sources: rows });

/** `collection.list`: the place itself, and `inside` collections that sit in it. */
const collections = (inside: string[] = [], next_cursor: string | null = null) =>
  vi.mocked(api.listCollections).mockResolvedValue({
    collections: [PLACE, ...inside].map((namespace) => ({
      namespace,
      parent: namespace === PLACE ? "" : PLACE,
      personal: false,
      role: "admin",
    })),
    next_cursor,
  });

/** The note as a dialog mounts it; `data-read` once the read has answered. */
function Note({ who = WHO, removal = false }: { who?: string; removal?: boolean }) {
  const copies = useImportedCopies("acme", PLACE, true);
  return (
    <div data-testid="note" data-read={copies.read !== null || undefined}>
      <ImportedCopiesNote copies={copies} who={who} noun="collection" removal={removal} />
    </div>
  );
}

const sentences = () => [...screen.getByRole("status").querySelectorAll("p")].map((p) => p.textContent);

beforeEach(() => {
  vi.clearAllMocks();
  invalidateShared();
  collections();
});

describe("ImportedCopiesNote", () => {
  it("names the collection-wide sources and counts the rest by rule", async () => {
    listed(
      source("handbook", "collection_wide"),
      source("drive", "source_permission_checked"),
      source("wiki", "collection_wide"),
      source("notes", "owner_only"),
      source("archive", "unavailable"),
    );
    render(<Note />);
    await screen.findByText(/handbook/);
    // Only the collection-wide sources are named as opened; the others are counted under
    // their own rule, in the order the rules open the most.
    expect(sentences()).toEqual([
      "Anyone you add can read every copy imported by handbook and wiki, whatever the provider permits.",
      "1 source checks the provider's permissions: Anyone you add reads a copy only where the provider also admits them.",
      "1 source shows its copies to its owner alone: nothing changes there.",
      "1 source shows its copies to nobody on this deployment for now.",
    ]);
  });

  it("names three sources and counts the others", async () => {
    listed(...["alpha", "beta", "gamma", "delta", "epsilon"].map((name) => source(name, "collection_wide")));
    render(<Note />);
    await screen.findByText(/alpha/);
    expect(sentences()).toEqual([
      "Anyone you add can read every copy imported by alpha, beta, gamma and 2 more, whatever the provider permits.",
    ]);
  });

  it("a permission-checked source may still admit someone added", async () => {
    listed(source("drive", "source_permission_checked"), source("tracker", "source_permission_checked"));
    render(<Note />);
    await screen.findByText(/provider's permissions/);
    expect(sentences()).toEqual([
      "2 sources check the provider's permissions: Anyone you add reads a copy only where the provider also admits them.",
    ]);
  });

  it("a source that states no rule is worded as may open", async () => {
    // No rule (a server a release behind), the code that says so, and codes this dashboard
    // does not know, one of them an object member's name.
    listed(source("older"), source("silent", "not_stated"), source("later", "team_wide"), source("odd", "toString"));
    render(<Note />);
    await screen.findByText(/may open/);
    expect(sentences()).toEqual(["4 sources do not say who can read their copies: this change may open them."]);
    listed(source("older"));
    render(<Note />);
    expect(await screen.findByText(/^1 source does not say/)).toHaveTextContent(
      "1 source does not say who can read its copies: this change may open them.",
    );
  });

  it("a source read through each member's own account says so", async () => {
    listed(source("wiki", "current_team_access"));
    const { unmount } = render(<Note />);
    await screen.findByText(/links their own account/);
    // The source states its rule, so it is not counted as one that states none.
    expect(sentences()).toEqual([
      "1 source is read by its owner and by each member who links their own account: Anyone you add can link theirs.",
    ]);
    unmount();
    // Counted under its own rule, before a source only its owner reads.
    listed(
      source("wiki", "current_team_access"),
      source("notes", "owner_only"),
      source("pages", "current_team_access"),
      source("older"),
    );
    render(<Note />);
    await screen.findByText(/^2 sources are read/);
    expect(sentences()).toEqual([
      "2 sources are read by their owner and by each member who links their own account: Anyone you add can link theirs.",
      "1 source shows its copies to its owner alone: nothing changes there.",
      "1 source does not say who can read its copies: this change may open them.",
    ]);
  });

  it("says the collections inside are reached too", async () => {
    listed();
    collections(["col-plans-q3"]);
    render(<Note />);
    await screen.findByText(/collections inside/);
    expect(sentences()).toEqual([
      "Anyone you add also reaches the collections inside this one, and what their sources imported.",
    ]);
  });

  it("says the collections inside are reached when the list read stops early", async () => {
    // More collections follow the page read: one inside this one may be among them.
    listed();
    collections([], "next");
    render(<Note />);
    expect(await screen.findByText(/collections inside/)).toBeInTheDocument();
  });

  it("words the note for whoever the change lets in, and a removal only where a connected source is listed", async () => {
    listed(source("handbook", "collection_wide"), source("mine", "owner_only", "connected"));
    const { rerender } = render(<Note who="Everyone who reaches Finance" />);
    await screen.findByText(/handbook/);
    expect(sentences()).toEqual([
      "Everyone who reaches Finance can read every copy imported by handbook, whatever the provider permits.",
      "1 source shows its copies to its owner alone: nothing changes there.",
    ]);
    rerender(<Note removal />);
    expect(sentences().at(-1)).toBe(
      "Removing a person, or lowering them below writer, stops a connected source they own here and deletes its copies.",
    );
  });

  it("a failed read says the change may open imported documents", async () => {
    vi.mocked(sources.listKnowledgeSources).mockRejectedValueOnce(new Error("refused"));
    render(<Note removal />);
    expect(
      await screen.findByText("The sources here could not be read: this change may open imported documents."),
    ).toBeInTheDocument();
    // Retry reads again, and the answer takes the failure's place.
    listed(source("handbook", "collection_wide"));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText(/handbook/);
    expect(screen.queryByText(/could not be read/)).toBeNull();
    expect(sources.listKnowledgeSources).toHaveBeenCalledTimes(2);
  });

  it("a failed read of the collections says the same", async () => {
    listed();
    vi.mocked(api.listCollections).mockRejectedValue(new Error("down"));
    render(<Note />);
    expect(await screen.findByText(/could not be read: this change may open imported documents/)).toBeInTheDocument();
  });

  it("renders nothing with no source and no collection inside", async () => {
    listed();
    render(<Note removal />);
    // The read has answered: the place holds nothing a change would open.
    await waitFor(() => expect(screen.getByTestId("note")).toHaveAttribute("data-read"));
    expect(screen.getByTestId("note")).toBeEmptyDOMElement();
  });

  it("passes the accessibility check while it reads and after", async () => {
    let answer: (list: { enabled: boolean; sources: KnowledgeSource[] }) => void = () => {};
    vi.mocked(sources.listKnowledgeSources).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    render(<Note />);
    // The loading line is a status region with its label, and the region the sentences
    // arrive in is there from the start, so they are announced.
    const label = await screen.findByText("Loading the collection's document sources");
    const [loader, region, ...rest] = screen.getAllByRole("status");
    expect(rest).toEqual([]);
    expect(loader).toContainElement(label);
    expect(region).toBeEmptyDOMElement();
    // Displayed while empty: a hidden region is left out of the accessibility tree, and
    // one that appears together with its text is not announced.
    expect(region.className).not.toContain("hidden");
    expect(await axeViolations(document.body)).toEqual([]);
    answer({ enabled: true, sources: [source("handbook", "collection_wide")] });
    await screen.findByText(/handbook/);
    expect(screen.getByRole("status")).toBe(region);
    expect(region).toHaveTextContent("Anyone you add can read every copy imported by handbook");
    expect(await axeViolations(document.body)).toEqual([]);
  });
});
