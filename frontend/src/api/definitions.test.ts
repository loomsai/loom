import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  allowBoth,
  confirmDisagreement,
  declareAppliesTo,
  listDefinitionDisputes,
  listDefinitions,
  NotADefinition,
} from "./definitions";

// What a definition applies to is written into its stored value: read with memory.get, the
// `applies_to` key replaced, and written back with memory.set under the hash the claim was
// read with, so the server refuses a definition edited in between. memory.set builds the
// whole new version from its input, so the row's other fields go back with the value.

const ID = { org: "acme", namespace: "team" };
const CLAIM = { memory_key: "definition/active-user", content_sha256: "a".repeat(64) };
/** The fields of the row that the write sends back as it read them. */
const KEPT = {
  memory_type: "definition",
  tags: ["metrics"],
  entities: ["active user"],
  confidence: 0.7,
  sensitivity: "low",
  source_trace: "curated_doc://glossary",
  source_resource_id: "doc-7",
  source_class: "imported",
  valid_at: "2000-01-01T00:00:00Z",
  valid_to: "2000-12-31T00:00:00Z",
  char_limit: 4000,
};
const STORED = {
  found: true,
  value: {
    term: "Active user",
    body: "Signed in during the last 30 days.",
    applies_to: { team: "Growth", region: "EU" },
  },
  ...KEPT,
  version: 3,
  pinned: false,
  created_at: "2000-01-01T00:00:00Z",
  content_sha256: "c".repeat(64),
};

/** Answers memory.get with `stored` and memory.set with a new version; returns the calls as
 *  [op, body], each body without the client's own `consumer` label. */
function serve(stored: Record<string, unknown>) {
  const calls: Array<[string, Record<string, unknown>]> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      const op = String(url).split("/v1/")[1];
      const { consumer: _, ...body } = JSON.parse(String(init.body));
      calls.push([op, body]);
      return new Response(JSON.stringify(op === "memory.get" ? stored : { version: 2, pinned: false }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }),
  );
  return calls;
}

beforeEach(() => vi.unstubAllGlobals());
afterEach(() => vi.unstubAllGlobals());

describe("listDefinitionDisputes", () => {
  // Fails when a read with no name sends the field: a server refuses an empty term.
  it("sends term only when set", async () => {
    const calls = serve({});
    await listDefinitionDisputes(ID);
    await listDefinitionDisputes(ID, { term: null });
    await listDefinitionDisputes(ID, { term: "" });
    await listDefinitionDisputes(ID, { term: "active user" });
    const op = "memory.definitions.disputes";
    expect(calls).toEqual([
      [op, ID],
      [op, ID],
      [op, ID],
      [op, { ...ID, term: "active user" }],
    ]);
  });
});

describe("listDefinitions", () => {
  // Fails when a read of today sends the field, or a read at a time leaves it out: a
  // server then answers today's list for the time asked.
  it("listDefinitions sends known_as_of only when a time is chosen", async () => {
    const calls = serve({});
    const then = "2030-01-31T09:00:00Z";
    await listDefinitions(ID, { known_as_of: then });
    await listDefinitions(ID, { known_as_of: null });
    await listDefinitions(ID, { known_as_of: "" });
    await listDefinitions(ID);
    const op = "memory.definitions.list";
    expect(calls).toEqual([
      [op, { ...ID, known_as_of: then }],
      [op, ID],
      [op, ID],
      [op, ID],
    ]);
  });
});

