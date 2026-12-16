import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry } from "../api";
import { type TagAgentFilter, useMemorySearch } from "./memoryListReads";

// The Memories list's search with the server mocked at fetch: what memory.search is sent,
// and what the list holds when it answers or is refused.

const identity = { org: "dev", namespace: "alice", agent: "loom-ui" };
const REFUSAL = "The namespace holds more than 1,000,000 vector rows, too many to search whole.";

const entry = (memory_key: string): MemoryListEntry => ({
  memory_key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  version_text: "1",
  created_at: "2026-09-18T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "bot",
  user_id: "u",
  session_id: "s",
  value: `value of ${memory_key}`,
});
const hit = (memory_key: string) => ({
  memory_key,
  memory_type: "semantic",
  agent: "bot",
  user_id: "u",
  session_id: "s",
  version: 1,
  version_text: "1",
  content_excerpt: memory_key,
  explanation: "fact hit",
});

const server = {
  // memory.list rows holding the typed words, and the rows a preview read finds
  keyword: [] as MemoryListEntry[],
  previews: [] as MemoryListEntry[],
  // memory.search's answer: a body, or a refusal
  search: null as null | Record<string, unknown> | "refused",
  searchBodies: [] as Array<Record<string, unknown>>,
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

beforeEach(() => {
  server.keyword = [];
  server.previews = [];
  server.search = { results: [], embedding_model: "m" };
  server.searchBodies = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? "{}"));
      if (url.endsWith("/v1/memory.search")) {
        server.searchBodies.push(body);
        if (server.search === "refused")
          return json({ detail: { code: "SCOPE_TOO_LARGE", message: REFUSAL, field: "read_scope" } }, 422);
        return json(server.search);
      }
      const rows = body.prefix ? server.previews.filter((e) => e.memory_key === body.prefix) : server.keyword;
      return json({ entries: rows, total: rows.length, truncated: false, namespace_version: "1" });
    }),
  );
});
afterEach(() => vi.unstubAllGlobals());

const NO_FILTER: TagAgentFilter = { tags: [], agent: "" };

function search(query: string, filter: TagAgentFilter = NO_FILTER, entries: MemoryListEntry[] = []) {
  return renderHook(
    (props: { identity: typeof identity; query: string; filter: TagAgentFilter }) =>
      useMemorySearch(props.identity, props.query, props.filter, entries, 0),
    { initialProps: { identity, query, filter } },
  );
}

const settled = (result: { current: ReturnType<typeof useMemorySearch> }) =>
  waitFor(() => expect(result.current.searching || result.current.ranking).toBe(false), { timeout: 5000 });

describe("useMemorySearch when the ranked search fails", () => {
  it("empties the list of the earlier query's hits and says why when no keyword row is kept", async () => {
    // The earlier query ranked a held row and an unseen one, with a low-confidence note.
    server.search = { results: [hit("held"), hit("unseen")], abstain: true, embedding_model: "m" };
    server.previews = [entry("unseen")];
    const { result, rerender } = search("coffee", NO_FILTER, [entry("held")]);
    await waitFor(() => expect(result.current.searchExtra.size).toBe(1), { timeout: 5000 });
    expect(result.current.searchHits?.length).toBe(2);
    expect(result.current.searchWhy.size).toBe(2);
    expect(result.current.searchAbstain).not.toBeNull();

    server.search = "refused";
    rerender({ identity, query: "tea", filter: NO_FILTER });
    await waitFor(() => expect(result.current.rankedError).toBe(REFUSAL), { timeout: 5000 });
    expect(result.current.searchHits).toEqual([]);
    expect(result.current.searchWhy.size).toBe(0);
    expect(result.current.searchExtra.size).toBe(0);
    expect(result.current.searchAbstain).toBeNull();
  });

  it("keeps the keyword rows and says why", async () => {
    server.keyword = [entry("coffee_pref")];
    server.search = "refused";
    const { result } = search("coffee");
    await waitFor(() => expect(result.current.rankedError).toBe(REFUSAL), { timeout: 5000 });
    expect(result.current.searchHits).toHaveLength(1);
    expect(result.current.keywordKeys.size).toBe(1);
  });

  it("clears the failure when a later ranking starts and when the query is cleared", async () => {
    server.search = "refused";
    const { result, rerender } = search("coffee");
    await waitFor(() => expect(result.current.rankedError).toBe(REFUSAL), { timeout: 5000 });
    server.search = { results: [], embedding_model: "m" };
    rerender({ identity, query: "coffees", filter: NO_FILTER });
    await waitFor(() => expect(server.searchBodies).toHaveLength(2), { timeout: 5000 });
    await settled(result);
    expect(result.current.rankedError).toBeNull();

    server.search = "refused";
    rerender({ identity, query: "tea", filter: NO_FILTER });
    await waitFor(() => expect(result.current.rankedError).toBe(REFUSAL), { timeout: 5000 });
    rerender({ identity, query: "t", filter: NO_FILTER });
    expect(result.current.rankedError).toBeNull();
  });

  it("says nothing for a search a newer keystroke cut short", async () => {
    let refuse: (r: Response) => void = () => {};
    vi.mocked(fetch).mockImplementationOnce(async (_url, init) => {
      server.searchBodies.push(JSON.parse(String(init?.body)));
      return new Promise<Response>((resolve) => {
        refuse = resolve;
      });
    });
    const { result, rerender } = search("coffee");
    await waitFor(() => expect(server.searchBodies).toHaveLength(1), { timeout: 5000 });
    rerender({ identity, query: "coffees", filter: NO_FILTER });
    await waitFor(() => expect(server.searchBodies).toHaveLength(2), { timeout: 5000 });
    await act(async () => refuse(json({ detail: { code: "SCOPE_TOO_LARGE", message: REFUSAL } }, 422)));
    await settled(result);
    expect(result.current.rankedError).toBeNull();
  });

  it("drops another namespace's failure on the first render under the new one", async () => {
    server.search = "refused";
    const { result, rerender } = search("coffee");
    await waitFor(() => expect(result.current.rankedError).toBe(REFUSAL), { timeout: 5000 });
    rerender({ identity: { ...identity, namespace: "bob" }, query: "coffee", filter: NO_FILTER });
    expect(result.current.rankedError).toBeNull();
  });
});

