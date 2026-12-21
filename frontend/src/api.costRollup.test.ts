import { afterEach, describe, expect, it, vi } from "vitest";
import { listCostRollup } from "./api";
import { isRecord } from "./lib/guards";

// The Usage page renders no cache savings, so its cost.summary call says so — otherwise
// the server's cache statement scans the window's args map for a figure nobody reads.
describe("listCostRollup", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("asks for no cache figures unless told to", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        bodies.push(JSON.parse(String(init?.body)));
        return new Response(JSON.stringify({ rows: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    await listCostRollup({ org: "o", namespace: "n" }, { days: 7 });
    await listCostRollup({ org: "o", namespace: "n" }, { days: 7, includeCache: true });
    const [first, second] = bodies.map((b) => (isRecord(b) ? b : {}));
    expect(first.include_cache).toBe(false);
    expect(first.namespace).toBe("n");
    expect(first.group_by).toEqual(["day", "agent", "operation"]);
    expect(second.include_cache).toBe(true);
  });

  it("asks for a turn breakdown across namespaces and hands back the values the server lists", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        bodies.push(JSON.parse(String(init?.body)));
        return new Response(JSON.stringify({ rows: [], total_ops: 0, group_by_values: ["operation", "prompt_id"] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    const out = await listCostRollup({ org: "o", namespace: "n" }, { days: 7, groupBy: ["prompt_id"], orgWide: true });
    const [body] = bodies.map((b) => (isRecord(b) ? b : {}));
    expect(body.group_by).toEqual(["prompt_id"]);
    expect("namespace" in body).toBe(false);
    expect(out.group_by_values).toEqual(["operation", "prompt_id"]);
  });
});
