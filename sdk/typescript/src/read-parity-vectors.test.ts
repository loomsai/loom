/** The shared read parity vectors: one call per read op of the server's surface census.
 * The client sends each vector's request as given and returns the answer unchanged, or
 * rejects with the refusal's code and status. The other SDKs and the live parity test read
 * the same files; `tests/read_parity.py` states the comparison every one of them makes. */
import { readdirSync, readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { LoomClient } from "./client.js";
import { LoomError } from "./errors.js";
import type { OpName } from "./generated/ops.js";

interface Vector {
  op: string;
  request: Record<string, unknown>;
  answer?: Record<string, unknown>;
  volatile?: string[];
  refusal?: { status: number; code: string; why: string };
}

const DIR = new URL("../../testdata/read_parity/", import.meta.url);
const VECTORS: Vector[] = readdirSync(DIR)
  .filter((name) => name.endsWith(".json"))
  .sort()
  .map((name) => JSON.parse(readFileSync(new URL(name, DIR), "utf8")));
// What a client adds to a call that does not carry it: the identity it was built with, and
// "-", the placeholder the server reads as no user, session or run.
const STAMPS: Record<string, unknown> = {
  org: "acme",
  namespace: "team",
  agent: "parity",
  user_id: "-",
  session_id: "-",
  run_id: "-",
};

function pointer(path: string): string {
  return JSON.stringify(
    path
      .slice(1)
      .split("/")
      .map((token) => token.replaceAll("~1", "/").replaceAll("~0", "~")),
  );
}

/** `value` without the members `volatile` points at and without every object key whose value is null. */
function normalized(value: unknown, volatile: string[] = []): unknown {
  const dropped = new Set(volatile.map(pointer));
  const walk = (v: unknown, at: string[]): unknown => {
    if (Array.isArray(v)) return v.map((x, i) => walk(x, [...at, String(i)]));
    if (v === null || typeof v !== "object") return v;
    return Object.fromEntries(
      Object.entries(v)
        .filter(([k, x]) => x !== null && !dropped.has(JSON.stringify([...at, k])))
        .map(([k, x]) => [k, walk(x, [...at, k])]),
    );
  };
  return walk(value, []);
}

/** `received` without the keys its client stamped: a key of `STAMPS` the request does not carry, holding the stamp's value. */
function unstamped(received: Record<string, unknown>, request: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(received).filter(([k, v]) => k in request || !(k in STAMPS) || v !== STAMPS[k]),
  );
}

it("the vectors are read", () => {
  expect(VECTORS.length).toBeGreaterThan(0);
});

it.each(VECTORS.map((v) => [v.op, v] as const))("%s", async (_op, vector) => {
  const sent: Array<[string, Record<string, unknown>]> = [];
  const [status, body] = vector.refusal
    ? [vector.refusal.status, { detail: { code: vector.refusal.code, message: vector.refusal.why } }]
    : [200, vector.answer];
  const client = new LoomClient({
    baseUrl: "http://parity.invalid",
    apiKey: "made-up",
    logLevel: "off",
    fetch: async (input, init) => {
      sent.push([String(input), JSON.parse(String(init?.body))]);
      return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
    },
  });
  const outcome = await client.call(vector.op as OpName, vector.request as never).then(
    (answer) => ({ answer }),
    (error: unknown) => ({ error }),
  );
  if (vector.refusal) {
    expect("error" in outcome && outcome.error instanceof LoomError).toBe(true);
    const error = (outcome as { error: LoomError }).error;
    expect([error.code, error.status]).toEqual([vector.refusal.code, vector.refusal.status]);
  } else {
    expect(outcome).toHaveProperty("answer");
    const answer = (outcome as { answer: unknown }).answer;
    expect(normalized(answer, vector.volatile)).toEqual(normalized(vector.answer, vector.volatile));
  }
  expect(sent.map(([url]) => url)).toEqual([`http://parity.invalid/v1/${vector.op}`]);
  expect(normalized(unstamped(sent[0][1], vector.request))).toEqual(normalized(vector.request));
});