describe("useMemorySearch keeps what the ranked answer left out", () => {
  const RERANK = "rerank: input_order_kept (ReadTimeout)";
  const LEXICAL = "memory.search: lexical_leg_skipped";

  // Fails when the hook keeps one note of the answer, or none.
  it("keeps every note of the ranked answer", async () => {
    server.search = { results: [hit("held")], embedding_model: "m", degraded: [RERANK, LEXICAL] };
    const { result } = search("coffee", NO_FILTER, [entry("held")]);
    await waitFor(() => expect(result.current.searchNotes).toEqual([RERANK, LEXICAL]), { timeout: 5000 });
    await settled(result);
    expect(result.current.searchHits).toHaveLength(1);
  });

  it("holds no note for an answer that carries none", async () => {
    const { result } = search("coffee");
    await waitFor(() => expect(server.searchBodies).toHaveLength(1), { timeout: 5000 });
    await settled(result);
    expect(result.current.searchNotes).toEqual([]);
  });

  // Fails when an earlier answer's notes stand over a later search, a failed one or an
  // empty box.
  it("empties the notes when a later ranking starts, when it fails and when the box is cleared", async () => {
    server.search = { results: [], embedding_model: "m", degraded: [RERANK] };
    const { result, rerender } = search("coffee");
    await waitFor(() => expect(result.current.searchNotes).toEqual([RERANK]), { timeout: 5000 });

    // A later ranking: the notes go as it starts, before its answer lands.
    let answer: (r: Response) => void = () => {};
    vi.mocked(fetch).mockImplementationOnce(async (_url, init) => {
      server.searchBodies.push(JSON.parse(String(init?.body)));
      return new Promise<Response>((resolve) => {
        answer = resolve;
      });
    });
    rerender({ identity, query: "coffees", filter: NO_FILTER });
    await waitFor(() => expect(server.searchBodies).toHaveLength(2), { timeout: 5000 });
    await waitFor(() => expect(result.current.searchNotes).toEqual([]), { timeout: 5000 });
    await act(async () => answer(json({ results: [], embedding_model: "m", degraded: [LEXICAL] })));
    await waitFor(() => expect(result.current.searchNotes).toEqual([LEXICAL]), { timeout: 5000 });

    // A failed ranking says why it failed and keeps no note of the answer before it.
    server.search = "refused";
    rerender({ identity, query: "tea", filter: NO_FILTER });
    await waitFor(() => expect(result.current.rankedError).toBe(REFUSAL), { timeout: 5000 });
    expect(result.current.searchNotes).toEqual([]);

    server.search = { results: [], embedding_model: "m", degraded: [RERANK] };
    rerender({ identity, query: "teas", filter: NO_FILTER });
    await waitFor(() => expect(result.current.searchNotes).toEqual([RERANK]), { timeout: 5000 });
    rerender({ identity, query: "t", filter: NO_FILTER });
    expect(result.current.searchNotes).toEqual([]);
  });
});

describe("useMemorySearch sends the list's agent filter with its ranked search", () => {
  it("sends the agent as given, or every agent without one, and searches again on an agent change only", async () => {
    const { result, rerender } = search("coffee");
    await waitFor(() => expect(server.searchBodies).toHaveLength(1), { timeout: 5000 });
    expect(server.searchBodies[0]).toMatchObject({ agent: "*", scope: "private" });
    expect(server.searchBodies[0]).not.toHaveProperty("user_id");

    rerender({ identity, query: "coffee", filter: { tags: [], agent: "a" } });
    await waitFor(() => expect(server.searchBodies).toHaveLength(2), { timeout: 5000 });
    expect(server.searchBodies[1]).toMatchObject({ org: "dev", namespace: "alice", agent: "a", scope: "private" });
    expect(server.searchBodies[1]).not.toHaveProperty("session_id");

    rerender({ identity, query: "coffee", filter: { tags: [], agent: "Bot" } });
    await waitFor(() => expect(server.searchBodies).toHaveLength(3), { timeout: 5000 });
    expect(server.searchBodies[2]).toMatchObject({ agent: "Bot" });

    // a tag change alone reuses the ranking
    rerender({ identity, query: "coffee", filter: { tags: ["x"], agent: "Bot" } });
    await settled(result);
    await new Promise((r) => setTimeout(r, 400));
    expect(server.searchBodies).toHaveLength(3);
  });
});
