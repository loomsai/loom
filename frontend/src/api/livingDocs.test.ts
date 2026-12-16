import { afterEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn());
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { documentDerivedInto, staleHistory } from "./livingDocs";

const id = { org: "acme", namespace: "team" };
const ANSWER = {
  listed: [{ stale_history: [], stale_history_more: true, derived_into: [], derived_into_more: false }],
};

afterEach(() => vi.clearAllMocks());

describe("a document's inspect read", () => {
  it("is one call for the panels that open together, and a new one once it answered", async () => {
    post.mockResolvedValue(ANSWER);
    const [history, into] = await Promise.all([staleHistory(id, "a.md"), documentDerivedInto(id, "a.md")]);
    expect(history).toEqual({ marks: [], more: true });
    expect(into).toEqual({ pages: [], more: false });
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith("/v1/knowledge.inspect", { org: "acme", namespace: "team", source_uri: "a.md" });
    await Promise.all([staleHistory(id, "a.md"), staleHistory(id, "b.md")]);
    expect(post).toHaveBeenCalledTimes(3);
  });

  it("fails every caller of a failed read, and the next read asks again", async () => {
    post.mockRejectedValueOnce(new Error("down")).mockResolvedValue({ listed: [] });
    const reads = await Promise.allSettled([staleHistory(id, "a.md"), documentDerivedInto(id, "a.md")]);
    expect(reads.map((r) => r.status === "rejected" && String(r.reason))).toEqual(["Error: down", "Error: down"]);
    await expect(staleHistory(id, "a.md")).resolves.toBeNull();
    expect(post).toHaveBeenCalledTimes(2);
  });
});