describe("declareAppliesTo", () => {
  it("replaces applies_to in the stored value and writes it back under the claim's hash", async () => {
    const calls = serve(STORED);
    await declareAppliesTo(ID, CLAIM, { team: "Finance", product: "" });
    expect(calls.map(([op]) => op)).toEqual(["memory.get", "memory.set"]);
    // The namespace-wide row: agent `-`, and no user or session.
    expect(calls[0][1]).toEqual({ ...ID, agent: "-", memory_key: CLAIM.memory_key });
    expect(calls[1][1]).toEqual({
      ...ID,
      agent: "-",
      memory_key: CLAIM.memory_key,
      // The other fields stay; the scope is the one declared, with no key left from before.
      value: { term: "Active user", body: "Signed in during the last 30 days.", applies_to: { team: "Finance" } },
      // A field the body leaves out is reset on the new version: a definition would lose
      // its end date, its entities, its label and where it came from.
      ...KEPT,
      // The claim's hash, not the one the read just answered.
      if_match_sha256: CLAIM.content_sha256,
    });
  });

  it("leaves out a class the server decides, a copy rule's mark and an end date the row does not have", async () => {
    const calls = serve({
      ...STORED,
      // memory.set refuses both from a caller: the class of a row a person wrote is the
      // server's to set, and the mark says the rule's run wrote the text, which an edited
      // value no longer is.
      source_class: "asserted",
      source_trace: "copy_rule:glossary@3",
      valid_to: null,
    });
    await declareAppliesTo(ID, CLAIM, { team: "Finance" });
    const left = ["source_class", "source_trace", "valid_to"];
    expect(calls[1][1]).toEqual({
      ...ID,
      agent: "-",
      memory_key: CLAIM.memory_key,
      value: { term: "Active user", body: "Signed in during the last 30 days.", applies_to: { team: "Finance" } },
      // The rest goes back as read.
      ...Object.fromEntries(Object.entries(KEPT).filter(([field]) => !left.includes(field))),
      if_match_sha256: CLAIM.content_sha256,
    });
  });

  it("removes applies_to when neither name is given", async () => {
    const calls = serve(STORED);
    await declareAppliesTo(ID, CLAIM, { team: "", product: "" });
    expect(calls[1][1].value).toEqual({ term: "Active user", body: "Signed in during the last 30 days." });
  });

  it("writes the period and the reason into applies_to and drops an empty one", async () => {
    const calls = serve(STORED);
    await declareAppliesTo(ID, CLAIM, {
      team: "",
      product: "Cloud",
      effective_from: "2024-01-01",
      effective_to: "",
      note: "Replaced by the 90-day window.",
    });
    expect(calls[1][1].value).toEqual({
      term: "Active user",
      body: "Signed in during the last 30 days.",
      applies_to: { product: "Cloud", effective_from: "2024-01-01", note: "Replaced by the 90-day window." },
    });
    expect(calls[1][1].if_match_sha256).toBe(CLAIM.content_sha256);
    // Every entry empty: no scope is left on the definition.
    const none = serve(STORED);
    await declareAppliesTo(ID, CLAIM, { team: "", product: "", effective_from: "", effective_to: "", note: "" });
    expect(none[1][1].value).toEqual({ term: "Active user", body: "Signed in during the last 30 days." });
  });

  it.each([
    ["a text", { ...STORED, value: "Active user: signed in." }],
    ["a list", { ...STORED, value: ["Active user"] }],
    ["gone", { found: false, value: null, memory_type: null }],
  ])("writes nothing when the stored value is %s", async (_, stored) => {
    const calls = serve(stored);
    await expect(declareAppliesTo(ID, CLAIM, { team: "Finance" })).rejects.toBeInstanceOf(NotADefinition);
    expect(calls.map(([op]) => op)).toEqual(["memory.get"]);
  });
});

describe("a decision about two definitions", () => {
  const FIRST = { memory_id: "id-a", content_sha256: "a".repeat(64) };
  const SECOND = { memory_id: "id-b", content_sha256: "b".repeat(64) };
  const sent = (decision: string) => [
    [
      "conflicts.resolve",
      {
        ...ID,
        memory_id: "id-a",
        peer_id: "id-b",
        decision,
        reason: "Two teams count different windows",
        approved_sha256: FIRST.content_sha256,
        peer_approved_sha256: SECOND.content_sha256,
      },
    ],
  ];
  function answer(resolved: boolean) {
    const calls: Array<[string, Record<string, unknown>]> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        const { consumer: _, ...body } = JSON.parse(String(init.body));
        calls.push([String(url).split("/v1/")[1], body]);
        return Response.json({ resolved });
      }),
    );
    return calls;
  }

  it("sends decision confirm with both hashes, and answers whether it was recorded", async () => {
    const calls = answer(true);
    expect(await confirmDisagreement(ID, FIRST, SECOND, "Two teams count different windows")).toBe(true);
    expect(calls).toEqual(sent("confirm"));
    const refused = answer(false);
    expect(await confirmDisagreement(ID, FIRST, SECOND, "Two teams count different windows")).toBe(false);
    expect(refused).toEqual(sent("confirm"));
  });

  it("sends decision allow for two definitions that both apply", async () => {
    const calls = answer(true);
    expect(await allowBoth(ID, FIRST, SECOND, "Two teams count different windows")).toBe(true);
    expect(calls).toEqual(sent("allow"));
  });
});
