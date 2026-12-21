import { afterEach, describe, expect, it, vi } from "vitest";
import { invalidateShared } from "./sharedReads";
import { sharedTagVocabulary } from "./tagVocabulary";

afterEach(() => invalidateShared());

describe("sharedTagVocabulary", () => {
  it("reads the taxonomy's tags, not a 500-row memory.list", async () => {
    const posts: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        posts.push(url.replace(/^https?:\/\/[^/]+/, "").split("?")[0] + " " + String(init?.body ?? ""));
        return new Response(
          JSON.stringify({
            tags: [
              { value: "runbook", count: 3 },
              { value: "alerts", count: 9 },
            ],
            entities: [],
            memory_types: [],
            memory_count: 12,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }),
    );
    try {
      const tags = await sharedTagVocabulary({ org: "acme", namespace: "vocab-ns", agent: "loom-ui" });
      expect(tags).toEqual(["alerts", "runbook"]);
      expect(posts).toHaveLength(1);
      expect(posts[0]).toContain("/v1/namespace.taxonomy");
      expect(posts[0]).toContain('"top_n_tags":500');
      expect(posts[0]).toContain('"top_n_communities":0');
      expect(posts.some((p) => p.startsWith("/v1/memory.list"))).toBe(false);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
