import { afterEach, describe, expect, it, vi } from "vitest";
import { countSuggestions } from "./suggestionCount";
import { decideSuggestions, listSuggestions } from "./suggestions";

afterEach(() => vi.unstubAllGlobals());

function answer(body: object, status = 200) {
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(body), { status }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const sent = (fetchMock: ReturnType<typeof answer>) => {
  const [path, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
  return { path, body: JSON.parse(String(init.body)) };
};
const SCOPE = { org: "acme", namespace: "team" };

describe("listSuggestions", () => {
  // Fails if a page drops the filter or the page size, sends an empty cursor that a server
  // would read as a position, or a read after a decision is not fresh.
  it("sends the filter and the page size, and the cursor and fresh only when set", async () => {
    const fetchMock = answer({ suggestions: [], next_cursor: "" });
    await listSuggestions(SCOPE, { mine: true, limit: 50 });
    const first = sent(fetchMock);
    expect(first.path).toBe("/v1/memory.suggestions");
    expect(first.body).toMatchObject({ org: "acme", namespace: "team", mine: true, limit: 50 });
    expect(first.body).not.toHaveProperty("cursor");
    expect(first.body).not.toHaveProperty("fresh");
    fetchMock.mockClear();
    await listSuggestions(SCOPE, { mine: false, limit: 50, cursor: "c-2", fresh: true });
    expect(sent(fetchMock).body).toMatchObject({ mine: false, limit: 50, cursor: "c-2", fresh: true });
  });
});

describe("decideSuggestions", () => {
  // Fails if an accept is not bound to the hash each suggestion was read at, which the
  // server needs to accept it.
  it("sends each id with the hash it was read at", async () => {
    const fetchMock = answer({ results: [{ id: "a1", decided: true, code: "" }] });
    const results = await decideSuggestions(
      SCOPE,
      [
        { id: "a1", content_sha256: "h1" },
        { id: "b2", content_sha256: "h2" },
      ],
      "accept",
    );
    const { path, body } = sent(fetchMock);
    expect(path).toBe("/v1/memory.suggestion_decide");
    expect(body).toMatchObject({
      org: "acme",
      namespace: "team",
      ids: ["a1", "b2"],
      decision: "accept",
      approved_sha256: { a1: "h1", b2: "h2" },
    });
    expect(body).not.toHaveProperty("user_id");
    expect(results).toEqual([{ id: "a1", decided: true, code: "" }]);
  });
});

describe("countSuggestions", () => {
  // Fails if the count is not the worklist's count of the suggestions alone, reads a page,
  // or a count after a decision is not fresh.
  it("counts the suggestions alone through the worklist, fresh when asked", async () => {
    let fetchMock = answer({ kinds: [{ kind: "link_suggestion", total: 7, settle_role: "writer" }] });
    expect(await countSuggestions(SCOPE)).toBe(7);
    const first = sent(fetchMock);
    expect(first.path).toBe("/v1/namespace.worklist");
    expect(first.body).toMatchObject({
      org: "acme",
      namespace: "team",
      kinds: ["link_suggestion"],
      count_only: true,
    });
    expect(first.body).not.toHaveProperty("fresh");
    fetchMock = answer({ kinds: [{ kind: "link_suggestion", total: 6, settle_role: "writer" }] });
    expect(await countSuggestions(SCOPE, true)).toBe(6);
    expect(sent(fetchMock).body).toMatchObject({ kinds: ["link_suggestion"], count_only: true, fresh: true });
  });

  // Fails if a server a release behind, which makes no suggestions, reads as a failed
  // count, or a kind the worklist did not count reads as none waiting.
  it("reads 0 from a server that does not know the kind, and null when it was not counted", async () => {
    answer({ kinds: [], unknown_kinds: ["link_suggestion"] });
    expect(await countSuggestions(SCOPE)).toBe(0);
    answer({ kinds: [], not_listed: [{ kind: "link_suggestion", cause: "unavailable" }] });
    expect(await countSuggestions(SCOPE)).toBeNull();
    answer({ detail: { code: "INTERNAL", message: "boom" } }, 500);
    await expect(countSuggestions(SCOPE)).rejects.toThrow();
  });
});
