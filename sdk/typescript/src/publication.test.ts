/**
 * A publication writes its parts under keys derived from its id, namespace and part names,
 * then one marker that lists them; readers treat a set without its marker, or with a part at
 * another revision, as absent. A fake server behind the injected fetch stores documents, keeps
 * each answer under its `Idempotency-Key`, replays a repeated key and body with
 * `X-Idempotent-Replay: true`, and refuses a repeated key with another body with 409.
 */
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { Agent } from "./agent.js";
import { LoomClient } from "./client.js";
import { AuthError, BackendUnavailable, IdempotentConflict, LoomError } from "./errors.js";
import { OP_BY_NAME } from "./generated/ops.js";
import {
  type AddOptions,
  bodySha256,
  contentSha256,
  idempotencyKey,
  PARTS_MAX,
  type PartResult,
  PublicationError,
  type PublicationOptions,
  type PublicationSet,
  READ_CONCURRENCY,
} from "./publication.js";
import { Transport } from "./transport.js";

interface Vectors {
  keys: {
    name: string;
    kind: "part" | "marker";
    publication_id: string;
    namespace: string;
    part: string;
    key: string;
  }[];
  contents: { name: string; content: string; sha256: string }[];
  bodies: { name: string; body: Record<string, unknown>; sha256: string }[];
}

// A missing file fails the suite: both SDKs are held to this one file.
const VECTORS: Vectors = JSON.parse(
  readFileSync(new URL("../../testdata/publication_vectors.json", import.meta.url), "utf8"),
);

type Doc = Record<string, unknown> & { revision: number; doc_id: string; content: string };
type Sent = { op: string; body: Record<string, unknown>; key: string };

class FakeLoom {
  readonly docs = new Map<string, Doc>();
  readonly answers = new Map<string, { digest: string; answer: unknown }>();
  readonly sent: Sent[] = [];
  /** An address whose write answers this outcome and stores nothing. */
  readonly outcomes = new Map<string, string>();
  /** An address whose write answers 503 before storing. */
  readonly failing = new Set<string>();
  /** An address whose read answers 403. */
  readonly forbidden = new Set<string>();
  /** An address whose write waits for the promise before it answers, and a hook called when such a write arrives. */
  readonly held = new Map<string, Promise<void>>();
  arrived: () => void = () => {};

  ops(op: string): Record<string, unknown>[] {
    return this.sent.filter((s) => s.op === op).map((s) => s.body);
  }

  readonly fetch = async (url: string, init: RequestInit): Promise<Response> => {
    const op = url.split("/v1/")[1] ?? "";
    const body = JSON.parse(String(init.body)) as Record<string, unknown>;
    const key = (init.headers as Record<string, string>)["Idempotency-Key"] ?? "";
    this.sent.push({ op, body, key });
    if (op === "knowledge.get") return this.get(body);
    const uri = String(body.source_uri ?? body.memory_key ?? "");
    const held = this.held.get(uri);
    if (held) {
      this.arrived();
      await held;
    }
    if (this.failing.has(uri)) return json(503, { detail: { code: "BACKEND_UNAVAILABLE" } });
    const digest = JSON.stringify(body);
    const seen = key ? this.answers.get(`${op} ${key}`) : undefined;
    if (seen) {
      if (seen.digest !== digest) return json(409, { detail: { code: "IDEMPOTENT_CONFLICT" } });
      return json(200, seen.answer, { "X-Idempotent-Replay": "true" });
    }
    const answer = op.startsWith("knowledge.") ? this.add(body) : { version: 1 };
    if (key) this.answers.set(`${op} ${key}`, { digest, answer });
    return json(200, answer);
  };

  private add(body: Record<string, unknown>): unknown {
    const uri = String(body.source_uri);
    const id = `${body.namespace} ${uri}`;
    const outcome = this.outcomes.get(uri);
    if (outcome) return { outcome, doc_id: "", revision: null };
    const doc = this.docs.get(id);
    if (doc && doc.content === body.content)
      return { outcome: "unchanged", doc_id: doc.doc_id, revision: doc.revision };
    const revision = doc ? doc.revision + 1 : 1;
    this.docs.set(id, { ...body, content: String(body.content), doc_id: `d-${uri}`, revision });
    return { outcome: "published", doc_id: `d-${uri}`, revision };
  }

