import { afterEach, describe, expect, it, vi } from "vitest";
import {
  compareRevisions,
  getRequestServed,
  getRevisionRuns,
  getRunReliance,
  listRunsPage,
  REQUEST_ID_MAX,
  RUN_LIST_MAX_Q,
} from "./runs";

// run.list takes a search of at most RUN_LIST_MAX_Q characters: a longer one (a pasted
// goal) is cut to it, so the page shows results rather than a 422.

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listRunsPage", () => {
  it("cuts a search longer than run.list takes", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ runs: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);
    await listRunsPage({ org: "dev", namespace: "team" }, { q: `  ${"x".repeat(RUN_LIST_MAX_Q + 50)}  ` });
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body)) as { q: string };
    expect(body.q).toHaveLength(RUN_LIST_MAX_Q);
  });

  it("cuts by characters, never inside one", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ runs: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);
    await listRunsPage({ org: "dev", namespace: "team" }, { q: "😀".repeat(RUN_LIST_MAX_Q + 50) });
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body)) as { q: string };
    expect(Array.from(body.q)).toHaveLength(RUN_LIST_MAX_Q);
    expect(body.q).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
  });

  // A full later page has no total and still pages; a server that ignores `offset` does not.
  it("tells a full later page from a server that does not page", async () => {
    const answer = (out: object) =>
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => Response.json(out)),
      );
    const id = { org: "dev", namespace: "team" };
    answer({ runs: [] });
    expect(await listRunsPage(id, { offset: 50 })).toMatchObject({ total: null, paged: true });
    answer({ runs: [], ignored_args: ["offset", "order_by"] });
    expect(await listRunsPage(id, { offset: 50 })).toMatchObject({ total: null, paged: false });
    answer({ runs: [] });
    expect(await listRunsPage(id, {})).toMatchObject({ total: null, paged: false });
    answer({ runs: [], total: 0 });
    expect(await listRunsPage(id, {})).toMatchObject({ total: 0, paged: true });
  });

  // Fails when a document's or a skill's key leaves without its kind (the server then reads
  // it as a memory key), or a memory key's request gains a field it did not carry.
  it("sends served_kind with a document or a skill key, and none with a memory key", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ runs: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);
    const id = { org: "dev", namespace: "team" };
    const body = (n: number) => JSON.parse(String(fetchMock.mock.calls[n][1]?.body)) as Record<string, unknown>;
    await listRunsPage(id, { servedKey: "docs://runbook", servedKind: "document" });
    expect(body(0)).toMatchObject({ served_key: "docs://runbook", served_kind: "document" });
    await listRunsPage(id, { servedKey: "deploy-notes", servedKind: "skill" });
    expect(body(1)).toMatchObject({ served_key: "deploy-notes", served_kind: "skill" });
    await listRunsPage(id, { servedKey: "deploy/window", servedKind: "memory" });
    expect(body(2)).toMatchObject({ served_key: "deploy/window" });
    expect(body(2)).not.toHaveProperty("served_kind");
    await listRunsPage(id, { servedKey: "deploy/window" });
    expect(body(3)).not.toHaveProperty("served_kind");
    // A kind with no key filters nothing and is not sent.
    await listRunsPage(id, { servedKind: "document" });
    expect(body(4)).not.toHaveProperty("served_kind");
    expect(body(4)).not.toHaveProperty("served_key");
  });
});

describe("getRunReliance", () => {
  it("asks for the run in the namespace the page reads", async () => {
    const answer = { found: true, items: [], truncated: false };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    expect(await getRunReliance({ org: "dev", namespace: "team" }, "r-1", [])).toEqual(answer);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/run\.reliance$/);
    const sent: unknown = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(sent).toMatchObject({ org: "dev", namespace: "team", run_id: "r-1" });
    // A read that names no other namespace sends no list: a server a release behind names nothing ignored.
    expect(sent).not.toHaveProperty("namespaces");
  });

  it("names the other namespaces whose reads of the run are listed", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ found: true, items: [], truncated: false }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await getRunReliance({ org: "dev", namespace: "team" }, "r-1", ["platform", "research"]);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      namespace: "team",
      run_id: "r-1",
      namespaces: ["platform", "research"],
    });
  });
});

