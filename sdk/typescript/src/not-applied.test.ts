import { describe, expect, it } from "vitest";
import { LoomError, NotAppliedError, OlderReplicaError } from "./errors.js";
import { OP_BY_NAME } from "./generated/ops.js";
import { checkApplied, notApplied, sentFields } from "./not-applied.js";
import { type CallResult, Transport } from "./transport.js";

// What an older replica answers: the write stored, no `outcome`, the field named.
const N1_UPSERT = { doc_id: "d", chunks_created: 1, ignored_args: ["expected_revision"] };
// What an older replica answers a bulk add: no `outcomes`, the entry field dropped unnamed.
const N1_BULK = { written: [{ source_uri: "a", doc_id: "d", chunks_created: 1 }] };
const N_UPSERT = { doc_id: "d", outcome: "published", revision: 7, written: true };
const N_BULK = { ...N1_BULK, outcomes: [{ source_uri: "a", outcome: "published", revision: 1 }] };
const GUARDED_ENTRY = { content: "x", source_uri: "a", expected_revision: 0 };

function transport(answer: unknown, headers?: Record<string, string>) {
  const fetch = async () => new Response(JSON.stringify(answer), { status: 200, headers: { "X-Request-Id": "rid-1" } });
  return new Transport({ baseUrl: "http://loom.test/", apiKey: "k", fetch, retry: { maxAttempts: 1 }, headers });
}

function result(data: unknown): CallResult<unknown> {
  return {
    data,
    status: 200,
    requestId: "rid-1",
    schemaVersion: "",
    serverTimingMs: undefined,
    rateLimit: undefined,
    attempts: 1,
  };
}