  private get(body: Record<string, unknown>): Response {
    const uri = String(body.source_uri);
    if (this.forbidden.has(uri)) return json(403, { detail: { code: "AUTH_INSUFFICIENT" } });
    const doc = this.docs.get(`${body.namespace} ${uri}`);
    if (!doc) return json(200, { found: false, source_uri: uri });
    return json(200, { found: true, source_uri: uri, revision: doc.revision, metadata: doc.metadata ?? {} });
  }

  doc(uri: string, namespace = "docs"): Doc | undefined {
    return this.docs.get(`${namespace} ${uri}`);
  }
}

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { "X-Request-Id": "r1", ...headers } });
}

function harness(fake = new FakeLoom(), fetch = fake.fetch) {
  const t = new Transport({ baseUrl: "http://x", fetch, sleep: async () => {}, retry: { maxAttempts: 1 } });
  return { fake, bot: new Agent("acme", "docs", "writer", new LoomClient(t)) };
}

async function published(bot: Agent): Promise<void> {
  const pub = bot.publication("p1");
  await pub.add("guide/a", "alpha");
  await pub.add("guide/b", "beta");
  await pub.complete();
}

async function refused(p: Promise<unknown>, text: RegExp): Promise<void> {
  const e = await p.then(
    () => undefined,
    (err: unknown) => err,
  );
  expect(e).toBeInstanceOf(LoomError);
  expect((e as LoomError).message).toMatch(text);
  expect([(e as LoomError).category, (e as LoomError).retryable]).toEqual(["input", false]);
}

describe("keys and digests", () => {
  it.each(VECTORS.keys.map((v) => [v.name, v] as const))("key %s", async (_name, v) => {
    expect(await idempotencyKey(v.kind, v.publication_id, v.namespace, v.part)).toBe(v.key);
  });
  it.each(VECTORS.contents.map((v) => [v.name, v] as const))("content %s", async (_name, v) => {
    expect(await contentSha256(v.content)).toBe(v.sha256);
  });
  it.each(VECTORS.bodies.map((v) => [v.name, v] as const))("body %s", async (_name, v) => {
    expect(await bodySha256(v.body)).toBe(v.sha256);
  });
});

