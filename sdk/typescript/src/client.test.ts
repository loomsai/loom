import { describe, expect, it, vi } from "vitest";
import { Agent, Datapack, SENTINEL } from "./agent.js";
import { LoomClient } from "./client.js";
import { OP_BY_NAME, OPS } from "./generated/ops.js";
import { Transport } from "./transport.js";

function client() {
  const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
  const fetch = async (url: string, init: RequestInit) => {
    calls.push({ url, body: JSON.parse(init.body as string) });
    return new Response(JSON.stringify({ results: [], ok: true }), { status: 200 });
  };
  const c = new LoomClient(new Transport({ baseUrl: "http://x", fetch }));
  return { c, calls };
}

describe("generated table", () => {
  it("covers every op with a unique name, a group and a camelCase method", () => {
    expect(OPS.length).toBeGreaterThan(200);
    expect(new Set(OPS.map((o) => o.name)).size).toBe(OPS.length);
    for (const o of OPS) {
      expect(o.name.startsWith(`${o.group}.`)).toBe(true);
      expect(o.method).toMatch(/^[a-z][A-Za-z0-9]*$/);
    }
    expect(OP_BY_NAME["memory.search"].idempotent).toBe(true);
    expect(OP_BY_NAME["memory.set_from_messages"].idempotent).toBe(false);
    expect(OP_BY_NAME["memory.bulk_set"].method).toBe("bulkSet");
  });
});

describe("LoomClient", () => {
  it.each([
    [{}, "loom login --profile staging"],
    [{ baseUrl: "https://loom.staging.example" }, "loom login --server https://loom.staging.example --profile staging"],
  ])("built on a profile that holds no session with %j, names the whole sign-in", (given, named) => {
    // The home of this file holds no stored session.
    expect(() => new LoomClient({ profile: "staging", ...given })).toThrow(
      `not signed in (profile 'staging'); run \`${named}\``,
    );
  });

  it("routes call() and the group accessors to the dotted op path", async () => {
    const { c, calls } = client();
    await c.call("memory.search", { org: "o", namespace: "n", query: "q" });
    await c.memory.search({ org: "o", namespace: "n", query: "q2" });
    await c.knowledge.bulkAdd({ org: "o", namespace: "n", entries: [{ content: "x", source_uri: "u" }] });
    expect(calls.map((x) => x.url)).toEqual([
      "http://x/v1/memory.search",
      "http://x/v1/memory.search",
      "http://x/v1/knowledge.bulk_add",
    ]);
    expect(calls[1].body.query).toBe("q2");
  });

  it("passes a read's version_text to memory.delete_version exactly", async () => {
    // A nanosecond version is above 2^53: JSON.parse rounds the number, the string is exact.
    const exact = "1792436295126090001";
    const sent: Array<Record<string, unknown>> = [];
    const fetch = async (url: string, init: RequestInit) => {
      sent.push(JSON.parse(init.body as string));
      const body = url.endsWith("/memory.get")
        ? `{"found":true,"memory_key":"k","version":${exact},"version_text":"${exact}"}`
        : `{"tombstoned":true,"version":1}`;
      return new Response(body, { status: 200 });
    };
    const c = new LoomClient(new Transport({ baseUrl: "http://x", fetch }));
    const ident = { org: "o", namespace: "n", agent: "a", memory_key: "k" };
    const got = await c.call("memory.get", ident);
    expect(String(got.version)).not.toBe(exact);
    await c.call("memory.delete_version", { ...ident, version: got.version_text ?? "" });
    expect(sent[1].version).toBe(exact);
  });

  it("files and reads a report on a memory version above 2^53 exactly", async () => {
    const exact = "1800000000000000001";
    const sent: Array<Record<string, unknown>> = [];
    let stored = "";
    const fetch = async (url: string, init: RequestInit) => {
      // Keep the version as text, as the server keeps it as an integer.
      const raw = init.body as string;
      sent.push(JSON.parse(raw));
      let body = `{"found":true,"memory_key":"k","version":${exact},"version_text":"${exact}"}`;
      if (url.endsWith("/knowledge.reports.submit")) {
        stored = /"target_version":"?(\d+)"?/.exec(raw)?.[1] ?? "";
        body = `{"report_id":"r1","state":"open","version":1}`;
      } else if (url.endsWith("/knowledge.reports.get")) {
        const changed = stored !== exact;
        body = `{"found":true,"report":{"report_id":"r1","version":1,"kind":"outdated","state":"open","target_kind":"memory","target_key":"k","target_version":${stored},"target_version_text":"${stored}","target_changed":${changed},"reporter":"u","created_at":"2026-01-01T00:00:00Z","updated_at":"2026-01-01T00:00:00Z","problem":"p"}}`;
      }
      return new Response(body, { status: 200 });
    };
    const c = new LoomClient(new Transport({ baseUrl: "http://x", fetch }));
    const scope = { org: "o", namespace: "n" };
    const got = await c.call("memory.get", { ...scope, agent: "a", memory_key: "k" });
    // The number the client parsed is already rounded; the text is exact.
    expect(String(got.version)).not.toBe(exact);
    await c.call("knowledge.reports.submit", {
      ...scope,
      agent: "a",
      kind: "outdated",
      target_kind: "memory",
      target_key: "k",
      target_version: got.version_text ?? "",
      problem: "p",
    });
    expect(sent[1].target_version).toBe(exact);
    const read = await c.call("knowledge.reports.get", { ...scope, report_id: "r1" });
    expect(read.report?.target_version_text).toBe(exact);
    expect(read.report?.target_changed).toBe(false);
  });

  it("keeps a category register answer without written apart from a checked write", async () => {
    // A server that does not check `if_match_sha256` answers without `written`.
    const answers = [
      '{"category_id":"c","embedded":true,"ignored_args":["if_match_sha256"]}',
      '{"category_id":"c","embedded":true,"written":true}',
    ];
    const fetch = async () => new Response(answers.shift(), { status: 200 });
    const c = new LoomClient(new Transport({ baseUrl: "http://x", fetch }));
    const input = { org: "o", namespace: "n", name: "billing", if_match_sha256: "absent" };
    const unchecked = await c.call("namespace.register_category", input);
    const checked = await c.call("namespace.register_category", input);
    expect(unchecked.written).toBeUndefined();
    expect(checked.written).toBe(true);
  });

  it("exposes every generated group as a property", () => {
    const { c } = client();
    for (const g of new Set(OPS.map((o) => o.group))) {
      expect(typeof (c as unknown as Record<string, unknown>)[g]).toBe("object");
    }
  });

  it("defaults the base URL to LOOM_BASE_URL, else localhost", () => {
    vi.stubEnv("LOOM_BASE_URL", "");
    expect(new LoomClient({ baseUrl: "" }).transport.baseUrl).toBe("http://localhost:7777");
    expect(new LoomClient().transport.baseUrl).toBe("http://localhost:7777");
    vi.stubEnv("LOOM_BASE_URL", " http://env.test/ ");
    expect(new LoomClient({}).transport.baseUrl).toBe("http://env.test");
    vi.unstubAllEnvs();
  });
});

