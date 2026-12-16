/** One redaction point; the key never reaches the sink at any level. */
import { describe, expect, it } from "vitest";
import type { Logger } from "./logging.js";
import { parseLogLevel, redactHeaders, redactHeaderValue, withLevel } from "./logging.js";
import { Transport } from "./transport.js";

const KEY = "sk-loom-very-secret-1234";

function capture(): { logger: Logger; lines: Array<[string, string]> } {
  const lines: Array<[string, string]> = [];
  const push =
    (level: string) =>
    (m: string, ...args: unknown[]) => {
      lines.push([level, [m, ...args.map((a) => JSON.stringify(a))].join(" ")]);
    };
  return { logger: { debug: push("debug"), info: push("info"), warn: push("warn"), error: push("error") }, lines };
}

/**
 * A header, its value and the text a log line shows for it. The Python and Ruby clients'
 * suites hold the same rows (`tests/unit/test_sdk_retry_logging.py`,
 * `sdk/ruby/test/logging_test.rb`).
 */
const SHOWN: Array<[string, string, string]> = [
  ["Authorization", "Bearer made-up-token-0001", "Bearer …0001"],
  ["Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"],
  ["Proxy-Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"],
  ["Proxy-Authorization", "basic bWFkZTp1cC1wYXNzd29yZA==", "basic …"],
  ["AUTHORIZATION", "Bearer made-up-token-0001", "Bearer …0001"],
  ["Authorization", "bearer made-up-token-0001", "bearer …0001"],
  ["Authorization", "Token made-up-token-0001", "Token …0001"],
  ["Authorization", "Digest made-up-digest-0001", "…0001"],
  ["Authorization", "Bearer made up token", "Bearer …"],
  ["Authorization", "Bearer made up tok", "Bearer …"],
  ["Authorization", "Bearer\tmade-up-token-0001", "Bearer …0001"],
  ["Authorization", "Bearer  made-up-token-0001", "Bearer …0001"],
  ["Authorization", "Bearer made-up\ntoken-0001", "Bearer …0001"],
  ["Authorization", "made-up-token-0001", "…0001"],
  ["Authorization", "Bearer", "…"],
  ["Proxy-Authorization", "made-up-token-0001", "…0001"],
  ["Proxy-Authorization", "made-up-secret-0001 x", "…"],
  ["Proxy-Authorization", "made-up-first made-up-second made-up-third", "…hird"],
  ["X-Api-Key", "made-up-key-0001", "…0001"],
  ["X-Api-Key ", "made-up-key-0001", "…0001"],
  ["X-Api-Key", "  made-up-key-0001\n", "…0001"],
  ["X-Api-Key", "12345678 ", "…"],
  ["X-Api-Key", "", "…"],
  ["X-Api-Key", "made-up-first made-up-second", "…cond"],
  ["X-Api-Key", "made-up-first\nmade-up-second", "…cond"],
  ["X-Api-Key", "made-up-first\tmade-up-second", "…cond"],
  ["X-Api-Key", "made-up-first made-up-second made-up-third", "…hird"],
  ["x-api-key", "made-up-first made-up-second", "…cond"],
  ["X-API-KEY", "made-up-first made-up-second", "…cond"],
  ["X-Api-Key", "a b", "…"],
  ["X-Api-Key", "k1 abcd5678", "…"],
  ["Cookie", "sid=made-up-1", "…up-1"],
  ["Cookie", "sid=ab=cd=made-up-0001", "…0001"],
  ["Cookie", "sid=made-up-1; t=made-up-2", "…up-2"],
  ["Cookie", "sid=made-up-1; t=made-up-2; u=made-up-3", "…up-3"],
  ["COOKIE", "sid=made-up-1; t=made-up-2", "…up-2"],
  ["Cookie", "theme=dark; sid=wxyz", "…"],
  ["Cookie", "sid=made-up-1; t=1", "…"],
  ["Set-Cookie", "sid=made-up-1; HttpOnly", "…"],
  ["Set-Cookie", "sid=made-up-1; Path=/; HttpOnly", "…"],
  ["X-Loom-On-Behalf-Of", "made-up-subject", "made-up-subject"],
  ["Idempotency-Key", "made-up-idem-0001", "made-up-idem-0001"],
];

describe("redaction", () => {
  it("shows a credential header by the last four characters of its secret, with the scheme word of an Authorization header, and any other header as it is", () => {
    expect(redactHeaderValue("Authorization", `Bearer ${KEY}`)).toBe("Bearer …1234");
    expect(redactHeaderValue("authorization", "Bearer short")).toBe("Bearer …");
    expect(redactHeaderValue("X-Api-Key", KEY)).toBe("…1234");
    expect(redactHeaderValue("Cookie", "session=abcdefghijkl")).toBe("…ijkl");
    expect(redactHeaderValue("X-Request-Id", "rid-1")).toBe("rid-1");
    expect(redactHeaders({ Authorization: `Bearer ${KEY}`, Accept: "application/json" })).toEqual({
      Authorization: "Bearer …1234",
      Accept: "application/json",
    });
    expect(redactHeaders(new Headers({ Authorization: `Bearer ${KEY}` }))).toEqual({ authorization: "Bearer …1234" });
  });

  it.each(SHOWN)("shows the header %s with the value %j as %j", (name, value, shown) => {
    expect(redactHeaderValue(name, value)).toBe(shown);
  });

  it("parses a level and names the source of a bad one", () => {
    expect(parseLogLevel(" INFO ", "LOOM_LOG_LEVEL")).toBe("info");
    expect(parseLogLevel("CRITICAL", "LOOM_LOG_LEVEL")).toBe("error");
    expect(parseLogLevel("warning", "LOOM_LOG_LEVEL")).toBe("warn");
    expect(() => parseLogLevel("loud", "LOOM_LOG_LEVEL")).toThrow(/LOOM_LOG_LEVEL: invalid log level "loud"/);
  });

  it("filters by level", () => {
    const { logger, lines } = capture();
    const l = withLevel(logger, "warn");
    l.debug("a");
    l.info("b");
    l.warn("c");
    l.error("d");
    expect(lines.map(([lvl]) => lvl)).toEqual(["warn", "error"]);
  });
});