describe("writing a publication", () => {
  it("sends the key, the tag once and the Agent's identity", async () => {
    const { fake, bot } = harness();
    const opts: AddOptions = { tags: ["guide", "publication:p1"], title: "A" };
    const got = await bot.publication("p1").add("guide/a", "alpha", opts);
    const [{ op, body, key }] = fake.sent as [Sent];
    expect(op).toBe("knowledge.add");
    expect(key).toMatch(/^pub:p1:[0-9a-f]{32}$/);
    expect(key).toBe(await idempotencyKey("part", "p1", "docs", "guide/a"));
    expect(body).toMatchObject({ org: "acme", namespace: "docs", agent: "writer", session_id: "-", title: "A" });
    expect(body.tags).toEqual(["guide", "publication:p1"]);
    expect(got).toEqual({
      part: "guide/a",
      op: "knowledge.add",
      sha256: await contentSha256("alpha"),
      sourceUri: "guide/a",
      docId: "d-guide/a",
      revision: 1,
      replayed: false,
    });
  });

  it("resends a part under the same key, which the server replays", async () => {
    const { fake, bot } = harness();
    const first = await bot.publication("p1").add("guide/a", "alpha", { part: "intro" });
    const again = await bot.publication("p1").add("guide/a", "alpha", { part: "intro" });
    expect(fake.sent[0]?.key).toBe(fake.sent[1]?.key);
    expect([first.replayed, again.replayed]).toEqual([false, true]);
    expect([again.docId, again.revision]).toEqual([first.docId, first.revision]);
    expect(fake.doc("guide/a")?.revision).toBe(1);
    await expect(bot.publication("p1").add("guide/a", "edited", { part: "intro" })).rejects.toBeInstanceOf(
      IdempotentConflict,
    );
  });

  it("writes the marker last with the manifest sorted by part name", async () => {
    const { fake, bot } = harness();
    const pub = bot.publication("p1");
    await pub.add("guide/b", "beta");
    await pub.write("memory.set", { memory_key: "release", value: "v3" }, { part: "a-memory" });
    await pub.add("guide/a", "alpha");
    const done: PublicationSet = await pub.complete();
    const last = fake.sent.at(-1) as Sent;
    expect(last.key).toBe(await idempotencyKey("marker", "p1", "docs", ""));
    expect(last.body).toMatchObject({
      source_uri: "publication/p1",
      title: "Publication p1",
      content: "Publication p1 is complete: 3 parts.",
      tags: ["publication:p1"],
    });
    const manifest = (last.body.metadata as { publication: Record<string, unknown> }).publication;
    expect([manifest.publication, manifest.id, manifest.namespace]).toEqual([1, "p1", "docs"]);
    expect(manifest.parts).toEqual([
      { part: "a-memory", op: "memory.set", sha256: await bodySha256({ memory_key: "release", value: "v3" }) },
      {
        part: "guide/a",
        op: "knowledge.add",
        sha256: await contentSha256("alpha"),
        source_uri: "guide/a",
        doc_id: "d-guide/a",
        revision: 1,
      },
      {
        part: "guide/b",
        op: "knowledge.add",
        sha256: await contentSha256("beta"),
        source_uri: "guide/b",
        doc_id: "d-guide/b",
        revision: 1,
      },
    ]);
    expect(done.parts.map((p) => p.part)).toEqual(["a-memory", "guide/a", "guide/b"]);
    expect([done.markerUri, done.revision, done.replayed]).toEqual(["publication/p1", 1, false]);
    expect(await pub.complete()).toBe(done);
    expect(fake.ops("knowledge.add").length).toBe(3);
  });

  it("writes the parts and the marker to the namespace and address it is given", async () => {
    const { fake, bot } = harness();
    const opts: PublicationOptions = { namespace: "shared", markerUri: "sets/p1" };
    const pub = bot.publication("p1", opts);
    await pub.add("guide/a", "alpha");
    const done = await pub.complete();
    expect(fake.sent.map((s) => s.body.namespace)).toEqual(["shared", "shared"]);
    expect(fake.sent.at(-1)?.key).toBe(await idempotencyKey("marker", "p1", "shared", ""));
    expect([done.publicationId, done.namespace, done.markerUri, done.revision]).toEqual(["p1", "shared", "sets/p1", 1]);
    expect([fake.doc("sets/p1", "shared")?.revision, fake.doc("sets/p1")]).toEqual([1, undefined]);
    const got = await bot.publication("p1", opts).read();
    expect(got?.parts.map((p) => p.part)).toEqual(["guide/a"]);
    expect(await bot.publication("p1").read()).toBeNull();
  });

  it("refuses misuse before anything is sent", async () => {
    const { fake, bot } = harness();
    expect(() => bot.publication("A b")).toThrow(/publicationId/);
    const pub = bot.publication("p1");
    await refused(pub.complete(), /after its parts/);
    await refused(pub.write("knowledge.search", { query: "q" }, { part: "read" }), /idempotent write op/);
    await refused(pub.write("assistant.ask", { question: "q" }, { part: "ask" }), /idempotent write op/);
    // Idempotent and not read-only, but the server keeps no answer of a keyed call, so a
    // resend of the part would run again instead of replaying.
    for (const op of ["org.create", "knowledge.source.worker_resources"] as const) {
      expect(OP_BY_NAME[op]).toMatchObject({ idempotent: true, readOnly: false, replays: false });
      await refused(pub.write(op, { name: "n" }, { part: op }), /the server replays/);
    }
    await refused(pub.add("guide/a", "alpha", { part: "" }), /1 to 512/);
    await refused(pub.add("guide/a", "alpha", { part: "\u{1D11E}".repeat(513) }), /1 to 512/);
    expect(fake.sent).toEqual([]);
    for (let i = 0; i < PARTS_MAX; i++)
      await pub.write("memory.set", { memory_key: `k${i}`, value: i }, { part: `k${i}` });
    const sent = fake.sent.length;
    await refused(pub.write("memory.set", { memory_key: "k", value: 0 }, { part: "one-more" }), /at most 256/);
    await pub.write("memory.set", { memory_key: "k0", value: 0 }, { part: "k0" });
    await pub.complete();
    await refused(pub.add("guide/z", "zeta"), /new id/);
    expect(fake.sent.length).toBe(sent + 2);
    // A name is counted in code points, as the Python SDK counts it.
    const astral = "\u{1D11E}".repeat(512);
    expect((await bot.publication("p2").add("guide/y", "psi", { part: astral })).part).toBe(astral);
  });

  it("refuses to complete while a part is in flight", async () => {
    const { fake, bot } = harness();
    let release: () => void = () => {};
    fake.held.set(
      "guide/a",
      new Promise((r) => {
        release = r;
      }),
    );
    const arrived = new Promise<void>((r) => {
      fake.arrived = r;
    });
    const pub = bot.publication("p1");
    const writing = pub.add("guide/a", "alpha");
    await arrived;
    await refused(pub.complete(), /in flight/);
    release();
    await writing;
    expect((await pub.complete()).parts.map((p) => p.part)).toEqual(["guide/a"]);
  });

  it("refuses to complete while a part started in the same tick is still being keyed", async () => {
    const { fake, bot } = harness();
    const pub = bot.publication("p1");
    await pub.add("guide/a", "alpha");
    const writing = pub.add("guide/b", "beta");
    await refused(pub.complete(), /in flight/);
    await writing;
    expect((await pub.complete()).parts.map((p) => p.part)).toEqual(["guide/a", "guide/b"]);
    const first = bot.publication("p2");
    const alone = first.add("guide/c", "gamma");
    await refused(first.complete(), /in flight/);
    await alone;
    expect(fake.ops("knowledge.add").length).toBe(4);
  });

  it("refuses a write started while the marker is being keyed", async () => {
    const { fake, bot } = harness();
    const pub = bot.publication("p1");
    await pub.add("guide/a", "alpha");
    const sealing = pub.complete();
    await refused(pub.add("guide/b", "beta"), /new id/);
    expect((await sealing).parts.map((p) => p.part)).toEqual(["guide/a"]);
    expect(fake.ops("knowledge.add").map((b) => b.source_uri)).toEqual(["guide/a", "publication/p1"]);
  });

  it("refuses a second part, or the marker, at one address", async () => {
    const { fake, bot } = harness();
    const pub = bot.publication("p1");
    await pub.add("guide/a", "alpha", { part: "intro" });
    await pub.add("guide/a", "alpha", { part: "intro" });
    await refused(pub.add("guide/a", "alpha, again", { part: "setup" }), /another part/);
    await refused(
      pub.write("knowledge.upsert", { source_uri: "guide/a", content: "alpha" }, { part: "other" }),
      /another part/,
    );
    await refused(pub.add("publication/p1", "beta"), /marker address/);
    expect(fake.sent.length).toBe(2);
    expect((await pub.complete()).parts.map((p) => p.part)).toEqual(["intro"]);
    const elsewhere = bot.publication("p2", { markerUri: "sets/p2" });
    expect((await elsewhere.add("publication/p2", "beta")).revision).toBe(1);
  });

  it("refuses to complete after a part threw, until the part is written again", async () => {
    const { fake, bot } = harness();
    fake.failing.add("guide/b");
    const pub = bot.publication("p1");
    await pub.add("guide/a", "alpha");
    await expect(pub.add("guide/b", "beta")).rejects.toBeInstanceOf(BackendUnavailable);
    const e = await pub.complete().catch((err: unknown) => err);
    expect(e).toBeInstanceOf(PublicationError);
    expect([(e as PublicationError).part, (e as PublicationError).outcome]).toEqual(["guide/b", "failed"]);
    expect([(e as PublicationError).category, (e as PublicationError).retryable]).toEqual(["input", false]);
    fake.failing.clear();
    await pub.add("guide/b", "beta");
    expect((await pub.complete()).parts.map((p) => p.part)).toEqual(["guide/a", "guide/b"]);
  });

  it.each(["draft", "conflict"])("throws naming the outcome when a part is answered %s", async (outcome) => {
    const { fake, bot } = harness();
    fake.outcomes.set("guide/a", outcome);
    const pub = bot.publication("p1");
    const e = await pub.add("guide/a", "alpha").catch((err: unknown) => err);
    expect([(e as PublicationError).part, (e as PublicationError).outcome]).toEqual(["guide/a", outcome]);
    const sealed = await pub.complete().catch((err: unknown) => err);
    expect(sealed).toBeInstanceOf(PublicationError);
    expect([(sealed as PublicationError).part, (sealed as PublicationError).outcome]).toEqual(["guide/a", outcome]);
    expect(fake.sent.length).toBe(1);
  });
});