describe("Agent / Datapack", () => {
  it("stamps the identity tuple with sentinels and lets the body win", async () => {
    const { c, calls } = client();
    const bot = new Datapack("acme", "support", c).agent("assistant");
    await bot.recall("seat", { userId: "u1" });
    expect(calls[0].body).toMatchObject({
      org: "acme",
      namespace: "support",
      agent: "*",
      user_id: "u1",
      session_id: SENTINEL,
      run_id: SENTINEL,
      query: "seat",
    });
    await bot.remember("k", "v", { sessionId: "s9", agentId: "orchestrated", tags: ["t"] });
    expect(calls[1].url).toBe("http://x/v1/memory.set");
    expect(calls[1].body).toMatchObject({
      agent: "orchestrated",
      session_id: "s9",
      memory_key: "k",
      value: "v",
      tags: ["t"],
    });
    await bot.ask("why?", { userId: "u1", top_k: 3 } as never);
    expect(calls[2].url).toBe("http://x/v1/memory.ask");
    expect(calls[2].body).toMatchObject({ query: "why?", top_k: 3, user_id: "u1", agent: "*" });
    await bot.ingest([{ role: "user", content: "hi" }] as never, { sessionId: "s1" });
    expect(calls[3].url).toBe("http://x/v1/memory.set_from_messages");
    await bot.outcome("k", "used" as never);
    expect(calls[4].url).toBe("http://x/v1/memory.outcome");
    await bot.contextPack({ token_budget: 800 } as never, { sessionId: "s1" });
    expect(calls[5].body).toMatchObject({ token_budget: 800, session_id: "s1" });
    await bot.recall("seat", { agentId: "assistant" });
    expect(calls[6].body).toMatchObject({ agent: "assistant" });
  });

  it("an Agent built from options owns its client", () => {
    const a = new Agent("o", "n", "a", { baseUrl: "http://x", fetch: async () => new Response("{}") });
    expect(a.client).toBeInstanceOf(LoomClient);
    expect(a.identity()).toEqual({ org: "o", namespace: "n", agent: "a", user_id: "-", session_id: "-", run_id: "-" });
  });
});

