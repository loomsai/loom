// A document's row menu in the Library opens the stewardship dialog on that document, in
// the place the row lives in.
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { Documents } from "./Documents";

const ORG = "acme";
const NS = "team";
const URI = "handbook/refunds.md";
const COLLECTION = "col-handbook";

/** Every call the page and the dialog make, by op, with its body. `served` names the
 *  collections the person reads and the document's item under stewardship; none unless given. */
function stubNetwork(served: { collections?: string[]; item?: Record<string, unknown> } = {}) {
  const calls: Array<[string, Record<string, unknown>]> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
      if (init?.body) calls.push([path.replace("/v1/", ""), JSON.parse(String(init.body))]);
      const row = {
        source_uri: URI,
        title: "Refunds",
        original_filename: "refunds.md",
        description: "",
        tags: [],
        chunks: 3,
        bytes: 4096,
        has_blob: true,
        created_at: "2026-09-19T00:00:00Z",
        updated_at: "2026-09-19T00:00:00Z",
        content_type: "text/markdown",
      };
      const collections = (served.collections ?? []).map((namespace) => ({
        namespace,
        parent: "",
        personal: false,
        role: "viewer",
        description: "",
        title: "Handbook",
      }));
      const body =
        path === "/v1/knowledge.list"
          ? { rows: [row], total: 1, next_cursor: null }
          : path === "/v1/stewardship.get"
            ? { found: !!served.item, item: served.item ?? null, reviews: [] }
            : path === "/v1/collection.list"
              ? { collections, next_cursor: null }
              : path === "/v1/knowledge.get"
                ? { found: true, source_uri: URI, title: "Refunds", content: "A refund is paid within 30 days." }
                : { rows: [], entries: [], sources: [], total: 0, next_cursor: null, status: "ok" };
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

describe("a document's row menu", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    window.history.replaceState(null, "", "/");
    useStore.setState({ identity: null, pendingDocSourceUri: null });
  });

  /** The stewardship dialog of the listed document, opened from its row's menu. */
  const dialog = async () => {
    act(() => {
      useStore.setState({ identity: { org: ORG, namespace: NS, agent: "loom-ui" }, view: "knowledge" });
    });
    render(<Documents />);
    await userEvent.click(await screen.findByRole("button", { name: "Actions for Refunds" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Stewardship…" }));
    return screen.findByRole("dialog", { name: `Stewardship · ${URI}` });
  };

  // Fails when the menu has no entry, when the dialog reads a memory under the document's
  // name, or when it reads another namespace than the row's.
  it("opens the stewardship of that document", async () => {
    const calls = stubNetwork();
    const box = await dialog();
    expect(box).toHaveTextContent("Who answers for this document, and how often it is reviewed.");
    await waitFor(() => expect(box).toHaveTextContent("No steward is assigned."));
    const read = calls.filter(([op]) => op === "stewardship.get").map(([, body]) => body);
    expect(read).toHaveLength(1);
    expect(read[0]).toMatchObject({ org: ORG, namespace: NS, target_kind: "document", target_key: URI });
    expect(read[0]).not.toHaveProperty("agent");
  });

  // Fails when the link of a rewritten document leaves the collection its row is in (the
  // header's namespace does not hold the document, so nothing would open), reads the
  // document in another place than the row's, or keeps the dialog over it.
  it("the rewritten mark's link opens the row's document in the collection shown", async () => {
    const calls = stubNetwork({
      collections: [COLLECTION],
      item: {
        target_kind: "document",
        target_key: URI,
        agent: "-",
        steward: "ana@example.com",
        responsible: "ana@example.com",
        review_every_days: 90,
        state: "current",
        problem: null,
        rewritten_since_review: true,
      },
    });
    window.history.replaceState(null, "", `/documents?collection=${COLLECTION}`);
    const box = await dialog();
    await userEvent.click(await within(box).findByRole("button", { name: "Open the document" }));
    expect(await screen.findByRole("dialog", { name: "Refunds" })).toBeVisible();
    expect(screen.queryByRole("dialog", { name: `Stewardship · ${URI}` })).toBeNull();
    const address = new URLSearchParams(window.location.search);
    expect(address.get("collection")).toBe(COLLECTION);
    expect(address.get("doc")).toBe(URI);
    const read = calls.filter(([op]) => op === "knowledge.get").map(([, body]) => body);
    expect(read).toHaveLength(1);
    expect(read[0]).toMatchObject({ org: ORG, namespace: COLLECTION, source_uri: URI });
  });
});
