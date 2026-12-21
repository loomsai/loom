import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../lib/errors";
import { readDecision } from "./decisions";

const SCOPE = { org: "acme", namespace: "team" };
const DECISION = {
  memory_key: "decision:redis",
  scenario: "Session cache",
  outcome: "Drop the Redis session cache",
  reasoning: "One cache is enough",
  decision_maker: "",
  made_at: "2026-12-01T10:00:00Z",
};
// memory.chain's answer for a key with no row the caller can read, and an older replica's
// answer for an op it does not serve.
const MISSING = () => Response.json({ detail: { code: "NOT_FOUND", message: "no live row" } }, { status: 404 });
const NOT_SERVED = () => Response.json({ detail: "Not Found" }, { status: 404 });

/** `answers` in turn, and the op and body of each call, without the `consumer` every
 *  dashboard call names. */
function wire(...answers: Array<() => Response>) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => {
    const next = answers.shift();
    if (!next) throw new Error("no answer left");
    return next();
  });
  vi.stubGlobal("fetch", fetchMock);
  return () =>
    fetchMock.mock.calls.map(([url, init]) => {
      const { consumer: _every, ...body } = JSON.parse(String(init?.body));
      return [url.split("/v1/")[1], body];
    });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("readDecision", () => {
  // Fails when the read goes to another op or another depth, or reads the record from
  // anywhere but the chain's seed.
  it("posts memory.chain with depth 1 and reads seed_decision", async () => {
    const sent = wire(() => Response.json({ seed: "decision:redis", seed_decision: DECISION, nodes: [], edges: [] }));
    expect(await readDecision(SCOPE, "decision:redis")).toEqual(DECISION);
    expect(sent()).toEqual([["memory.chain", { ...SCOPE, memory_key: "decision:redis", direction: "why", depth: 1 }]]);
  });

  it("a key that holds no decision gives null", async () => {
    wire(() => Response.json({ seed: "fact:a", seed_decision: null, nodes: [], edges: [] }));
    expect(await readDecision(SCOPE, "fact:a")).toBeNull();
  });

  // An unreadable key answers as a missing one: neither is an error.
  it("a 404 gives null", async () => {
    const sent = wire(MISSING);
    expect(await readDecision(SCOPE, "decision:hidden")).toBeNull();
    expect(sent()).toHaveLength(1);
  });

  // A replica a release behind answers a bare 404: a second send may reach one of this release.
  it("an op the replica does not serve is sent once more", async () => {
    const sent = wire(NOT_SERVED, () =>
      Response.json({ seed: "decision:redis", seed_decision: DECISION, nodes: [], edges: [] }),
    );
    expect(await readDecision(SCOPE, "decision:redis")).toEqual(DECISION);
    expect(sent()).toHaveLength(2);
  });

  // The second send reaches this release for a key with no served row: a missing decision.
  it("a bare 404 then NOT_FOUND gives null", async () => {
    const sent = wire(NOT_SERVED, MISSING);
    expect(await readDecision(SCOPE, "decision:gone")).toBeNull();
    expect(sent()).toHaveLength(2);
  });

  // Only the bare 404 an older replica answers is sent again: a coded refusal is the server's.
  it("a 404 with another code is an error, sent once", async () => {
    const sent = wire(() => Response.json({ detail: { code: "ORG_NOT_FOUND", message: "no org" } }, { status: 404 }));
    await expect(readDecision(SCOPE, "decision:redis")).rejects.toBeInstanceOf(ApiError);
    expect(sent()).toHaveLength(1);
  });

  it("an op no replica serves twice is an error, not a missing decision", async () => {
    const sent = wire(NOT_SERVED, NOT_SERVED);
    await expect(readDecision(SCOPE, "decision:redis")).rejects.toBeInstanceOf(ApiError);
    expect(sent()).toHaveLength(2);
  });
});