describe("author filter", () => {
  it("a generic call reads every agent's rows where the op's agent defaults to them", async () => {
    // memory.search reads `agent` as an author filter: the Agent's own name there would
    // answer only the rows it wrote, while recall() and the server's default read them all.
    const bodies: Array<Record<string, unknown>> = [];
    const fetch = async (_url: string, init: RequestInit) => {
      bodies.push(JSON.parse(init.body as string));
      return new Response(JSON.stringify({ results: [] }), { status: 200 });
    };
    const bot = new Agent("o", "n", "reader-bot", { baseUrl: "http://x", fetch });
    await bot.call("memory.search", { query: "q" });
    await bot.call("memory.search", { query: "q" }, { agentId: "writer-bot" });
    await bot.call("memory.search", { query: "q", agent: "writer-bot" } as never);
    await bot.call("memory.set", { memory_key: "k", value: "v" });
    await bot.recall("q");
    // A write addressed by key stays on this Agent's row.
    await bot.outcome("k", "positive");
    expect(bodies.map((body) => body.agent)).toEqual([
      "*",
      "writer-bot",
      "writer-bot",
      "reader-bot",
      "*",
      "reader-bot",
    ]);
    const marked = OPS.filter((op) => op.everyAgent).map((op) => op.name);
    expect(marked).toEqual(expect.arrayContaining(["memory.search", "memory.ask"]));
    expect(marked).not.toContain("memory.outcome");
  });
});

describe("run label", () => {
  const RUN_HEADER = "X-Loom-Run-Id";
  function bot() {
    const calls: Array<{ op: string; body: Record<string, unknown>; headers: Record<string, string> }> = [];
    const fetch = async (url: string, init: RequestInit) => {
      calls.push({
        op: url.slice(url.lastIndexOf("/") + 1),
        body: JSON.parse(init.body as string),
        headers: init.headers as Record<string, string>,
      });
      return new Response(JSON.stringify({ results: [] }), { status: 200 });
    };
    return { agent: new Agent("o", "n", "a", { baseUrl: "http://x", fetch }), calls };
  }

  it("a call that carries a run to an op with no run_id field sends the header", async () => {
    // memory.promote declares no run_id: the server drops the body's and reads the run from
    // the header alone, so without it the call's ledger row names no run.
    const { agent, calls } = bot();
    await agent.call("memory.promote", { memory_key: "k" }, { runId: "r1" });
    await agent.remember("k", "v", { runId: "r1" });
    expect(calls[0].op).toBe("memory.promote");
    expect(calls[0].headers[RUN_HEADER]).toBe("r1");
    // A write keeps its body run_id (the row's provenance) and gains the label.
    expect(calls[1].body.run_id).toBe("r1");
    expect(calls[1].headers[RUN_HEADER]).toBe("r1");
    // A session and the model's tools carry their scope's run on every call they make.
    await agent.session("t", { runId: "r2", flushEvery: 0 }).resume();
    const tools = agent.tools(
      { runId: "r2", userId: "u1" },
      { only: ["loom_update", "loom_code_lookup"], codeNamespace: "code-repo" },
    );
    await tools.execute("loom_update", { memory_key: "k", value: "v" });
    // A code op declares no run_id either: the header alone names the run of a code lookup.
    await tools.execute("loom_code_lookup", { kind: "symbol", target: "pkg.fn" });
    expect(calls.slice(2).map((call) => call.op)).toEqual(expect.arrayContaining(["memory.update", "code.symbol"]));
    for (const call of calls.slice(2)) expect(call.headers[RUN_HEADER]).toBe("r2");
  });

  it("a run id that is not a header value labels nothing and the call still goes out", async () => {
    // fetch throws on a header value with a control or non-Latin-1 character: without the
    // check a write that carries such a run in its body would fail for its label.
    const { agent, calls } = bot();
    await agent.remember("k", "v", { runId: "rün\n1" });
    expect(calls[0].body.run_id).toBe("rün\n1");
    expect(RUN_HEADER in calls[0].headers).toBe(false);
  });

  it("a call outside a run sends no header", async () => {
    const { agent, calls } = bot();
    await agent.call("memory.promote", { memory_key: "k" });
    await agent.recall("q");
    await agent.call("memory.promote", { memory_key: "k" }, { runId: "-" });
    await agent.call("memory.promote", { memory_key: "k" }, {}, { runId: " " });
    expect(calls).toHaveLength(4);
    for (const call of calls) expect(RUN_HEADER in call.headers).toBe(false);
  });

  it("a read labelled through the call option sends the header and no body run_id", async () => {
    // A body run_id on a read filters it to the run's own rows; the option only labels.
    const { agent, calls } = bot();
    await agent.call("memory.search", { query: "q" }, {}, { runId: "r1" });
    await agent.client.call("memory.search", { org: "o", namespace: "n", query: "q" }, { runId: "r1" });
    expect(calls[0].body.run_id).toBe(SENTINEL);
    expect("run_id" in calls[1].body).toBe(false);
    for (const call of calls) expect(call.headers[RUN_HEADER]).toBe("r1");
    // A read the caller scopes to a run keeps that filter, and is labelled with it.
    await agent.recall("q", { runId: "r3" });
    expect(calls[2].body.run_id).toBe("r3");
    expect(calls[2].headers[RUN_HEADER]).toBe("r3");
  });
});

