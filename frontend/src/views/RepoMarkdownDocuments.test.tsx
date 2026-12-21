// The placement fields of a repository's Markdown documents: only the collections the
// person administers are offered, the link rules and path facets are sent as typed, a
// collection the person did not change is never sent, and the card says while documents
// still leave a collection or the collection takes none.
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import type { CodeRepoDocuments, CollectionEntry } from "../api";
import { RepoMarkdownDocuments } from "./RepoMarkdownDocuments";

const api = vi.hoisted(() => ({
  listCollections: vi.fn(),
  setCodeRepoDocuments: vi.fn(),
}));
vi.mock("../api", async (load) => ({ ...(await load<typeof import("../api")>()), ...api }));
vi.mock("../components/Toast", async (load) => ({
  ...(await load<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const TRUNK = "code-handbook";
const ON: CodeRepoDocuments = {
  enabled: true,
  paths: ["docs/**/*.md"],
  link_template: "https://docs.example.com/{doc_path}",
  namespace: TRUNK,
  count: 12,
  head: "0123456789abcdef0123456789abcdef01234567",
  left_out: 0,
  repo_id: "r-1",
  can_enable: true,
  collection: "",
  link_strip_prefix: "",
  link_extension: "keep",
  link_index_names: [],
  path_tag_segments: 0,
  unavailable: "",
  leaving: false,
};

function collection(namespace: string, role: CollectionEntry["role"], personal = false): CollectionEntry {
  return { namespace, parent: "", personal, role, title: "" };
}

function mount(entry: CodeRepoDocuments, editable = true) {
  const onSaved = vi.fn();
  render(
    <RepoMarkdownDocuments
      org="acme"
      namespace={TRUNK}
      repo="acme/handbook"
      entry={entry}
      editable={editable}
      busy={false}
      onSaved={onSaved}
    />,
  );
  return { onSaved, section: () => screen.getByRole("region", { name: "Markdown files as documents" }) };
}

const select = () => screen.getByRole("button", { name: /Collection/ });
const items = () => [...document.querySelectorAll<HTMLElement>("[cui-select-item]")];

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("RepoMarkdownDocuments — where the documents go", () => {
  it("offers the code namespace and only the collections the person administers", async () => {
    api.listCollections.mockResolvedValue({
      collections: [
        collection("col-team", "admin"),
        collection("col-read", "viewer"),
        collection("col-write", "writer"),
        collection("col-mine", "admin", true),
      ],
      next_cursor: null,
    });
    mount(ON);
    await waitFor(() => expect(api.listCollections).toHaveBeenCalledOnce());
    await userEvent.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toEqual(["Code namespace", "col-team"]));
  });

  it("reads every page of the collections, and describes the collection and the link rules", async () => {
    api.listCollections
      .mockResolvedValueOnce({ collections: [collection("col-read", "viewer")], next_cursor: "c-1" })
      .mockResolvedValueOnce({ collections: [collection("col-late", "admin")], next_cursor: null });
    const { section } = mount(ON);
    await waitFor(() => expect(api.listCollections).toHaveBeenCalledTimes(2));
    expect(api.listCollections.mock.calls[1]?.[1]).toMatchObject({ cursor: "c-1" });
    expect(select()).toHaveAccessibleDescription(/^Where the documents go/);
    for (const name of ["Strip prefix", "Link extension", "Index names", "Path facets"])
      expect(within(section()).getByLabelText(name)).toHaveAccessibleDescription(/is the file's path/);
    await userEvent.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toEqual(["Code namespace", "col-late"]));
  });

  it("sends the collection picked, the link rules and the path facets as typed", async () => {
    const user = userEvent.setup();
    api.listCollections.mockResolvedValue({ collections: [collection("col-team", "admin")], next_cursor: null });
    api.setCodeRepoDocuments.mockImplementation(async (_org: string, _ns: string, body: object) => ({
      org: "acme",
      ...ON,
      ...body,
    }));
    const { section, onSaved } = mount(ON);
    await waitFor(() => expect(api.listCollections).toHaveBeenCalledOnce());
    await user.click(select());
    await waitFor(() => expect(items().map((i) => i.textContent)).toContain("col-team"));
    await user.click(items().find((i) => i.textContent === "col-team") as HTMLElement);
    const field = (name: string) => within(section()).getByLabelText(name);
    await user.type(field("Strip prefix"), "docs/src/");
    await user.clear(field("Link extension"));
    await user.type(field("Link extension"), ".html");
    await user.type(field("Index names"), "README, index");
    await user.clear(field("Path facets"));
    await user.type(field("Path facets"), "2");
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(api.setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("acme", TRUNK, {
      enabled: true,
      paths: ["docs/**/*.md"],
      link_template: "https://docs.example.com/{doc_path}",
      collection: "col-team",
      link_strip_prefix: "docs/src/",
      link_extension: ".html",
      link_index_names: ["README", "index"],
      path_tag_segments: 2,
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
  });

  it("never sends a collection the person did not change, and refuses rules out of bounds", async () => {
    const user = userEvent.setup();
    api.listCollections.mockResolvedValue({ collections: [], next_cursor: null });
    api.setCodeRepoDocuments.mockResolvedValue({ org: "acme", ...ON, paths: ["**/*.md"] });
    const { section } = mount(ON);
    const save = within(section()).getByRole("button", { name: "Save" });
    await user.clear(within(section()).getByLabelText("Path facets"));
    await user.type(within(section()).getByLabelText("Path facets"), "9");
    expect(save).toBeDisabled();
    await user.clear(within(section()).getByLabelText("Path facets"));
    await user.type(within(section()).getByLabelText("Path facets"), "0");
    await user.clear(within(section()).getByLabelText("Paths"));
    await user.type(within(section()).getByLabelText("Paths"), "**/*.md");
    await user.click(save);
    const [, , body] = api.setCodeRepoDocuments.mock.calls[0] as [string, string, Record<string, unknown>];
    expect(body).not.toHaveProperty("collection");
    expect(body.path_tag_segments).toBe(0);
  });

  it("says while the documents leave a collection, and while the collection takes none", () => {
    mount({ ...ON, enabled: false, namespace: "col-team", leaving: true }, false);
    expect(
      screen.getByText(
        "Leaving a collection: the next ingest pass removes the documents from the collection they left. Then the repository can be removed.",
      ),
    ).toBeInTheDocument();
    cleanup();
    // moved to another collection, still on: removal stays refused, so none is promised
    mount({ ...ON, collection: "col-next", namespace: "col-next", leaving: true }, false);
    expect(
      screen.getByText(
        "Leaving a collection: the next ingest pass removes the documents from the collection they left.",
      ),
    ).toBeInTheDocument();
    cleanup();
    mount({ ...ON, collection: "col-gone", unavailable: "collection_unavailable" }, false);
    expect(screen.getByRole("status")).toHaveTextContent(/takes no documents now/);
  });

  it("names the collection that holds the documents, and none the person cannot read", () => {
    mount({ ...ON, collection: "col-team", namespace: "col-team" }, false);
    expect(screen.getByText(/12 files are documents in col-team, at commit 0123456789ab/)).toBeInTheDocument();
    cleanup();
    mount({ ...ON, collection: "", namespace: "", count: 0 }, false);
    expect(screen.getByText("The documents are in a collection you cannot read.")).toBeInTheDocument();
  });

  it("shows no placement fields to a server that serves none", () => {
    const old: CodeRepoDocuments = { ...ON };
    for (const key of ["collection", "link_strip_prefix", "link_extension", "link_index_names", "path_tag_segments"])
      delete (old as unknown as Record<string, unknown>)[key];
    const { section } = mount(old);
    expect(within(section()).queryByLabelText("Strip prefix")).toBeNull();
    expect(api.listCollections).not.toHaveBeenCalled();
  });
});
