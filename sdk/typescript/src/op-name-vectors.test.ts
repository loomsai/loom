/** The shared op name vectors: a client posts each name the table marks as sent to
 * `/v1/<op>`, and refuses every other name with the vector's text before a request is built. */
import { readFileSync } from "node:fs";
import { afterEach, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
import { LoomClient } from "./client.js";
import { LoomError } from "./errors.js";
import type { OpName } from "./generated/ops.js";

interface Vector {
  name: string;
  op: string;
  sent: boolean;
  text?: string;
}

// A missing file fails the suite: every client's check is held to this one file.
const FILE: { description: string; vectors: Vector[] } = JSON.parse(
  readFileSync(new URL("../../testdata/op_name_vectors.json", import.meta.url), "utf8"),
);
const BASE = "http://inert.invalid";
const NOT_REPEATED = "the op name given: not an op name a request can carry";

function vector(name: string): Vector {
  const found = FILE.vectors.find((row) => row.name === name);
  if (!found) throw new Error(`no vector ${name}`);
  return found;
}

/** A client whose fetch records each request and whose token provider counts its calls. */
function counted() {
  const seen: string[] = [];
  const asked = { tokens: 0 };
  const client = new LoomClient({
    baseUrl: BASE,
    tokenProvider: {
      token() {
        asked.tokens++;
        return "made-up";
      },
    },
    fetch: async (input, init) => {
      seen.push(`${init?.method} ${String(input)}`);
      return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
    },
    logLevel: "off",
  });
  return { client, seen, asked };
}

/** What is wrong with `error` as the refusal of an op name, or undefined. */
function wrongRefusal(error: unknown, text: string | undefined): string | undefined {
  if (!(error instanceof LoomError) || error.constructor !== LoomError) return `threw ${String(error)}`;
  if (error.message !== text) return `said ${JSON.stringify(error.message)}`;
  if (error.cause !== undefined) return "has a cause";
  // The message is the one text of a refusal that names the value.
  if (error.op !== "") return "names an op in its op field";
  if (error.category !== "input" || error.retryable) return `is ${error.category}, retryable ${error.retryable}`;
  return undefined;
}

afterEach(() => {
  vi.unstubAllEnvs();
});

it("the table has the form every reader expects", () => {
  const names = FILE.vectors.map((row) => row.name);
  expect(new Set(names).size).toBe(names.length);
  for (const row of FILE.vectors) {
    expect(typeof row.op, row.name).toBe("string");
    expect(Object.keys(row).sort(), row.name).toEqual(
      row.sent ? ["name", "op", "sent"] : ["name", "op", "sent", "text"],
    );
  }
  // A table without rows of both outcomes would pass the loop below.
  expect(new Set(FILE.vectors.map((row) => row.sent))).toEqual(new Set([true, false]));
});

it("callRaw gives each vector its outcome", async () => {
  const failures: string[] = [];
  for (const row of FILE.vectors) {
    const { client, seen, asked } = counted();
    let wrong: string | undefined;
    try {
      await client.callRaw(row.op, {});
      if (!row.sent) wrong = "was sent";
      else if (seen.length !== 1 || seen[0] !== `POST ${BASE}/v1/${row.op}`) wrong = "went elsewhere";
    } catch (error) {
      wrong = row.sent ? "was refused" : wrongRefusal(error, row.text);
      if (wrong === undefined && seen.length > 0) wrong = "reached fetch";
      if (wrong === undefined && asked.tokens > 0) wrong = "asked the token provider";
    }
    if (wrong !== undefined) failures.push(`${row.name}: ${wrong}`);
  }
  expect(failures).toEqual([]);
});

it("a name of very many parts gets the outcome of the rule", async () => {
  const name = `a${".a".repeat(5_000_000)}`;
  const { client, seen, asked } = counted();
  const sent = await client.callRaw(name, {}).then(
    () => undefined,
    (reason: unknown) => reason,
  );
  // Compared here, so a failure prints no name.
  expect(sent === undefined ? "sent" : String(sent)).toBe("sent");
  expect(seen.map((request) => request === `POST ${BASE}/v1/${name}`)).toEqual([true]);
  const refused = await client.callRaw(`${name}-`, {}).then(
    () => undefined,
    (reason: unknown) => reason,
  );
  expect(wrongRefusal(refused, NOT_REPEATED)).toBeUndefined();
  expect(seen.length).toBe(1);
  expect(asked.tokens).toBe(1);
});

it("call and callWithResponse refuse a name as callRaw does", async () => {
  const row = vector("space");
  const input = { org: "o", namespace: "n", agent: "a", memory_key: "k" };
  for (const method of ["call", "callWithResponse"] as const) {
    const { client, seen, asked } = counted();
    const error = await client[method](row.op as "memory.get", input).then(
      () => undefined,
      (reason: unknown) => reason,
    );
    expect(wrongRefusal(error, row.text), method).toBeUndefined();
    expect(seen, method).toEqual([]);
    expect(asked.tokens, method).toBe(0);
  }
});

it("a refusal is a rejected promise, not a throw from the call", async () => {
  const { client, seen } = counted();
  const pending = [
    client.callRaw("", {}),
    client.call("" as OpName, {} as never),
    client.callWithResponse("" as OpName, {} as never),
    new Agent("o", "n", "a", client).call("" as OpName, {} as never),
  ];
  for (const promise of pending) {
    expect(promise).toBeInstanceOf(Promise);
    await expect(promise).rejects.toThrow(NOT_REPEATED);
  }
  expect(seen).toEqual([]);
});

it("a refused name starts no mentor brief", async () => {
  vi.stubEnv("LOOM_MENTOR_BRIEF", "on");
  const row = vector("slash");
  const { client, seen, asked } = counted();
  const agent = new Agent("o", "n", "a", client);
  const error = await agent.call(row.op as OpName, {} as never).then(
    () => undefined,
    (reason: unknown) => reason,
  );
  expect(wrongRefusal(error, row.text)).toBeUndefined();
  // A brief that had started would be on its way to fetch: give it its turns.
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(seen).toEqual([]);
  expect(asked.tokens).toBe(0);
});

it.each([
  ["undefined", undefined],
  ["a number", 7],
])("%s is refused as a name", async (_label, value) => {
  const { client, seen, asked } = counted();
  const agent = new Agent("o", "n", "a", client);
  const calls = [
    () => client.callRaw(value as unknown as string, {}),
    () => client.call(value as unknown as OpName, {} as never),
    () => client.callWithResponse(value as unknown as OpName, {} as never),
    () => agent.call(value as unknown as OpName, {} as never),
  ];
  for (const call of calls) {
    const error = await call().then(
      () => undefined,
      (reason: unknown) => reason,
    );
    expect(wrongRefusal(error, NOT_REPEATED)).toBeUndefined();
  }
  expect(seen).toEqual([]);
  expect(asked.tokens).toBe(0);
});