describe("Agent consumer", () => {
  function agentWith(consumer?: string) {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    const fetch = async (url: string, init: RequestInit) => {
      calls.push({ url, body: JSON.parse(init.body as string) });
      return new Response(JSON.stringify({ results: [] }), { status: 200 });
    };
    const opts = consumer === undefined ? { baseUrl: "http://x", fetch } : { baseUrl: "http://x", fetch, consumer };
    return { a: new Agent("o", "n", "bot", opts), calls };
  }

  it("stamps the constructor consumer on every op body the agent posts", async () => {
    const { a, calls } = agentWith("support-bot");
    expect(a.consumer).toBe("support-bot");
    await a.recall("q");
    await a.remember("k", "v");
    await a.call("run.begin", { goal: "g" });
    await a.call("code.grep", { pattern: "x", consumer: "" } as never);
    expect(calls.map((c) => c.body.consumer)).toEqual(["support-bot", "support-bot", "support-bot", "support-bot"]);
    await a.call("memory.search", { query: "q", consumer: "other" } as never);
    expect(calls[4].body.consumer).toBe("other");
  });

  it("changes nothing for an agent that names no consumer", async () => {
    const { a, calls } = agentWith();
    expect(a.consumer).toBe("");
    await a.recall("q");
    expect("consumer" in calls[0].body).toBe(false);
    expect(
      new Datapack("o", "n", { baseUrl: "http://x", fetch: async () => new Response("{}") }).agent("b").consumer,
    ).toBe("");
  });
});

describe("Agent.mentor", () => {
  it("asks mentor.brief for this agent, logs up to three hints at info and returns the brief", async () => {
    const lines: string[] = [];
    const hint = (i: number) => ({ code: `c${i}`, severity: "info", text: `hint ${i}` });
    const brief = { org: "o", namespace: "n", agent: "bot", window_seconds: 60, computed_at: "", sessions: 1 };
    const bodies: Array<Record<string, unknown>> = [];
    const fetch = async (_url: string, init: RequestInit) => {
      bodies.push(JSON.parse(init.body as string));
      return new Response(JSON.stringify({ ...brief, hints: [1, 2, 3, 4].map(hint) }), { status: 200 });
    };
    const logger = { debug() {}, info: (m: string) => lines.push(m), warn() {}, error() {} };
    const bot = new Agent("o", "n", "bot", { baseUrl: "http://x", fetch, logger, logLevel: "info" });
    const out = await bot.mentor({ windowSeconds: 60 });
    expect(bodies[0]).toMatchObject({ org: "o", namespace: "n", agent: "bot", window_seconds: 60 });
    expect(out.hints?.length).toBe(4);
    expect(lines.filter((l) => l.startsWith("loom mentor"))).toEqual([
      "loom mentor (c1, info): hint 1",
      "loom mentor (c2, info): hint 2",
      "loom mentor (c3, info): hint 3",
    ]);
  });
});

describe("Agent.guide", () => {
  it("posts mentor.guide with the part and returns the text", async () => {
    const calls: Array<[string, Record<string, unknown>]> = [];
    const fetch = async (url: string, init: RequestInit) => {
      calls.push([url, JSON.parse(init.body as string)]);
      return new Response(JSON.stringify({ version: "1", part: "reference", text: "# loom" }), { status: 200 });
    };
    const bot = new Agent("o", "n", "bot", { baseUrl: "http://x", fetch });
    expect(await bot.guide("reference")).toBe("# loom");
    expect(calls[0]?.[0]).toBe("http://x/v1/mentor.guide");
    expect(calls[0]?.[1]).toMatchObject({ part: "reference" });
  });
});
