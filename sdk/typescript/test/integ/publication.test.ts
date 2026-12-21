/**
 * A publication against a running Loom. Set LOOM_BASE_URL and LOOM_API_KEY (a writer token on
 * LOOM_ORG); each run writes to a fresh namespace.
 *
 *   LOOM_BASE_URL=http://127.0.0.1:7777 LOOM_API_KEY=… LOOM_ORG=dev npm run test:integ -- test/integ/publication.test.ts
 */
import { describe, expect, it } from "vitest";
import { Agent, LoomClient, LoomError, PublicationError } from "../../src/index.js";

const base = process.env.LOOM_BASE_URL ?? "";
const key = process.env.LOOM_API_KEY ?? "";
const org = process.env.LOOM_ORG ?? "dev";

const PARTS: Record<string, string> = {
  "guide/install": "Install the agent with one command and check its version.",
  "guide/configure": "Point the agent at the server and pick a namespace.",
  "guide/upgrade": "Upgrade one replica at a time; both builds serve meanwhile.",
};

/** A fetch that sends every request and, for the `lose`-th `knowledge.add`, reads the server's
 *  whole answer and then throws as a timed-out call does: stored, and the answer lost. */
function losing(lose: number): typeof fetch {
  let adds = 0;
  return async (input, init) => {
    const res = await fetch(input, init);
    if (String(input).endsWith("/v1/knowledge.add") && ++adds === lose) {
      await res.text();
      throw new DOMException("lost", "AbortError");
    }
    return res;
  };
}

describe.skipIf(!base || !key)("a publication against a live loom", () => {
  it("stores a part whose answer was lost once and completes on a re-run", async () => {
    const ns = `ts-pub-${Math.random().toString(16).slice(2, 10)}`;
    const lossy = new Agent(
      org,
      ns,
      "publisher",
      new LoomClient({ baseUrl: base, apiKey: key, fetch: losing(3), retry: { maxAttempts: 1 } }),
    );
    const bot = new Agent(org, ns, "publisher", new LoomClient({ baseUrl: base, apiKey: key }));

    const pub = lossy.publication("handbook");
    const entries = Object.entries(PARTS);
    const first = [];
    for (const [uri, text] of entries.slice(0, 2)) first.push(await pub.add(uri, text));
    await expect(pub.add("guide/upgrade", PARTS["guide/upgrade"] as string)).rejects.toBeInstanceOf(LoomError);
    await expect(pub.complete()).rejects.toBeInstanceOf(PublicationError);
    expect(await bot.publication("handbook").read()).toBeNull();
    const stored: Record<string, string> = {};
    for (const [uri] of entries) {
      const got = await bot.call("knowledge.get", { source_uri: uri } as never);
      stored[uri] = String(got.doc_id);
    }
    expect(first.map((p) => p.docId)).toEqual([stored["guide/install"], stored["guide/configure"]]);

    const rerun = bot.publication("handbook");
    const again = [];
    for (const [uri, text] of entries) again.push(await rerun.add(uri, text));
    const done = await rerun.complete();
    expect(again.map((p) => [p.sourceUri, p.revision, p.docId])).toEqual(entries.map(([uri]) => [uri, 1, stored[uri]]));
    expect(done.parts.map((p) => p.part)).toEqual(Object.keys(PARTS).sort());

    const got = await bot.publication("handbook").read();
    expect(got?.parts.map((p) => p.revision)).toEqual([1, 1, 1]);
    const search = () =>
      bot.call("knowledge.search", { query: "agent", tags: ["publication:handbook"], top_k: 20 } as never);
    const missing = (r: Awaited<ReturnType<typeof search>>) =>
      Object.keys(PARTS).filter((uri) => !r.results.some((h) => h.source_uri === uri));
    // A document is searchable once its embedding lands: wait up to 15 s for every part.
    let reply = await search();
    for (let i = 0; i < 60 && missing(reply).length > 0; i++) {
      await new Promise((r) => setTimeout(r, 250));
      reply = await search();
    }
    expect(missing(reply)).toEqual([]);
    expect(await bot.publishedOnly(reply.results)).toEqual(reply.results);
  });
});
