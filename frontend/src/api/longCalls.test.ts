import { afterEach, describe, expect, it, vi } from "vitest";
import { LONG_CALL_MS } from "../api";
import { removeCodeRepoAll } from "./code";
import { deleteCollection } from "./collections";
import { moveKnowledge, restoreKnowledge } from "./knowledge";
import { reembedMemories } from "./maintenance";
import { applyMemories } from "./memory";
import { redactMemoryVersion } from "./memoryLifecycle";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const EXPIRE = {
  agent: "bot",
  target: { filter: { tags_all: ["old"] } },
  action: "expire" as const,
  expire: { ttl_seconds: 86_400 },
  reason: "old notes",
  limit: 1000,
};

// Each can run a wait for the publishers of what it removes inside the call, writes up
// to 1,000 rows one at a time, or splits a page of refused texts down to each one, which
// can outlast the 60 s default.
describe("calls that run long server-side", () => {
  it("get the long-call bound, not the 60 s default", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({})),
    );
    const timeout = vi.spyOn(AbortSignal, "timeout");
    await deleteCollection("acme", "team");
    await redactMemoryVersion("acme", "m1", "1790000000000000001", "card number");
    await restoreKnowledge({ org: "acme", namespace: "team" }, "s3://docs/a.pdf");
    await moveKnowledge({ org: "acme", namespace: "team" }, "other", ["s3://docs/a.pdf"]);
    await removeCodeRepoAll("acme", "code-w", "acme/w", ["code-w"]);
    await reembedMemories({ org: "acme", namespace: "team" });
    const { target: _filter, limit: _cap, ...stated } = EXPIRE;
    const rows = [{ memory_key: "notes/a", version: "1790000000000000001" }];
    await applyMemories({ org: "acme", namespace: "team" }, { ...stated, target: { rows }, dry_run: false });
    // The write of a reviewed delete of one writer's rows, with its idempotency key.
    await applyMemories(
      { org: "acme", namespace: "team" },
      {
        agent: "bot",
        user_id: "u1",
        session_id: "-",
        action: "delete",
        reason: "old notes",
        target: { rows },
        dry_run: false,
      },
      { idempotencyKey: "k:0" },
    );
    const bounds = timeout.mock.calls.map(([ms]) => ms);
    expect(bounds.filter((ms) => ms === LONG_CALL_MS)).toHaveLength(8);
    expect(bounds).not.toContain(60_000);
  });

  it("a bulk expire's preview writes nothing and keeps the 60 s default", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({})),
    );
    const timeout = vi.spyOn(AbortSignal, "timeout");
    await applyMemories({ org: "acme", namespace: "team" }, { ...EXPIRE, dry_run: true });
    expect(timeout.mock.calls.map(([ms]) => ms)).toEqual([60_000]);
  });
});
