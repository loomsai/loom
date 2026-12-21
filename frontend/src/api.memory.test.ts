import { afterEach, describe, expect, it, vi } from "vitest";
import {
  getMemoryById,
  listMemories,
  type MemoryDetail,
  pinMemory,
  rowIdentity,
  unpinMemory,
  verifyMemory,
} from "./api";

afterEach(() => vi.unstubAllGlobals());

describe("unpinMemory", () => {
  it("calls the explicit unpin operation instead of pinning the row again", async () => {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ unpinned: true, reason: "", memory_id: "m1", version: 2 }), {
          status: 200,
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await unpinMemory({ org: "dev", namespace: "local", agent: "loom-ui" }, "k1");

    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/v1/memory.unpin");
    expect(JSON.parse(String(init?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "local",
      agent: "loom-ui",
      memory_key: "k1",
    });

    await unpinMemory({ org: "dev", namespace: "local", agent: "bot", user_id: "alice", session_id: "s1" }, "k1");
    expect(JSON.parse(String(fetchMock.mock.calls[1]![1]?.body))).toMatchObject({
      agent: "bot",
      user_id: "alice",
      session_id: "s1",
    });
  });
});

describe("pinMemory", () => {
  const row: MemoryDetail = {
    found: true,
    value: "deploys freeze on Fridays",
    memory_type: "preference",
    confidence: 0.8,
    version: 3,
    pinned: false,
    created_at: "2026-09-18T09:00:00Z",
    tags: ["infra", "prod"],
    entities: ["deploy"],
    source_trace: "conversation:t1",
    source_resource_id: "doc-1",
    source_class: "extracted",
    sensitivity: "high",
    valid_at: "2026-09-01T00:00:00Z",
    valid_to: null,
    char_limit: 200,
  };

  async function pinBody(detail: MemoryDetail): Promise<Record<string, unknown>> {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ version: 4, pinned: true }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await pinMemory({ org: "dev", namespace: "local", agent: "loom-ui" }, "deploy/freeze", detail);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/v1/memory.pin");
    return JSON.parse(String(init?.body));
  }

  // memory.pin writes a whole new version as memory.set does, so a field the body leaves
  // out is lost on the pinned row.
  it("writes the row back with its tags, entities, confidence, sensitivity, provenance and validity", async () => {
    expect(await pinBody(row)).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "local",
      agent: "loom-ui",
      user_id: "-",
      session_id: "-",
      memory_key: "deploy/freeze",
      value: "deploys freeze on Fridays",
      memory_type: "preference",
      tags: ["infra", "prod"],
      entities: ["deploy"],
      confidence: 0.8,
      sensitivity: "high",
      source_trace: "conversation:t1",
      source_resource_id: "doc-1",
      valid_at: "2026-09-01T00:00:00Z",
      char_limit: 200,
    });
  });

  it("writes to the row's own agent, user and session, not the caller's", async () => {
    const body = await pinBody({ ...row, agent: "support-bot", user_id: "alice", session_id: "s1" });
    expect(body).toMatchObject({ agent: "support-bot", user_id: "alice", session_id: "s1" });
  });

  it("guards the write with the hash of the value it read", async () => {
    expect((await pinBody({ ...row, content_sha256: "abc" })).if_match_sha256).toBe("abc");
  });

  // memory.pin answers 422 for a trace the server writes itself.
  it("leaves out a source_trace the server reserves", async () => {
    for (const trace of ["correction:cor-0123456789abcdef0123-01:price", "copy_rule:r1@3", "memory.delete_version:7"]) {
      expect(await pinBody({ ...row, source_trace: trace })).not.toHaveProperty("source_trace");
    }
    expect((await pinBody({ ...row, source_trace: "corrections:t1" })).source_trace).toBe("corrections:t1");
  });

  it("declares the row's source_class only when a caller may declare it", async () => {
    expect((await pinBody({ ...row, source_class: "imported" })).source_class).toBe("imported");
    expect(await pinBody({ ...row, source_class: "asserted" })).not.toHaveProperty("source_class");
  });

  // A row that reads undecided by its tags is pinned with the tags that decide it, so it
  // stays decided after a later unpin.
  it("writes the row's kept_tags in place of its tags when it has them", async () => {
    const kept = ["infra", "source_role:assistant", "source_role:user"];
    expect((await pinBody({ ...row, kept_tags: kept })).tags).toEqual(kept);
    expect((await pinBody({ ...row, kept_tags: [] })).tags).toEqual(["infra", "prod"]);
  });
});

