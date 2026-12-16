/** The pointer block is the plugins' prompt hook's: one fixture holds the three to one rule. */
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { Agent } from "./agent.js";
import { LoomClient } from "./client.js";
import { type PointerReply, type PointerRequest, type PointerUnit, pointerBlockFor, pointerRequest } from "./index.js";
import { DOC_WORDS, INTENT_HEAD_LEXEMES, LONG_QUERY_LEXEMES, redactSecrets, TEST_WORDS } from "./pointers.js";
import { Transport } from "./transport.js";

const FIXTURES = new URL("../../../integrations/claude-code-plugin/tests/fixtures/", import.meta.url);
const read = (name: string) => JSON.parse(readFileSync(new URL(name, FIXTURES), "utf8"));

interface Case {
  name: string;
  prompt: string;
  pad?: [string, number];
  tail?: string;
  top_k?: number;
  query: string | null;
  reply?: (Omit<PointerReply, "results"> & { results?: PointerUnit[] | string }) | null;
  block: string;
}
const SHARED: {
  request: Record<string, unknown>;
  results: Record<string, PointerUnit[]>;
  cases: Case[];
} = read("pointer-block.json");
// What an SDK sends: the hook's fields, with no reranker and no model-backed leg.
const SENT = SHARED.request;
const textOf = (c: Case) => c.prompt + (c.pad ? c.pad[0].repeat(c.pad[1]) : "") + (c.tail ?? "");
const replyOf = (c: Case): PointerReply | null => {
  if (!c.reply) return null;
  const { results, ...rest } = c.reply;
  return { ...rest, results: typeof results === "string" ? SHARED.results[results] : results };
};

function harness(data: unknown, status = 200) {
  const calls: Array<{ op: string; body: Record<string, unknown> }> = [];
  const fetch = async (url: string, init: RequestInit) => {
    calls.push({ op: url.split("/v1/")[1], body: JSON.parse(String(init.body)) });
    return new Response(JSON.stringify(data), { status });
  };
  const client = new LoomClient(
    new Transport({ baseUrl: "http://x", fetch, logLevel: "off", retry: { maxAttempts: 1 } }),
  );
  return { agent: new Agent("acme", "memory-home", "pipeline", client), calls };
}

describe("the pointer block", () => {
  it("has enough shared cases to mean something", () => {
    expect(SHARED.cases.length).toBeGreaterThan(50);
  });

  it.each(SHARED.cases.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    const prompt = textOf(c);
    const topK = c.top_k ?? (SHARED.request.top_k as number);
    const request: PointerRequest | null = pointerRequest(prompt, { topK });
    if (c.query === null) {
      expect(request).toBeNull();
      return;
    }
    if (!request) throw new Error("no request for a prompt the hook searches for");
    expect(request).toEqual({ ...SENT, query: c.query, top_k: topK });
    expect(pointerBlockFor(prompt, request, replyOf(c))).toBe(c.block);
  });

  it("reads what a query asks for as the index and the hook do", () => {
    const intent = read("search-intent.json");
    expect([...TEST_WORDS].sort()).toEqual(intent.test_words);
    expect([...DOC_WORDS].sort()).toEqual(intent.doc_words);
    expect(LONG_QUERY_LEXEMES).toBe(intent.long_query_lexemes);
    expect(INTENT_HEAD_LEXEMES).toBe(intent.intent_head_lexemes);
  });

  it("sends one search on the named code namespace and returns the block", async () => {
    const c = SHARED.cases.find((one) => one.name === "an issue is searched whole and gets its places to edit") as Case;
    const { agent, calls } = harness(replyOf(c));
    const block = await agent.pointerBlock(c.prompt, { namespace: "code-repo" });
    expect(block).toBe(c.block);
    expect(calls).toHaveLength(1);
    expect(calls[0].op).toBe("code.search");
    expect(calls[0].body).toMatchObject({ ...SENT, query: c.query, org: "acme", namespace: "code-repo" });
    expect(agent.namespace).toBe("memory-home");
  });

  it("with serverDefaults names neither the reranker nor the model-backed legs, and builds the same block", async () => {
    const c = SHARED.cases.find((one) => one.name === "an issue is searched whole and gets its places to edit") as Case;
    const { rerank, llm_legs, ...rest } = pointerRequest(c.prompt) as PointerRequest;
    expect([rerank, llm_legs]).toEqual(["none", "none"]);
    expect(pointerRequest(c.prompt, { serverDefaults: true })).toEqual(rest);
    const { agent, calls } = harness(replyOf(c));
    expect(await agent.pointerBlock(c.prompt, { namespace: "code-repo", serverDefaults: true })).toBe(c.block);
    expect(calls[0].body).toMatchObject({ ...rest, org: "acme", namespace: "code-repo" });
    expect(calls[0].body).not.toHaveProperty("rerank");
    expect(calls[0].body).not.toHaveProperty("llm_legs");
  });

  it("writes the checkout prefix before each path and lists as many as asked", async () => {
    const c = SHARED.cases.find((one) => one.name === "the caller's count lists up to five") as Case;
    const { agent, calls } = harness(replyOf(c));
    const block = await agent.pointerBlock(c.prompt, { namespace: "code-repo", topK: 5, checkoutPrefix: "repo/" });
    expect(block).toBe(c.block.replaceAll("\n- ", "\n- repo/"));
    expect(calls[0].body.top_k).toBe(5);
    expect(calls[0].body.org).toBe("acme");
    await agent.pointerBlock(c.prompt, { namespace: "code-repo", org: "other-org" });
    expect(calls[1].body).toMatchObject({ org: "other-org", namespace: "code-repo" });
    expect(() => pointerRequest(c.prompt, { topK: 6 })).toThrow(/topK/);
    expect(() => pointerRequest(c.prompt, { topK: 0 })).toThrow(/topK/);
  });

  it("sends no request for a prompt the hook does not search for", async () => {
    const { agent, calls } = harness({});
    expect(await agent.pointerBlock("continue", { namespace: "code-repo" })).toBe("");
    expect(await agent.pointerBlock("Where is retry_upload defined?", { namespace: "code-repo" })).toBe("");
    expect(calls).toEqual([]);
  });

  it("sends no request when replacing the credentials leaves no text", async () => {
    // An unterminated private-key block in a prompt longer than the head scan reaches.
    const prompt = `The upload retry gives up after one timeout. -----BEGIN EXAMPLE PRIVATE KEY-----\n${"A".repeat(200_000)}`;
    expect(pointerRequest(prompt)).toBeNull();
    const { agent, calls } = harness({});
    expect(await agent.pointerBlock(prompt, { namespace: "code-repo" })).toBe("");
    expect(calls).toEqual([]);
  });

  it("raises a refused request and tries no other namespace", async () => {
    const { agent, calls } = harness({ detail: { code: "FORBIDDEN", message: "denied" } }, 403);
    await expect(
      agent.pointerBlock("The upload retry gives up after one timeout", { namespace: "code-repo" }),
    ).rejects.toThrow();
    expect(calls).toHaveLength(1);
  });

  it("never sends half of a character at the cut", () => {
    const prompt = `The upload retry gives up. ${"𝒜".repeat(1200)}`;
    const request = pointerRequest(prompt);
    expect(request?.query.length).toBe(1999);
    expect(request?.query.endsWith("𝒜")).toBe(true);
  });

  it("replaces a credential and leaves the text around it", () => {
    expect(redactSecrets("push to https://bot:hunter2@git.example/x with token=abc123 now")).toBe(
      "push to https://[redacted]@git.example/x with token=[redacted] now",
    );
  });
});