describe("an answer that did not apply a sent field", () => {
  it.each(["knowledge.add", "knowledge.upsert", "knowledge.delete", "knowledge.update_metadata"])(
    "a guarded %s an older replica stored throws OlderReplicaError",
    async (op) => {
      const err = await transport(N1_UPSERT)
        .post(op, { source_uri: "a", expected_revision: 6 })
        .catch((e: unknown) => e);
      expect(err).toBeInstanceOf(OlderReplicaError);
      expect(err).toBeInstanceOf(NotAppliedError);
      expect(err).toBeInstanceOf(LoomError);
      const raised = err as OlderReplicaError;
      expect([raised.fields, raised.field, raised.stored]).toEqual([["expected_revision"], "expected_revision", true]);
      expect([raised.code, raised.requestId, raised.op, raised.status]).toEqual([
        "GUARD_NOT_APPLIED",
        "rid-1",
        op,
        200,
      ]);
      expect([raised.category, raised.retryable]).toEqual(["dependency", false]);
      expect(raised.message).toBe(
        `${op}: stored without the expected_revision check by an older replica; read it back`,
      );
    },
  );

  it("a guarded bulk add answered without outcomes throws", async () => {
    const body = { entries: [{ content: "y", source_uri: "b" }, GUARDED_ENTRY] };
    const err = await transport(N1_BULK)
      .post("knowledge.bulk_add", body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(OlderReplicaError);
    expect((err as OlderReplicaError).fields).toEqual(["expected_revision"]);
  });

  it("an answer that names a sent field throws even with its proof", async () => {
    const err = await transport({ ...N_UPSERT, ...N1_UPSERT })
      .post("knowledge.upsert", { expected_revision: 6 })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(OlderReplicaError);
  });

  it.each([
    ["knowledge.upsert", { expected_revision: 6 }, { ...N_UPSERT, outcome: null }],
    ["knowledge.bulk_add", { entries: [GUARDED_ENTRY] }, { ...N_BULK, outcomes: null }],
  ])("an answer whose proof is null throws: %s %j", async (op, body, answer) => {
    const err = await transport(answer)
      .post(op, body)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(OlderReplicaError);
  });

  it.each([
    ["knowledge.upsert", { source_uri: "a" }, { ...N1_UPSERT, ignored_args: [] }],
    ["knowledge.upsert", { source_uri: "a", expected_revision: null }, N1_UPSERT],
    ["knowledge.bulk_add", { entries: [{ content: "y", source_uri: "b" }] }, N1_BULK],
    ["knowledge.bulk_add", { entries: [{ ...GUARDED_ENTRY, expected_revision: null }] }, N1_BULK],
    // An op the table does not list is never checked.
    ["knowledge.restore", { source_uri: "a", expected_revision: 3 }, { restored: true }],
  ])("an unguarded call on an older replica passes: %s %j", async (op, body, answer) => {
    expect(await transport(answer).post(op, body)).toEqual(answer);
  });

  it.each([
    ["knowledge.upsert", { source_uri: "a", expected_revision: 6 }, N_UPSERT],
    ["knowledge.upsert", { source_uri: "a", expected_revision: 0 }, N_UPSERT],
    ["knowledge.bulk_add", { entries: [GUARDED_ENTRY] }, N_BULK],
  ])("an answer that applied the field passes: %s %j", async (op, body, answer) => {
    expect(await transport(answer).post(op, body)).toEqual(answer);
  });

  it("a field without a proof is told by ignored_args alone, retryable on a read", () => {
    const spec = OP_BY_NAME["knowledge.list"] as { appliedFields?: Record<string, string> };
    const kept = spec.appliedFields;
    spec.appliedFields = { delimiter: "", lines: "" };
    try {
      const body = { delimiter: "/", lines: { start: 1, end: 2 } };
      let err: unknown;
      try {
        checkApplied("knowledge.list", body, result({ ignored_args: ["lines", "delimiter"] }));
      } catch (e) {
        err = e;
      }
      expect(err).toBeInstanceOf(NotAppliedError);
      expect(err).not.toBeInstanceOf(OlderReplicaError);
      const raised = err as NotAppliedError;
      expect([raised.fields, raised.stored, raised.code]).toEqual([["delimiter", "lines"], false, "NOT_APPLIED"]);
      expect([raised.category, raised.retryable]).toEqual(["dependency", true]);
      expect(raised.message).toBe(
        "knowledge.list: this server does not support delimiter, lines; it answered without them",
      );
      expect(() => checkApplied("knowledge.list", body, result({ ignored_args: [] }))).not.toThrow();
    } finally {
      spec.appliedFields = kept;
    }
  });

  it("a person filter an older server ignored throws; the applied page and an unsent field pass", async () => {
    const sent = { person_email: "ada@example.com" };
    const err = await transport({ rows: [], ignored_args: ["person_email"] })
      .post("erasure.list", sent)
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect(err).not.toBeInstanceOf(OlderReplicaError);
    const raised = err as NotAppliedError;
    expect([raised.fields, raised.stored, raised.retryable, raised.status]).toEqual([
      ["person_email"],
      false,
      true,
      200,
    ]);
    expect(raised.message).toBe("erasure.list: this server does not support person_email; it answered without it");
    expect(await transport({ rows: [] }).post("erasure.list", sent)).toEqual({ rows: [] });
    const unsent = { rows: [], ignored_args: ["person_email"] };
    expect(await transport(unsent).post("erasure.list", { status: "done" })).toEqual(unsent);
  });

  it("an audience header the answer does not echo throws, for an op whose row names audience", async () => {
    const spec = OP_BY_NAME["memory.search"] as { appliedFields?: Record<string, string> };
    const kept = spec.appliedFields;
    spec.appliedFields = { audience: "audience" };
    try {
      const header = { "x-loom-AUDIENCE": "group:g1" };
      const err = await transport({ results: [] }, header)
        .post("memory.search", { query: "q" })
        .catch((e: unknown) => e);
      expect(err).toBeInstanceOf(NotAppliedError);
      expect([(err as NotAppliedError).fields, (err as NotAppliedError).stored]).toEqual([["audience"], false]);
      const echoed = { results: [], audience: ["group:g1"] };
      expect(await transport(echoed, header).post("memory.search", { query: "q" })).toEqual(echoed);
      expect(await transport({ results: [] }).post("memory.search", { query: "q" })).toEqual({ results: [] });
    } finally {
      spec.appliedFields = kept;
    }
  });

  it("notApplied keeps the sent order", () => {
    expect(notApplied({ ignored_args: ["b", "z", "a"] }, ["a", "b", "c"])).toEqual(["a", "b"]);
    expect(notApplied({}, ["a"])).toEqual([]);
  });

  it("sentFields reads values and entries", () => {
    const checked = { expected_revision: "outcome", "entries[].expected_revision": "outcomes" };
    expect(sentFields(checked, { expected_revision: 0 })).toEqual(["expected_revision"]);
    expect(sentFields(checked, { entries: [{}, { expected_revision: 2 }] })).toEqual(["entries[].expected_revision"]);
    expect(sentFields(checked, { expected_revision: null, entries: [{ x: 1 }] })).toEqual([]);
  });
});