describe("getRequestServed", () => {
  // Fails when the read names a run or other namespaces beside the request (the server
  // refuses both), or sends an id over the op's bound, which is a 422.
  it("sends the request id, cut to the op's bound, with no run id and no namespaces", async () => {
    const answer = { found: false, items: [], truncated: false };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    const body = (n: number) => JSON.parse(String(fetchMock.mock.calls[n][1]?.body)) as Record<string, unknown>;
    expect(await getRequestServed({ org: "dev", namespace: "team" }, "  req-1  ", false)).toEqual(answer);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/run\.reliance$/);
    // `consumer` is what every dashboard request carries.
    expect(body(0)).toEqual({ consumer: "loom-ui", org: "dev", namespace: "team", request_id: "req-1" });
    await getRequestServed({ org: "dev", namespace: "team" }, "r".repeat(REQUEST_ID_MAX + 20), false);
    expect(body(1).request_id).toHaveLength(REQUEST_ID_MAX);
  });

  // Fails when Show as served on a request reads the list without the text.
  it("asks for the text with include_content", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
      Response.json({ found: true, items: [], truncated: false }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await getRequestServed({ org: "dev", namespace: "team" }, "req-1", true);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      request_id: "req-1",
      include_content: true,
    });
  });
});

describe("getRevisionRuns", () => {
  // Fails when the read names the item, its window or the run namespaces under another
  // field than the server reads, or asks another operation.
  it("posts the item, the window and the run namespaces", async () => {
    const answer = { found: false, kind: "document", key: "docs://runbook", revisions: [], statement: "" };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    const got = await getRevisionRuns(
      { org: "dev", namespace: "kb" },
      {
        kind: "document",
        key: "docs://runbook",
        since: "2026-11-10T00:00:00.000Z",
        limit: 10,
        runNamespaces: ["team"],
      },
    );
    expect(got).toEqual(answer);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/run\.revision_runs$/);
    // `consumer` is what every dashboard request carries.
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "kb",
      kind: "document",
      key: "docs://runbook",
      since: "2026-11-10T00:00:00.000Z",
      limit: 10,
      run_namespaces: ["team"],
    });
  });

  // Fails when a read with no end date sends one (the window would end where the field
  // says), or a read with one leaves it out.
  it("sends until only when it is given", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ found: false }));
    vi.stubGlobal("fetch", fetchMock);
    const body = (n: number) => JSON.parse(String(fetchMock.mock.calls[n][1]?.body)) as Record<string, unknown>;
    const item = { kind: "memory" as const, key: "deploy_window", since: "2026-10-01T00:00:00.000Z", limit: 20 };
    await getRevisionRuns({ org: "dev", namespace: "team" }, { ...item, runNamespaces: [] });
    expect(body(0)).not.toHaveProperty("until");
    expect(body(0)).toMatchObject({ limit: 20 });
    await getRevisionRuns(
      { org: "dev", namespace: "team" },
      { ...item, until: "2026-10-31T00:00:00.000Z", runNamespaces: [] },
    );
    expect(body(1)).toMatchObject({ since: "2026-10-01T00:00:00.000Z", until: "2026-10-31T00:00:00.000Z" });
  });

  // Fails when a read by report also names a kind or a key: the server refuses either beside
  // `report_id`.
  it("names a report by report_id and sends neither kind nor key", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ found: false }));
    vi.stubGlobal("fetch", fetchMock);
    await getRevisionRuns(
      { org: "dev", namespace: "team" },
      { reportId: "0123456789abcdef0123456789abcdef", since: "2026-11-10T00:00:00.000Z", limit: 10, runNamespaces: [] },
    );
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      report_id: "0123456789abcdef0123456789abcdef",
      since: "2026-11-10T00:00:00.000Z",
      limit: 10,
      run_namespaces: [],
    });
  });
});

describe("compareRevisions", () => {
  // Fails when a version leaves as a JSON number, which rounds a memory's, or the task set,
  // the run namespaces or the window go under another field than the server reads.
  it("posts the two versions as text, the task set, the run namespaces and the window", async () => {
    const answer = { found: false, kind: "memory", key: "deploy_window", missing: ["baseline"], statement: "" };
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json(answer));
    vi.stubGlobal("fetch", fetchMock);
    const got = await compareRevisions(
      { org: "dev", namespace: "team" },
      {
        kind: "memory",
        key: "deploy_window",
        baseline: "1796308329123456789",
        compared: "1796308329123456790",
        taskSet: { agent: [], environment: [], model: ["m-large"], consumer: [""] },
        runNamespaces: ["platform"],
        since: "2026-11-10T00:00:00Z",
        until: "2026-12-10T00:00:00Z",
      },
    );
    expect(got).toEqual(answer);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/v1\/run\.compare_revisions$/);
    const sent = String(fetchMock.mock.calls[0][1]?.body);
    expect(sent).toContain('"baseline":"1796308329123456789"');
    expect(sent).toContain('"compared":"1796308329123456790"');
    // The top-level `consumer` is what every dashboard request carries; the task set's is a filter.
    expect(JSON.parse(sent)).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      kind: "memory",
      key: "deploy_window",
      baseline: "1796308329123456789",
      compared: "1796308329123456790",
      task_set: { agent: [], environment: [], model: ["m-large"], consumer: [""] },
      run_namespaces: ["platform"],
      since: "2026-11-10T00:00:00Z",
      until: "2026-12-10T00:00:00Z",
    });
  });
});