describe("reading a publication", () => {
  it("answers the set only while its marker and revisions hold", async () => {
    const { fake, bot } = harness();
    expect(await bot.publication("p1").read()).toBeNull();
    await published(bot);
    const got = await bot.publication("p1").read();
    expect(got?.parts.map((p: PartResult) => [p.part, p.revision])).toEqual([
      ["guide/a", 1],
      ["guide/b", 1],
    ]);
    expect(Object.keys(fake.ops("knowledge.get").at(-1) ?? {}).sort()).toEqual([
      "agent",
      "namespace",
      "org",
      "run_id",
      "session_id",
      "source_uri",
      "user_id",
    ]);
    (fake.doc("guide/b") as Doc).revision = 2;
    expect(await bot.publication("p1").read()).toBeNull();
    fake.docs.delete("docs guide/b");
    expect(await bot.publication("p1").read()).toBeNull();
  });

  it.each([
    ["another id", { id: "p9" }],
    ["version 2", { publication: 2 }],
    ["version true", { publication: true }],
    ["parts not a list", { parts: "guide/a" }],
  ])("answers null for a manifest with %s", async (_name, change) => {
    const { fake, bot } = harness();
    await published(bot);
    const marker = fake.doc("publication/p1") as Doc;
    Object.assign((marker.metadata as { publication: object }).publication, change);
    expect(await bot.publication("p1").read()).toBeNull();
  });

  it("rejects a refused marker read rather than answering absent", async () => {
    const { fake, bot } = harness();
    fake.forbidden.add("publication/p1");
    await expect(bot.publication("p1").read()).rejects.toBeInstanceOf(AuthError);
  });

  it("keeps only what a marker holds", async () => {
    const { fake, bot } = harness();
    const tags = ["publication:p1"];
    const hits: Record<string, unknown>[] = [
      { source_uri: "guide/a", tags, revision: 1 },
      { source_uri: "notes", tags: ["other"] },
      { source_uri: "odd", tags: ["publication:Bad Id"] },
    ];
    expect(await bot.publishedOnly(hits)).toEqual(hits.slice(1));
    await published(bot);
    const more = [
      { source_uri: "guide/b", tags, revision: 1 },
      { source_uri: "guide/a", tags, revision: 2 },
      { source_uri: "publication/p1", tags },
      { source_uri: "guide/a", tags },
    ];
    const kept = await bot.publishedOnly([...hits, ...more]);
    expect(kept).toEqual([hits[0], hits[1], hits[2], more[0], more[2], more[3]]);
    expect(kept[3]).toBe(more[0]);
    expect(fake.ops("knowledge.get").length).toBe(2);
  });

  it("starts no read once one read rejected", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => {
      release = r;
    });
    const fake = new FakeLoom();
    fake.forbidden.add("publication/p00");
    const { bot } = harness(fake, async (url, init) => {
      const answer = fake.fetch(url, init);
      if (!String(init.body).includes('"publication/p00"')) await gate;
      return answer;
    });
    const hits = Array.from({ length: 20 }, (_, i) => ({
      source_uri: `guide/${i}`,
      tags: [`publication:p${String(i).padStart(2, "0")}`],
    }));
    await expect(bot.publishedOnly(hits)).rejects.toBeInstanceOf(AuthError);
    release();
    await new Promise((r) => setTimeout(r, 50)); // what a read left running would send by now
    expect(fake.sent.length).toBeGreaterThanOrEqual(1);
    expect(fake.sent.length).toBeLessThanOrEqual(READ_CONCURRENCY);
  });

  it("reads one marker per namespace and id", async () => {
    const { fake, bot } = harness();
    const hits = [
      { source_uri: "a", tags: ["publication:p1", "publication:p2"] },
      { source_uri: "b", tags: ["publication:p1"], namespace: "other" },
      { source_uri: "c", tags: ["publication:p1"] },
    ];
    expect(await bot.publishedOnly(hits)).toEqual([]);
    const read = fake.ops("knowledge.get").map((b) => `${b.namespace} ${b.source_uri}`);
    expect(read.sort()).toEqual(["docs publication/p1", "docs publication/p2", "other publication/p1"]);
  });
});

describe("the call result", () => {
  it("is replayed only with the header", async () => {
    const { bot } = harness();
    const input = { org: "acme", namespace: "docs", agent: "w", memory_key: "k", value: "v" } as never;
    const first = await bot.client.callWithResponse("memory.set", input, { idempotencyKey: "k1" });
    const again = await bot.client.callWithResponse("memory.set", input, { idempotencyKey: "k1" });
    expect([first.replayed, again.replayed]).toEqual([false, true]);
  });
});
