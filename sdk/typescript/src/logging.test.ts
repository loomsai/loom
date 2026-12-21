/** One redaction point; the key never reaches the sink at any level. */
import { describe, expect, it, vi } from "vitest";
import type { Logger } from "./logging.js";
import * as logging from "./logging.js";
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
  ["X-Api-Key", "Basic bWFkZTp1cC1wYXNzd29yZA==", "…"],
  ["X-Api-Key", "basic bWFkZTp1cC1wYXNzd29yZA==", "…"],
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
  ["X-Auth-Token", "made-up-token-0001", "…0001"],
  ["X-Session-Token", "made-up-first made-up-second", "…cond"],
  ["ACCESS-TOKEN", "short", "…"],
  ["X-AccessToken", "made-up-token-0001", "…0001"],
  ["X-Gateway-Secret", "made-up-secret-0001", "…0001"],
  ["X-Subscription-Key", "made-up-key-0001", "…0001"],
  ["apikey", "made-up-key-0001", "…0001"],
  ["X-Auth-Token ", "made-up-token-0001", "…0001"],
  ["X-Forwarded-Authorization", "Bearer made-up-token-0001", "Bearer …0001"],
  ["X-Forwarded-Authorization", "Basic bWFkZTp1cC1wYXNzd29yZA==", "Basic …"],
  ["X-Upstream-Cookie", "sid=made-up-1; t=made-up-2", "…up-2"],
  ["X-Idempotency-Key", "made-up-idem-0001", "…0001"],
  ["IDEMPOTENCY-KEY", "made-up-idem-0001", "made-up-idem-0001"],
  ["X-Token-Count", "made-up-count", "made-up-count"],
  ["Keep-Alive", "timeout=5", "timeout=5"],
  ["X-Team", "made-up-team", "made-up-team"],
];

/**
 * A header name at its edges: the case's label, the name, its value and the text a log line
 * shows for it. The Python and Ruby clients' suites hold the same rows. A name is written
 * with escapes, and the label is the case's title: a name can hold a character that does
 * not print.
 */
const NAME_ROWS: Array<[string, string, string, string]> = [
  ["a colon at its end", "X-Api-Key:", "made-up-key-0001", "…0001"],
  ["a space inside, before another word", "X-Api-Key x", "made-up-key-0001", "…0001"],
  ["a no-break space at its end", "X-Api-Key\u00a0", "made-up-key-0001", "…0001"],
  ["an em space at its end", "X-Api-Key\u2003", "made-up-key-0001", "…0001"],
  ["a zero width space at its end", "X-Api-Key\u200b", "made-up-key-0001", "…0001"],
  ["a byte order mark at its end", "X-Api-Key\ufeff", "made-up-key-0001", "…0001"],
  ["a next line character at its end", "X-Api-Key\u0085", "made-up-key-0001", "…0001"],
  ["a unit separator at its end", "X-Api-Key\u001f", "made-up-key-0001", "…0001"],
  ["a null character at its end", "X-Api-Key\u0000", "made-up-key-0001", "…0001"],
  ["a control character at its end", "X-Api-Key\u0001", "made-up-key-0001", "…0001"],
  ["the empty name", "", "made-up-key-0001", "…0001"],
  ["another name with a space at its end", "X-Team ", "made-up-team", "…team"],
  ["another name with a line break at its end", "X-Team\n", "made-up-team", "…team"],
  ["another name with a colon", "X-Team:", "made-up-team", "…team"],
  ["another name with a space inside", "X Team", "made-up-team", "…team"],
  ["another name with a letter outside ASCII", "X-Cl\u00e9", "made-up-team", "…team"],
  ["a cookie name with a dotted capital I", "COOK\u0130E", "sid=made-up-1", "…up-1"],
  ["the replay label with a space before it", " Idempotency-Key", "made-up-idem-0001", "…0001"],
  ["the replay label with a no-break space", "Idempotency-Key\u00a0", "made-up-idem-0001", "…0001"],
  ["an authorization name with a colon", "Authorization:", "Bearer made-up-token-0001", "…0001"],
  ["an authorization name with a space at its end", "Authorization ", "Bearer made-up-token-0001", "…0001"],
  ["an authorization name with a space inside", "Proxy Authorization", "Bearer made-up-token-0001", "Bearer …0001"],
  ["a Basic credential under Authorization and a space", "Authorization ", "Basic bWFkZTp1cC1wYXNzd29yZA==", "…"],
  ["a Kelvin sign for the K", "X-Api-\u212aey", "made-up-key-0001", "…0001"],
  ["an underscore name", "x_api_key", "made-up-key-0001", "…0001"],
  ["every token character", "!#$%&'*+-.^_`|~0aZ", "made-up-team", "made-up-team"],
];

