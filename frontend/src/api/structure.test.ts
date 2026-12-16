import { afterEach, describe, expect, it, vi } from "vitest";

// The request bodies Settings → Structure sends, against the server's input models.
const post = vi.hoisted(() => vi.fn());
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { listOntology, listRecordSchemas, queryRecords, recordConflicts, registerOntologyTerm } from "./structure";
import type { OntologyEntry } from "./structure";

const id = { org: "acme", namespace: "team" };

afterEach(() => vi.clearAllMocks());

describe("structure client", () => {
  it("lists every ontology status in one call, pending first, without retired terms", async () => {
    post.mockResolvedValueOnce({
      entries: [
        { kind: "entity_type", name: "Customer", status: "accepted", description: "", cardinality: "" },
        { kind: "relation_verb", name: "works_at", status: "pending", description: "", cardinality: "one" },
        { kind: "entity_type", name: "Old", status: "tombstoned", description: "", cardinality: "" },
      ],
    });
    const entries = await listOntology(id);
    expect(post).toHaveBeenCalledWith("/v1/namespace.list_ontology", { ...id, status: null }, undefined);
    expect(entries.map((e) => e.name)).toEqual(["works_at", "Customer"]);
  });

  it("sends a listed entry as accepted, without the fields only the list returns", async () => {
    post.mockResolvedValueOnce({ registered: true });
    const listed = {
      kind: "relation_verb",
      name: "works_at",
      description: "employer",
      cardinality: "one",
      status: "pending",
      created_by: "agent",
      updated_at: "2000-01-01 00:00:00",
    } satisfies OntologyEntry;
    await registerOntologyTerm(id, listed);
    expect(post).toHaveBeenCalledWith("/v1/namespace.register_ontology", {
      ...id,
      kind: "relation_verb",
      name: "works_at",
      description: "employer",
      cardinality: "one",
      status: "accepted",
    });
  });

  it("lists proposed schemas and bounds the record reads", async () => {
    post.mockResolvedValue({ schemas: [], rows: [], truncated: false });
    await listRecordSchemas(id);
    await queryRecords(id, "invoice");
    await recordConflicts(id, "invoice");
    expect(post.mock.calls.map((c) => [c[0], c[1]])).toEqual([
      ["/v1/memory_schema.list", { ...id, include_proposed: true, limit: 500 }],
      ["/v1/memory.record.query", { ...id, schema_name: "invoice", limit: 100 }],
      ["/v1/memory.record.conflicts", { ...id, schema_name: "invoice", limit: 100 }],
    ]);
  });

  // Fails if a time chosen in the control is left out of the query, which then reads
  // today's records, or if a query of now sends an empty time field.
  it("sends the two times of a record query only when they are chosen", async () => {
    post.mockResolvedValue({ rows: [], truncated: false });
    await queryRecords(id, "invoice", { known_as_of: "2030-01-01T09:00:00Z", as_of: "2029-06-01" });
    await queryRecords(id, "invoice", { known_as_of: null, as_of: null });
    expect(post.mock.calls.map((c) => c[1])).toEqual([
      { ...id, schema_name: "invoice", limit: 100, known_as_of: "2030-01-01T09:00:00Z", as_of: "2029-06-01" },
      { ...id, schema_name: "invoice", limit: 100 },
    ]);
  });
});