describe("Transport logging", () => {
  async function run(level: "debug" | "info" | "warn" | "error") {
    const { logger, lines } = capture();
    const script = [
      { status: 503, body: { detail: { code: "OVERLOADED", message: "busy" } } },
      { status: 200, body: { ok: 1 }, headers: { "X-Request-Id": "rid-7" } },
      { status: 404, body: { detail: { code: "RESOURCE_NOT_FOUND", message: "no" } } },
    ];
    const fetch = async (): Promise<Response> => {
      const s = script.shift();
      if (!s) throw new Error("unscripted");
      return new Response(JSON.stringify(s.body), { status: s.status, headers: s.headers ?? {} });
    };
    const t = new Transport({
      baseUrl: "http://x",
      apiKey: KEY,
      fetch,
      sleep: async () => {},
      logger,
      logLevel: level,
      retry: { backoffMs: 1 },
    });
    await t.post("memory.get", { org: "o" });
    await t.post("memory.get", { org: "o" }).catch(() => undefined);
    return lines;
  }

  it("never logs the raw API key at any level", async () => {
    for (const level of ["debug", "info", "warn", "error"] as const) {
      const lines = await run(level);
      expect(lines.length).toBeGreaterThan(0);
      for (const [, text] of lines) expect(text).not.toContain(KEY);
    }
  });

  it("writes one summary line per call at info, retries at warn, the failure at error, headers redacted at debug", async () => {
    const lines = await run("debug");
    const info = lines.filter(([l]) => l === "info").map(([, t]) => t);
    expect(info).toHaveLength(1);
    expect(info[0]).toMatch(/^memory\.get 200 \d+ ms attempts=2 rid=rid-7$/);
    const warn = lines.filter(([l]) => l === "warn").map(([, t]) => t);
    expect(warn[0]).toMatch(/^memory\.get attempt 1\/3 503 OVERLOADED; retrying in \d+ ms \(rid=/);
    const error = lines.filter(([l]) => l === "error").map(([, t]) => t);
    expect(error[0]).toMatch(/^memory\.get failed after \d+ ms: NotFound RESOURCE_NOT_FOUND \(404\) \(rid=/);
    const debug = lines.filter(([l]) => l === "debug").map(([, t]) => t);
    expect(debug[0]).toContain("Bearer …1234");
    expect(debug[0]).toMatch(/→ POST http:\/\/x\/v1\/memory\.get attempt 1 waits \d+ of 60000 ms bytes \d+/);
  });

  it("shows a key or cookie header of the headers option by its last four characters at debug, and a scheme word for the authorization headers alone", async () => {
    const { logger, lines } = capture();
    const t = new Transport({
      baseUrl: "http://x",
      apiKey: "made-up-token-0001",
      headers: {
        "X-Api-Key": "made-up-first made-up-second",
        Cookie: "sid=made-up-1; t=made-up-2",
        "Proxy-Authorization": "Basic bWFkZTp1cC1wYXNzd29yZA==",
      },
      fetch: async (): Promise<Response> => new Response("{}", { status: 200 }),
      logger,
      logLevel: "debug",
    });
    await t.post("memory.get", {});
    const debug = lines.filter(([l]) => l === "debug").map(([, text]) => text);
    expect(debug).toHaveLength(1);
    for (const shown of [
      '"X-Api-Key":"…cond"',
      '"Cookie":"…up-2"',
      '"Proxy-Authorization":"Basic …"',
      '"Authorization":"Bearer …0001"',
    ]) {
      expect(debug[0]).toContain(shown);
    }
    for (const [, text] of lines) {
      for (const part of ["made-up-first", "sid=made-up-1", "made-up-token"]) expect(text).not.toContain(part);
    }
  });

  it("logLevel off writes nothing; the default level is warn", async () => {
    const { logger, lines } = capture();
    const fetch = async (): Promise<Response> => new Response("{}", { status: 200 });
    const t = new Transport({ baseUrl: "http://x", fetch, logger, logLevel: "off" });
    await t.post("memory.get", {});
    expect(lines).toEqual([]);
    const t2 = new Transport({ baseUrl: "http://x", fetch, logger });
    await t2.post("memory.get", {});
    expect(lines).toEqual([]); // info is below the default warn
  });
});

describe("LOOM_LOG_LEVEL", () => {
  it("an unreadable value warns and keeps the default instead of failing the client", () => {
    const env = (globalThis as { process: { env: Record<string, string | undefined> } }).process.env;
    const saved = env.LOOM_LOG_LEVEL;
    const warned: string[] = [];
    const sink = { debug() {}, info() {}, warn: (m: string) => warned.push(m), error() {} };
    try {
      env.LOOM_LOG_LEVEL = "loud";
      expect(() => new Transport({ baseUrl: "http://x", logger: sink })).not.toThrow();
      expect(warned).toEqual([
        'LOOM_LOG_LEVEL: invalid log level "loud"; expected one of debug, info, warn, error, off; using warn',
      ]);
    } finally {
      if (saved === undefined) delete env.LOOM_LOG_LEVEL;
      else env.LOOM_LOG_LEVEL = saved;
    }
  });
});
