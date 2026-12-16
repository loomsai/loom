import { afterEach, describe, expect, it, vi } from "vitest";
import { getSuiteAt, readSuiteResults } from "./suiteResults";

// The two requests the Suite checks make: what each sends.

function stubFetch(body: unknown) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body)));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sent(fetchMock: ReturnType<typeof stubFetch>): { url: string; body: Record<string, unknown> } {
  const [url, init] = fetchMock.mock.calls[0];
  return { url: String(url), body: JSON.parse(String(init?.body)) as Record<string, unknown> };
}

const ID = { org: "acme", namespace: "team" };

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the suite results client", () => {
  // Fails if the read names another key or drops the hash: the server would then answer
  // for content the review does not show.
  it("reads the results of one key for one content", async () => {
    const fetchMock = stubFetch({ covered: false });
    expect(await readSuiteResults(ID, { memoryKey: "policy/refunds" }, "c".repeat(64))).toEqual({ covered: false });
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/knowledge\.suites\.results$/);
    expect(body).toMatchObject({ ...ID, memory_key: "policy/refunds", content_sha256: "c".repeat(64) });
    expect(body).not.toHaveProperty("source_uri");
  });

  // Fails if a document's results are asked for under a key, or with a key beside the
  // address: the server refuses a body that names both.
  it("reads the results of one document by its address", async () => {
    const fetchMock = stubFetch({ covered: false });
    await readSuiteResults(ID, { sourceUri: "docs/policies/refunds.md" }, "c".repeat(64));
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/knowledge\.suites\.results$/);
    expect(body).toMatchObject({ ...ID, source_uri: "docs/policies/refunds.md", content_sha256: "c".repeat(64) });
    expect(body).not.toHaveProperty("memory_key");
  });

  // Fails if the read drops the revision: the cases shown would be the current ones, not
  // the ones the results were recorded for.
  it("reads a suite's cases at the revision it is handed", async () => {
    const fetchMock = stubFetch({ found: true, revision: 5 });
    await getSuiteAt(ID, "finance", 5);
    const { url, body } = sent(fetchMock);
    expect(url).toMatch(/\/v1\/knowledge\.suites\.get$/);
    expect(body).toMatchObject({ ...ID, suite: "finance", revision: 5 });
  });
});
