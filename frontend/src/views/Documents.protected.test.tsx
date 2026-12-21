// The Library shows a lock on each protected document and lists only protected documents
// under the Protected filter; a server a release behind ignores the filter, which is then
// dropped and said.
import userEvent from "@testing-library/user-event";
import { act, cleanup, fireEvent, render, screen } from "../test/rtl";
import { filterChoice, inForce } from "../test/libraryFilters";
import { afterEach, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { toast } from "../components/Toast";
import { Documents } from "./Documents";

vi.mock("../components/Toast", async (original) => ({
  ...(await original<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const ROWS = [
  {
    namespace: "team",
    source_uri: "rfc/a.md",
    title: "RFC A",
    tags: [],
    protected: true,
    protected_by: "",
    protected_prefix: "rfc/",
  },
  { namespace: "team", source_uri: "notes/b.md", title: "Notes B", tags: [] },
];

// The bodies knowledge.list was sent, and the fields the server names as ignored.
let lists: Record<string, unknown>[] = [];
let ignored: string[] = [];
// Whether the filtered list has a second page, which a server a release behind answers.
let paged = false;

function stubNetwork() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
      let body: unknown = { rows: [], entries: [], sources: [], total: 0, next_cursor: null, status: "ok" };
      if (path === "/v1/knowledge.list") {
        const sent = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        lists.push(sent);
        if (sent.cursor) {
          const draft = { namespace: "team", source_uri: "drafts/c.md", title: "Draft C", tags: [] };
          body = { rows: [draft], next_cursor: null, ignored_args: ["protected"] };
        } else if (sent.protected && !ignored.length) {
          body = { rows: ROWS.filter((r) => r.protected), next_cursor: paged ? "p-2" : null };
        } else {
          body = { rows: ROWS, next_cursor: null, ignored_args: ignored };
        }
      }
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
}

async function settle() {
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 30));
    });
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  lists = [];
  ignored = [];
  paged = false;
  useStore.setState({ identity: null });
});

it("locks the protected row and lists only protected documents under the filter", async () => {
  stubNetwork();
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" }, view: "knowledge" });
  render(<Documents />);
  await settle();
  expect(screen.getByText("Under rfc/ (protected)")).toHaveClass("sr-only");
  expect(screen.getByText("Notes B")).toBeInTheDocument();
  const filter = await filterChoice("Protected only");
  expect(filter).toHaveAttribute("aria-checked", "false");
  await userEvent.click(filter);
  await settle();
  expect(lists.at(-1)).toMatchObject({ protected: true });
  expect(lists[0]).not.toHaveProperty("protected");
  expect(screen.queryByText("Notes B")).toBeNull();
  expect(await filterChoice("Protected only")).toHaveAttribute("aria-checked", "true");
});

it("drops the filter and says why when the server ignores it", async () => {
  stubNetwork();
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" }, view: "knowledge" });
  render(<Documents />);
  await settle();
  ignored = ["protected"];
  await userEvent.click(await filterChoice("Protected only"));
  await settle();
  expect(toast).toHaveBeenCalledWith("The Protected filter is not available on this deployment yet.", "info");
  expect(inForce()).toBe(false);
});

// During a rolling upgrade the filtered first page can come from a server that reads the
// filter and the next from one a release behind. Fails when that page's unprotected
// documents are appended under the filter.
it("drops the filter when a later page ignores it", async () => {
  stubNetwork();
  paged = true;
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" }, view: "knowledge" });
  render(<Documents />);
  await settle();
  await userEvent.click(await filterChoice("Protected only"));
  await settle();
  fireEvent.click(screen.getByRole("button", { name: "Load more" }));
  await settle();
  expect(toast).toHaveBeenCalledWith("The Protected filter is not available on this deployment yet.", "info");
  expect(screen.queryByText("Draft C")).toBeNull();
  // The list starts again without the filter.
  expect(inForce()).toBe(false);
  expect(lists.at(-1)).not.toHaveProperty("protected");
  expect(lists.at(-1)).not.toHaveProperty("cursor");
  expect(screen.getByText("Notes B")).toBeInTheDocument();
});