describe("listMemories", () => {
  async function listBody(opts: Parameters<typeof listMemories>[2]): Promise<Record<string, unknown>> {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ entries: [], total: 0, today: 0, truncated: false }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await listMemories({ org: "dev", namespace: "local", agent: "loom-ui" }, 50, opts);
    return JSON.parse(String(fetchMock.mock.calls[0]![1]?.body));
  }

  it("asks for undecided rows only when the Undecided status is on", async () => {
    expect((await listBody({ undecidedOnly: true })).undecided_only).toBe(true);
    expect(await listBody({})).not.toHaveProperty("undecided_only");
    expect(await listBody({ undecidedOnly: false })).not.toHaveProperty("undecided_only");
  });
});

describe("verifyMemory", () => {
  const row: MemoryDetail = {
    found: true,
    value: "deploys freeze on Fridays",
    memory_type: "semantic",
    confidence: 1,
    version: 3,
    pinned: false,
    created_at: "2026-09-18T09:00:00Z",
    agent: "support-bot",
    user_id: "alice",
    session_id: "s1",
    content_sha256: "abc",
  };

  async function verifyBody(detail: MemoryDetail, revoke = false): Promise<Record<string, unknown>> {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ found: true, changed: true }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const id = rowIdentity({ org: "dev", namespace: "local", agent: "loom-ui" }, detail);
    await verifyMemory(id, "deploy/freeze", { revoke, ifMatchSha256: detail.content_sha256 });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/v1/memory.verify");
    return JSON.parse(String(init?.body));
  }

  // The hash names one row's content: the call addresses that row, not the caller's own.
  it("sends the hash of the content shown, at the row's own agent, user and session", async () => {
    expect(await verifyBody(row)).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "local",
      agent: "support-bot",
      user_id: "alice",
      session_id: "s1",
      memory_key: "deploy/freeze",
      revoke: false,
      if_match_sha256: "abc",
    });
    expect(await verifyBody(row, true)).toMatchObject({ revoke: true, if_match_sha256: "abc" });
  });

  it("sends no precondition when the read carried no hash", async () => {
    const body = await verifyBody({ ...row, user_id: undefined, session_id: undefined, content_sha256: undefined });
    expect(body).not.toHaveProperty("if_match_sha256");
    expect(body).toMatchObject({ agent: "support-bot", user_id: "-", session_id: "-" });
  });
});

describe("getMemoryById", () => {
  it("asks for a high row without its value when the caller only names it", async () => {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ found: false }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await getMemoryById("dev", "m1", { omit_high_value: true });

    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/v1/memory.get_by_id");
    expect(JSON.parse(String(init?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      memory_id: "m1",
      omit_high_value: true,
    });
  });
});

describe("the dashboard's consumer", () => {
  it("names every call the dashboard's, and keeps a consumer the body names", async () => {
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const { post } = await import("./api");
    await post("/v1/memory.get", { org: "dev", memory_key: "k" });
    await post("/v1/code.search", { org: "dev", consumer: "someone-else" });
    const bodies = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init.body)));
    expect(bodies.map((b) => b.consumer)).toEqual(["loom-ui", "someone-else"]);
  });

  it("leaves a route that is not an op as it is: the model setup refuses an unknown field", async () => {
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const { resetModelConfiguration, retryModelConfiguration } = await import("./api/models");
    await resetModelConfiguration("v1");
    await retryModelConfiguration("c1");
    const bodies = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init.body)));
    expect(bodies).toEqual([{ expected_version: "v1" }, { config_id: "c1" }]);
  });
});

describe("the inspector's section reads", () => {
  it("name the user and session of the row they were opened on, and none for the caller's own", async () => {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ rows: [], results: [], steps: [] }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { getProvenance, memoryHistory, memoryRelated } = await import("./api");
    const owned = { org: "dev", namespace: "team", agent: "claude-code", user_id: "ada", session_id: "-" };
    for (const read of [memoryHistory, memoryRelated, getProvenance]) {
      await read(owned, "k");
      await read({ org: "dev", namespace: "team", agent: "loom-ui" }, "k");
    }
    const bodies = fetchMock.mock.calls.map(([url, init]) => [url, JSON.parse(String(init?.body))] as const);
    expect(bodies.map(([url]) => url)).toEqual([
      "/v1/memory.history",
      "/v1/memory.history",
      "/v1/memory.related",
      "/v1/memory.related",
      "/v1/memory.provenance",
      "/v1/memory.provenance",
    ]);
    for (const [i, [, body]] of bodies.entries()) {
      if (i % 2 === 0) expect(body).toMatchObject({ agent: "claude-code", user_id: "ada", session_id: "-" });
      else expect(body).not.toHaveProperty("user_id");
    }
  });

  // A server that does not read `cursor` answers the newest versions again: appended as a
  // next page they would be a second copy of the rows already shown.
  it("memoryHistory fails a read whose cursor the server did not read", async () => {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const newest = [
      { version: 2, value: "b" },
      { version: 1, value: "a" },
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ rows: newest, ignored_args: ["cursor"] }), { status: 200 })),
    );
    const { memoryHistory } = await import("./api");
    const id = { org: "dev", namespace: "team", agent: "loom-ui" };
    await expect(memoryHistory(id, "k", 20, { cursor: "c1" })).rejects.toThrow(/cursor/);
    // The same answer to a read that sent no cursor names nothing the read asked for.
    await expect(memoryHistory(id, "k", 20)).resolves.toMatchObject({ rows: newest });
  });
});