/** Values a caller written in JavaScript can give a header, none of them text. */
const NOT_TEXT: Array<[string, unknown]> = [
  ["a number", 12345678901],
  ["undefined", undefined],
  ["null", null],
  ["an array", ["made-up-key-0001"]],
  ["a boolean", true],
  ["a byte array", new TextEncoder().encode("made-up-key-0001")],
];

/** The redactor as a caller written in JavaScript reaches it: any name, any value. */
const shownFor = redactHeaderValue as (name: unknown, value: unknown) => unknown;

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

  it.each(NAME_ROWS)("reads a header name as given: %s", (_, name, value, shown) => {
    expect(redactHeaderValue(name, value)).toBe(shown);
  });

  it.each(NOT_TEXT)("shows a credential header whose value is %s as … alone", (_, value) => {
    expect(shownFor("X-Api-Key", value)).toBe("…");
    expect(shownFor("Authorization", value)).toBe("…");
  });

  it("shows a header whose name is not text as … alone, and any other header as given whatever its value", () => {
    expect(shownFor(5, "made-up-key-0001")).toBe("…");
    expect(shownFor(undefined, "made-up-key-0001")).toBe("…");
    expect(shownFor("X-Team", 5)).toBe(5);
    expect(shownFor("X-Team:", 5)).toBe("…");
    expect(redactHeaders({ "X-Api-Key": 12345678901, "X-Team": 5 } as unknown as Record<string, string>)).toEqual({
      "X-Api-Key": "…",
      "X-Team": 5,
    });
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

  it("shows a header of the headers option whose name is not an HTTP token by its last four characters at debug, and does not send the request", async () => {
    const { logger, lines } = capture();
    const sent: string[] = [];
    const t = new Transport({
      baseUrl: "http://x",
      apiKey: "made-up-token-0001",
      headers: { "X-Api-Key:": "made-up-key-0001" },
      fetch: async (url: string): Promise<Response> => {
        sent.push(url);
        return new Response("{}", { status: 200 });
      },
      logger,
      logLevel: "debug",
    });
    await expect(t.post("memory.get", {})).rejects.toThrow(
      "memory.get: not sent: a header of the headers option holds a character it cannot carry (TypeError)",
    );
    expect(sent).toEqual([]);
    const debug = lines.filter(([l]) => l === "debug").map(([, text]) => text);
    expect(debug).toHaveLength(1);
    expect(debug[0]).toContain('"X-Api-Key:":"…0001"');
    for (const [, text] of lines) expect(text).not.toContain("made-up-key");
  });

  it.each(["warn", "off", "debug"] as const)(
    "sends a credential header whose value is a number as the runtime carries it at %s, and shows it as … at debug",
    async (level) => {
      const { logger, lines } = capture();
      const sent: Headers[] = [];
      const t = new Transport({
        baseUrl: "http://x",
        apiKey: "made-up-token-0001",
        headers: { "X-Api-Key": 12345678901 } as unknown as Record<string, string>,
        fetch: async (url: string, init: RequestInit): Promise<Response> => {
          sent.push(new Request(url, init).headers);
          return new Response("{}", { status: 200 });
        },
        logger,
        logLevel: level,
      });
      await t.post("memory.get", {});
      expect(sent).toHaveLength(1);
      expect(sent[0].get("x-api-key")).toBe("12345678901");
      const debug = lines.filter(([l]) => l === "debug").map(([, text]) => text);
      expect(debug).toHaveLength(level === "debug" ? 1 : 0);
      for (const text of debug) expect(text).toContain('"X-Api-Key":"…"');
      for (const [, text] of lines) expect(text).not.toContain("12345678901");
    },
  );

  it("builds the debug line's header copy once per attempt at debug, and never at warn or off", async () => {
    const copies = vi.spyOn(logging, "redactHeaders");
    try {
      for (const [level, built] of [
        ["warn", 0],
        ["off", 0],
        ["debug", 2],
      ] as const) {
        copies.mockClear();
        const script = [503, 200];
        const t = new Transport({
          baseUrl: "http://x",
          apiKey: "made-up-token-0001",
          fetch: async (): Promise<Response> =>
            new Response(JSON.stringify({ detail: { code: "OVERLOADED", message: "busy" } }), {
              status: script.shift() ?? 200,
            }),
          sleep: async () => {},
          logger: capture().logger,
          logLevel: level,
          retry: { backoffMs: 1 },
        });
        await t.post("memory.get", {});
        expect(script).toEqual([]);
        expect(copies).toHaveBeenCalledTimes(built);
      }
    } finally {
      copies.mockRestore();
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
