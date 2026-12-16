import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api";
import type { CollectionEntry } from "../api";
import * as sources from "../api/knowledgeSources";
import { onCollectionsChanged } from "../lib/collectionPlaces";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { invalidateShared } from "../lib/sharedReads";
import { MoveCollectionDialog } from "./MoveCollectionDialog";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../api/knowledgeSources", () => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    moveCollection: vi.fn(async () => ({ namespace: "q3", parent: "", moved: true })),
    listCollections: vi.fn(),
  };
});

const entry = (namespace: string, parent = ""): CollectionEntry => ({
  namespace,
  parent,
  personal: false,
  role: "admin",
});

/** The sources of the collection being moved, each read by every reader of it. */
const listed = (...names: string[]) =>
  vi.mocked(sources.listKnowledgeSources).mockResolvedValue({
    enabled: true,
    // The note reads a source's name, its rule and its credential mode.
    sources: names.map(
      (name) =>
        ({ name, credential_mode: "shared", access_rule: { reader_policy: "collection_wide" } }) as KnowledgeSource,
    ),
  });

/** The Inside select's item for `value`, once the list is open. */
async function option(value: string): Promise<HTMLElement> {
  await userEvent.click(screen.getByLabelText("Inside"));
  return waitFor(() => {
    const el = document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
    expect(el).not.toBeNull();
    return el as HTMLElement;
  });
}

let unsubscribe = () => {};

beforeEach(() => {
  invalidateShared();
  listed();
  vi.mocked(api.listCollections).mockResolvedValue({ collections: [], next_cursor: null });
});

afterEach(() => {
  unsubscribe();
  unsubscribe = () => {};
  cleanup();
  vi.clearAllMocks();
});

describe("MoveCollectionDialog", () => {
  it("moves a collection to the top level, and tells the Library's lists the collections changed", async () => {
    const onClose = vi.fn();
    const changed = vi.fn();
    unsubscribe = onCollectionsChanged(changed);
    render(
      <MoveCollectionDialog
        org="acme"
        collection={entry("q3", "finance")}
        parents={[entry("finance"), entry("q3", "finance")]}
        all={[entry("finance"), entry("q3", "finance")]}
        onClose={onClose}
      />,
    );
    await userEvent.click(screen.getByLabelText("Inside"));
    const top = await waitFor(() => {
      const el = document.querySelector<HTMLElement>('[cui-select-item][data-value="__top__"]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    expect(screen.getByText("Everyone who reaches finance reaches it too.")).toBeInTheDocument();
    // A collection is never offered as its own parent.
    expect(document.querySelector('[cui-select-item][data-value="q3"]')).toBeNull();
    await userEvent.click(top);
    expect(
      screen.getByText("At the top, only its own members reach it. Whoever reached it only through finance loses it."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(api.moveCollection).toHaveBeenCalledWith("acme", "q3", ""));
    expect(onClose).toHaveBeenCalled();
    expect(changed).toHaveBeenCalled();
  });

  it("offers no collection inside its own subtree, and says who loses access", async () => {
    render(
      <MoveCollectionDialog
        org="acme"
        collection={entry("finance", "corp")}
        parents={[entry("corp"), entry("finance", "corp"), entry("q3-eu", "q3"), entry("hr")]}
        all={[
          entry("corp"),
          entry("finance", "corp"),
          // q3 is one the person only reads: it is no target, but its child still sits under finance.
          { ...entry("q3", "finance"), role: "viewer" },
          entry("q3-eu", "q3"),
          entry("hr"),
        ]}
        onClose={() => {}}
      />,
    );
    expect(screen.getByText("Everyone who reaches corp reaches it too.")).toBeInTheDocument();
    await userEvent.click(screen.getByLabelText("Inside"));
    await waitFor(() => expect(document.querySelector('[cui-select-item][data-value="hr"]')).not.toBeNull());
    for (const below of ["finance", "q3", "q3-eu"])
      expect(document.querySelector(`[cui-select-item][data-value="${below}"]`)).toBeNull();
  });

  it("says nobody loses access when the new parent sits under the old one", async () => {
    render(
      <MoveCollectionDialog
        org="acme"
        collection={entry("q3", "corp")}
        parents={[entry("corp"), entry("finance", "corp"), entry("q3", "corp")]}
        all={[entry("corp"), entry("finance", "corp"), entry("q3", "corp")]}
        onClose={() => {}}
      />,
    );
    await userEvent.click(screen.getByLabelText("Inside"));
    const finance = await waitFor(() => {
      const el = document.querySelector<HTMLElement>('[cui-select-item][data-value="finance"]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    await userEvent.click(finance);
    expect(screen.getByText("Everyone who reaches finance reaches it too.")).toBeInTheDocument();
  });

  it("words the note for the readers of the parent picked", async () => {
    listed("handbook");
    const moved = entry("col-q3", "col-finance");
    const all = [
      { ...entry("col-finance"), title: "Finance" },
      { ...entry("col-hr"), title: "People" },
      moved,
      entry("col-q3-eu", "col-q3"),
    ];
    vi.mocked(api.listCollections).mockResolvedValue({ collections: all, next_cursor: null });
    render(<MoveCollectionDialog org="acme" collection={moved} parents={all} all={all} onClose={() => {}} />);
    const copies = (parent: string) =>
      `Everyone who reaches ${parent} can read every copy imported by handbook, whatever the provider permits.`;
    const inside = (parent: string) =>
      `Everyone who reaches ${parent} also reaches the collections inside this one, and what their sources imported.`;
    expect(await screen.findByText(copies("Finance"))).toBeInTheDocument();
    expect(screen.getByText(inside("Finance"))).toBeInTheDocument();
    expect(sources.listKnowledgeSources).toHaveBeenCalledWith({ org: "acme", namespace: "col-q3" }, expect.anything());
    await userEvent.click(await option("col-hr"));
    // The note follows the pick, from the one read made when the dialog opened.
    expect(screen.getByText(copies("People"))).toBeInTheDocument();
    expect(screen.getByText(inside("People"))).toBeInTheDocument();
    expect(screen.queryByText(copies("Finance"))).toBeNull();
    expect(sources.listKnowledgeSources).toHaveBeenCalledTimes(1);
  });

  it("says nothing at the top level", async () => {
    listed("handbook");
    const moved = entry("col-q3", "col-finance");
    const all = [entry("col-finance"), moved];
    render(<MoveCollectionDialog org="acme" collection={moved} parents={all} all={all} onClose={() => {}} />);
    // The sources are read, and worded for the parent it sits in.
    await screen.findByText(/imported by handbook/);
    await userEvent.click(await option("__top__"));
    // At the top nobody gains access: the move opens no imported copy.
    expect(screen.getByText(/^At the top, only its own members reach it\./)).toBeInTheDocument();
    expect(screen.queryByText(/imported by handbook/)).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
});