describe("the change list's read", () => {
  // Fails when a bound or an agent that was not chosen is sent (the server refuses an
  // empty one), or when a chosen one is dropped and the list is the whole namespace's.
  it("memoryChanges sends until and agent only when given", async () => {
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ changes: [] }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { memoryChanges } = await import("./api");
    const id = { org: "dev", namespace: "team", agent: "loom-ui" };
    const since = "2029-12-01T00:00:00Z";
    const until = "2029-12-31T23:59:59.999Z";
    await memoryChanges(id, since);
    await memoryChanges({ ...id, user_id: "u1", session_id: "s1" }, since);
    await memoryChanges(id, since, { until: "", agent: "" });
    await memoryChanges(id, since, { until, agent: "support-bot", kinds: ["deleted"], cursor: "c-2" });
    const bodies = fetchMock.mock.calls.map(([url, init]) => {
      const { consumer: _, ...body } = JSON.parse(String(init?.body));
      return [url, body];
    });
    const bare = { org: "dev", namespace: "team", since, limit: 200 };
    expect(bodies).toEqual([
      ["/v1/memory.changes", bare],
      ["/v1/memory.changes", { ...bare, user_id: "u1", session_id: "s1" }],
      ["/v1/memory.changes", bare],
      ["/v1/memory.changes", { ...bare, until, agent: "support-bot", kinds: ["deleted"], cursor: "c-2" }],
    ]);
  });
});

describe("proposeMemoryTo", () => {
  const row: MemoryDetail = {
    found: true,
    value: "deploys freeze on Fridays",
    memory_type: "preference",
    confidence: 0.8,
    version: 3,
    pinned: true,
    created_at: "2026-09-18T09:00:00Z",
    tags: ["infra"],
    entities: ["deploy"],
    source_trace: "conversation:t1",
    source_resource_id: "doc-1",
    source_class: "extracted",
    sensitivity: "medium",
    valid_at: "2026-09-01T00:00:00Z",
    agent: "claude-code",
    user_id: "ada",
    session_id: "s1",
  };

  // Fails when the proposal is written live, under the source row's writer, over another
  // proposal of the key, without the fields the row carries, or with a source other than
  // the row it was proposed from: the row's own source is one the other namespace's review
  // cannot read.
  it("writes the row as a namespace-wide proposal in the other namespace, under the same key", async () => {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ version: 1, status: "proposed" }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { proposeMemoryTo } = await import("./api");
    expect(await proposeMemoryTo("dev", "team", "ops", "deploy/freeze", row)).toMatchObject({ status: "proposed" });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/v1/memory.set");
    expect(JSON.parse(String(init?.body))).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "ops",
      agent: "-",
      memory_key: "deploy/freeze",
      value: "deploys freeze on Fridays",
      memory_type: "preference",
      tags: ["infra"],
      entities: ["deploy"],
      confidence: 0.8,
      sensitivity: "medium",
      source_trace: "memory:team/deploy/freeze",
      source_class: "imported",
      valid_at: "2026-09-01T00:00:00Z",
      proposed: true,
      if_match_sha256: "absent",
    });

    // A source whose name must not be stated: the proposal states no source.
    await proposeMemoryTo("dev", null, "ops", "deploy/freeze", row);
    const sent = JSON.parse(String(fetchMock.mock.calls[1]![1]?.body));
    expect(sent.source_trace).toBeUndefined();
    expect(sent.source_class).toBe("imported");
  });
});

describe("copyMemoryTo", () => {
  it("copies a row opened under its user and session as that row, and the newest row of the key otherwise", async () => {
    vi.stubGlobal("localStorage", {
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
      key: vi.fn(() => null),
      length: 0,
    });
    const fetchMock = vi.fn(
      async (..._args: Parameters<typeof fetch>): Promise<Response> =>
        new Response(JSON.stringify({ copied: true }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { copyMemoryTo } = await import("./api");
    await copyMemoryTo(
      { org: "dev", namespace: "team", agent: "claude-code", user_id: "ada", session_id: "-" },
      "k",
      "other",
    );
    await copyMemoryTo({ org: "dev", namespace: "team", agent: "loom-ui" }, "k", "other");
    const [owned, plain] = fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)));
    expect(owned).toMatchObject({ from_agent: "claude-code", from_user_id: "ada", from_session_id: "-" });
    expect(plain).toMatchObject({ from_agent: "*" });
    expect(plain).not.toHaveProperty("from_user_id");
  });
});
