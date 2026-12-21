import { afterEach, describe, expect, it, vi } from "vitest";

// A walk the explorer asks for sends `max_hops` only when it is given, so a closure walks
// the server's closure default of 4 hops; the Follow picker reads the namespace's accepted
// relations and keeps those marked transitive.
const post = vi.hoisted(() =>
  vi.fn(async (_path: string, _body?: unknown, _signal?: AbortSignal): Promise<unknown> => ({ nodes: [] })),
);
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { transitiveRelations, traverseFacts } from "./facts";

const id = { org: "acme", namespace: "team" };
const body = (call: number) => post.mock.calls[call][1] as Record<string, unknown>;

afterEach(() => {
  vi.clearAllMocks();
});

describe("traverseFacts", () => {
  it("sends max_hops only when given, and closure with its one relation", async () => {
    await traverseFacts(id, "checkout", { relations: ["depends_on"], closure: "in" });
    await traverseFacts(id, "checkout", { max_hops: 3 });
    expect(body(0)).not.toHaveProperty("max_hops");
    expect(body(0)).toMatchObject({ seed_entity: "checkout", relations: ["depends_on"], closure: "in" });
    expect(body(1)).toMatchObject({ max_hops: 3 });
    expect(body(1)).not.toHaveProperty("closure");
  });
});

describe("transitiveRelations", () => {
  it("lists the accepted relation verbs marked transitive", async () => {
    post.mockResolvedValueOnce({
      entries: [
        { name: "depends_on", transitive: true },
        { name: "calls", transitive: false },
        { name: "part_of", transitive: true },
      ],
    });
    expect(await transitiveRelations(id)).toEqual(["depends_on", "part_of"]);
    expect(post).toHaveBeenCalledWith(
      "/v1/namespace.list_ontology",
      { org: "acme", namespace: "team", kind: "relation_verb", status: "accepted" },
      undefined,
    );
  });
});
