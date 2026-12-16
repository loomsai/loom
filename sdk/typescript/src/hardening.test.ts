/**
 * The credential is invisible to stringify, a blank key is no
 * key, every request identifies the SDK, Retry-After parses as seconds or an
 * HTTP-date, and postWithMeta / callWithResponse return the response metadata.
 */

import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { inspect } from "node:util";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ASSISTANT_ROUTE } from "./assistant.js";
import { LoomClient, readEnv } from "./client.js";
import { AuthError, LoomError, RateLimited } from "./errors.js";
import { DEFAULT_RETRY_AFTER_S, parseRetryAfter, retryAfterFrom } from "./retry-after.js";
import { runtimeIdent } from "./runtime.js";
import { Transport } from "./transport.js";
import { SDK_IDENT, SDK_VERSION } from "./version.js";

type Scripted = { status: number; body?: unknown; headers?: Record<string, string> };

function fakeFetch(script: Scripted[]) {
  const calls: Array<{ url: string; headers: Record<string, string>; body: string }> = [];
  const fetch = async (url: string, init: RequestInit): Promise<Response> => {
    calls.push({ url, headers: { ...(init.headers as Record<string, string>) }, body: String(init.body) });
    const step = script.shift();
    if (!step) throw new Error("unscripted call");
    const text = step.body === undefined ? "" : JSON.stringify(step.body);
    return new Response(text, { status: step.status, headers: step.headers ?? {} });
  };
  return { fetch, calls };
}

/**
 * A fetch double that builds the runtime's `Request` before it answers: `Request` applies
 * the header rule `fetch` applies, with no socket. `calls` holds the headers of each call
 * as the double was handed them.
 */
function runtimeFetch() {
  const calls: Array<Record<string, string>> = [];
  const fetch = async (url: string, init: RequestInit): Promise<Response> => {
    calls.push({ ...(init.headers as Record<string, string>) });
    new Request(url, init);
    return new Response("{}");
  };
  return { fetch, calls };
}

/** A logger that keeps every line at every level, with the arguments after its message. */
function keptLines() {
  const lines: Array<{ level: string; message: string; args: unknown[] }> = [];
  const at =
    (level: string) =>
    (message: string, ...args: unknown[]): void => {
      lines.push({ level, message, args });
    };
  return { lines, logger: { debug: at("debug"), info: at("info"), warn: at("warn"), error: at("error") } };
}

const KEY = "sk-loom-very-secret-1234";

/** Made-up keys a header cannot carry: each holds both of `KEY_PARTS` around or before the character. */
const UNSENDABLE_KEYS: Array<[string, string]> = [
  ["a line feed inside", "sk-made\nup-key"],
  ["a carriage return inside", "sk-made\rup-key"],
  ["a NUL inside", "sk-made\0up-key"],
  ["a tab inside", "sk-made\tup-key"],
  ["U+0001 inside", "sk-made\u0001up-key"],
  ["DEL inside", "sk-made\u007fup-key"],
  ["U+00E9 inside", "sk-madeéup-key"],
  ["U+20AC inside", "sk-made€up-key"],
  ["a NUL at the end", "sk-madeup-key\0"],
];
const KEY_PARTS = ["sk-made", "up-key"];
const WORDS = "word-a\nword-b";
const WORD_PARTS = ["word-a", "word-b"];

/** Fails when `text` holds one of `parts`. */
function holdsNone(text: string, parts: string[]): void {
  for (const part of parts) expect(text).not.toContain(part);
}

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("credential hygiene", () => {
  it("never shows the key through JSON.stringify, inspect or own properties", () => {
    const f = fakeFetch([]);
    const t = new Transport({ baseUrl: "http://x", apiKey: KEY, fetch: f.fetch });
    const client = new LoomClient(t);
    for (const s of [
      JSON.stringify(t),
      JSON.stringify(client),
      inspect(t, { depth: 5 }),
      inspect(client, { depth: 5 }),
    ]) {
      expect(s).not.toContain(KEY);
    }
    expect(Object.values(Object.getOwnPropertyDescriptors(t)).some((d) => String(d.value ?? "").includes(KEY))).toBe(
      false,
    );
    expect(t.hasCredential).toBe(true);
    expect(t.apiKeyHint).toBe("…1234");
    expect(JSON.stringify(t)).toContain("…1234");
  });

  it.each([
    ["no key", ""],
    ["a bot's LOOM_CLIENT_ID", "bot-1"],
  ])("refuses a baseUrl the runtime cannot read, with %s, in an error that holds no part of it", (_, clientId) => {
    vi.stubEnv("LOOM_API_KEY", "");
    vi.stubEnv("LOOM_CLIENT_ID", clientId);
    let err: unknown;
    try {
      new LoomClient({ baseUrl: "https://ci:made/up@loom.example" });
    } catch (e) {
      err = e;
    }
    expect(err).toBeInstanceOf(LoomError);
    expect([(err as LoomError).category, (err as LoomError).retryable]).toEqual(["input", false]);
    const shown = inspect(err, { depth: 5, showHidden: true });
    for (const part of ["ci:made", "made/up", "up@loom", "loom.example"]) expect(shown).not.toContain(part);
  });

  it("still sends the bearer on the wire, and a blank key sends none", async () => {
    const f = fakeFetch([{ status: 200, body: {} }]);
    const t = new Transport({ baseUrl: "http://x", apiKey: KEY, fetch: f.fetch });
    await t.post("memory.get", {});
    expect(f.calls[0].headers.Authorization).toBe(`Bearer ${KEY}`);

    const f2 = fakeFetch([{ status: 200, body: {} }]);
    const t2 = new Transport({ baseUrl: "http://x", apiKey: "   ", fetch: f2.fetch });
    expect(t2.hasCredential).toBe(false);
    expect(t2.apiKeyHint).toBe("none");
    await t2.post("memory.get", {});
    expect("Authorization" in f2.calls[0].headers).toBe(false);
  });

  it("sends apiKey as the only credential, whatever the case of a caller's Authorization header", async () => {
    for (const name of ["Authorization", "authorization", "AUTHORIZATION"]) {
      const f = fakeFetch([
        { status: 200, body: {} },
        { status: 200, body: {} },
      ]);
      await new Transport({
        baseUrl: "http://x",
        apiKey: KEY,
        headers: { [name]: "Bearer stale" },
        fetch: f.fetch,
      }).post("memory.get", {});
      await new Transport({ baseUrl: "http://x", headers: { [name]: "Bearer stale" }, fetch: f.fetch }).post(
        "memory.get",
        {},
      );
      expect(new Headers(f.calls[0].headers).get("authorization"), name).toBe(`Bearer ${KEY}`);
      expect(new Headers(f.calls[1].headers).get("authorization"), name).toBeNull();
    }
  });

  it("readEnv treats a blank LOOM_API_KEY as unset", () => {
    const env = (globalThis as { process: { env: Record<string, string | undefined> } }).process.env;
    const saved = { k: env.LOOM_API_KEY, b: env.LOOM_BASE_URL };
    try {
      env.LOOM_API_KEY = " tok-from-dashboard ";
      env.LOOM_BASE_URL = " http://env ";
      expect(readEnv({ baseUrl: "" })).toEqual({ baseUrl: "http://env", apiKey: "tok-from-dashboard" });
      env.LOOM_API_KEY = "   ";
      expect(readEnv({ baseUrl: "http://x" }).apiKey).toBeUndefined();
      expect(readEnv({ baseUrl: "http://x", apiKey: " explicit " }).apiKey).toBe("explicit");
    } finally {
      env.LOOM_API_KEY = saved.k;
      env.LOOM_BASE_URL = saved.b;
    }
  });

  it.each(UNSENDABLE_KEYS)(
    "refuses an apiKey with %s when the client is built, in an error that names the option and holds no part of the key",
    (_, key) => {
      const builds: Array<() => unknown> = [
        () => new Transport({ baseUrl: "http://x", apiKey: key }),
        () => new LoomClient({ baseUrl: "http://x", apiKey: key }),
      ];
      // An environment value ends at a NUL, so LOOM_API_KEY cannot hold such a key whole.
      if (!key.includes("\0"))
        builds.push(() => {
          vi.stubEnv("LOOM_API_KEY", key);
          return new LoomClient({ baseUrl: "http://x" });
        });
      for (const build of builds) {
        let err: unknown;
        try {
          build();
        } catch (e) {
          err = e;
        }
        expect(err).toBeInstanceOf(LoomError);
        const refused = err as LoomError;
        expect([refused.name, refused.category, refused.retryable]).toEqual(["LoomError", "input", false]);
        expect(refused.message).toBe(
          "Transport: apiKey (or LOOM_API_KEY) must be printable ASCII: " +
            "it holds a line break or another character outside printable ASCII",
        );
        expect(refused.cause).toBeUndefined();
        holdsNone(inspect(refused, { depth: 5, showHidden: true }), KEY_PARTS);
        holdsNone(String(refused), KEY_PARTS);
      }
    },
  );

  it.each([
    [
      "post",
      (t: Transport) => t.post("memory.set", { memory_key: "k", value: "v" }),
      "memory.set",
      [/^memory\.set failed after \d+ ms: AuthError \(rid=/],
    ],
    ["stream", (t: Transport) => t.stream(ASSISTANT_ROUTE, {}), ASSISTANT_ROUTE, []],
  ])(
    "refuses a provider's token with a line break inside before %s builds a request, naming the provider and no part of the token",
    async (_, call, op, errorLines) => {
      const f = runtimeFetch();
      const kept = keptLines();
      const t = new Transport({
        baseUrl: "http://x",
        tokenProvider: { token: () => "sk-made\nup-key", label: "bot:made" },
        fetch: f.fetch,
        logger: kept.logger,
        logLevel: "debug",
        sleep: async () => {},
      });
      const err = await call(t).then(
        () => undefined,
        (e: unknown) => e,
      );
      expect(err).toBeInstanceOf(AuthError);
      const refused = err as AuthError;
      expect([refused.category, refused.retryable, refused.op]).toEqual(["auth", false, op]);
      expect(refused.message).toBe(
        "the token from bot:made must be printable ASCII: it holds a line break or another character outside printable ASCII",
      );
      expect(refused.cause).toBeUndefined();
      holdsNone(inspect(refused, { depth: 5, showHidden: true }), KEY_PARTS);
      holdsNone(inspect(kept.lines, { depth: 5 }), KEY_PARTS);
      // Not resent: one error line for an op, no line for a stream, and no request.
      expect(kept.lines.map((l) => l.level)).toEqual(errorLines.map(() => "error"));
      for (const [i, line] of errorLines.entries()) expect(kept.lines[i].message).toMatch(line);
      expect(f.calls).toEqual([]);
    },
  );

  it("names a provider without a label as the token provider", async () => {
    const f = runtimeFetch();
    const t = new Transport({
      baseUrl: "http://x",
      tokenProvider: { token: () => "sk-made\nup-key" },
      fetch: f.fetch,
      logLevel: "off",
    });
    const err = (await t.post("memory.get", {}).catch((e: unknown) => e)) as AuthError;
    expect(err).toBeInstanceOf(AuthError);
    expect(err.message).toBe(
      "the token from the token provider must be printable ASCII: " +
        "it holds a line break or another character outside printable ASCII",
    );
    expect(f.calls).toEqual([]);
  });

  it.each([
    ["post", (t: Transport) => t.post("memory.get", {})],
    ["stream", (t: Transport) => t.stream(ASSISTANT_ROUTE, {})],
  ])(
    "%s sends a provider's token with its ends trimmed, and after a 401 hands the provider the token as it returned it",
    async (_, call) => {
      const f = fakeFetch([
        { status: 401, body: { detail: { code: "AUTH_INVALID", message: "refused" } } },
        { status: 200, body: {} },
      ]);
      const handed: Array<string | undefined> = [];
      const token = (refused?: string) => {
        handed.push(refused);
        return refused === undefined ? "sk-madeup-key\n" : " sk-fresh-key ";
      };
      const t = new Transport({ baseUrl: "http://x", tokenProvider: { token }, fetch: f.fetch, logLevel: "off" });
      await call(t);
      expect(f.calls.map((c) => c.headers.Authorization)).toEqual(["Bearer sk-madeup-key", "Bearer sk-fresh-key"]);
      expect(handed).toEqual([undefined, "sk-madeup-key\n"]);
    },
  );

  it.each([
    ["post", (t: Transport) => t.post("memory.get", {})],
    ["stream", (t: Transport) => t.stream(ASSISTANT_ROUTE, {})],
  ])("%s sends no Authorization header for a provider's token that is only whitespace", async (_, call) => {
    const f = fakeFetch([{ status: 200, body: {} }]);
    const t = new Transport({
      baseUrl: "http://x",
      tokenProvider: { token: () => " \t\r\n" },
      fetch: f.fetch,
      logLevel: "off",
    });
    await call(t);
    expect("Authorization" in f.calls[0].headers).toBe(false);
  });

  it.each([
    ["post", (t: Transport) => t.post("memory.get", {})],
    ["stream", (t: Transport) => t.stream(ASSISTANT_ROUTE, {})],
  ])("%s sends the request with no Authorization header for a provider that hands no token", async (_, call) => {
    for (const nothing of [undefined, null]) {
      const f = fakeFetch([{ status: 200, body: {} }]);
      const t = new Transport({
        baseUrl: "http://x",
        // A JavaScript provider, or one cast to the declared type, can hand no value.
        tokenProvider: { token: () => nothing as unknown as string },
        fetch: f.fetch,
        logLevel: "off",
      });
      await call(t);
      expect(f.calls).toHaveLength(1);
      expect("Authorization" in f.calls[0].headers).toBe(false);
    }
  });

  it.each([
    [
      "post",
      (t: Transport) => t.post("memory.set", { memory_key: "k", value: "v" }),
      "memory.set",
      [/^memory\.set failed after \d+ ms: AuthError \(rid=/],
    ],
    ["stream", (t: Transport) => t.stream(ASSISTANT_ROUTE, {}), ASSISTANT_ROUTE, []],
  ])(
    "refuses a provider's token that is not a string before %s builds a request, naming the provider and not the value",
    async (_, call, op, errorLines) => {
      const f = runtimeFetch();
      const kept = keptLines();
      const t = new Transport({
        baseUrl: "http://x",
        tokenProvider: { token: () => 7654321 as unknown as string, label: "bot:made" },
        fetch: f.fetch,
        logger: kept.logger,
        logLevel: "debug",
        sleep: async () => {},
      });
      const err = await call(t).then(
        () => undefined,
        (e: unknown) => e,
      );
      expect(err).toBeInstanceOf(AuthError);
      const refused = err as AuthError;
      expect([refused.category, refused.retryable, refused.op]).toEqual(["auth", false, op]);
      expect(refused.message).toBe(
        "the token from bot:made must be a string of printable ASCII: the provider handed a value of another type",
      );
      expect(refused.cause).toBeUndefined();
      holdsNone(inspect(refused, { depth: 5, showHidden: true }), ["7654321"]);
      holdsNone(inspect(kept.lines, { depth: 5 }), ["7654321"]);
      expect(kept.lines.map((l) => l.level)).toEqual(errorLines.map(() => "error"));
      for (const [i, line] of errorLines.entries()) expect(kept.lines[i].message).toMatch(line);
      expect(f.calls).toEqual([]);
    },
  );

  it.each([
    ["post", (t: Transport) => t.post("memory.get", {}), "memory.get"],
    ["stream", (t: Transport) => t.stream(ASSISTANT_ROUTE, {}), ASSISTANT_ROUTE],
  ])(
    "%s refuses the token a provider hands after a 401 when it holds a line break, and makes no second request",
    async (_, call, op) => {
      const f = fakeFetch([{ status: 401, body: { detail: { code: "AUTH_INVALID", message: "refused" } } }]);
      const kept = keptLines();
      const token = (refused?: string) => (refused === undefined ? "first-token-0001" : "sk-made\nup-key");
      const t = new Transport({
        baseUrl: "http://x",
        tokenProvider: { token, label: "bot:made" },
        fetch: f.fetch,
        logger: kept.logger,
        logLevel: "debug",
        sleep: async () => {},
      });
      const err = await call(t).then(
        () => undefined,
        (e: unknown) => e,
      );
      expect(err).toBeInstanceOf(AuthError);
      const refused = err as AuthError;
      expect([refused.category, refused.retryable, refused.op]).toEqual(["auth", false, op]);
      expect(refused.message).toBe(
        "the token from bot:made must be printable ASCII: it holds a line break or another character outside printable ASCII",
      );
      expect(refused.cause).toBeUndefined();
      holdsNone(inspect(refused, { depth: 5, showHidden: true }), KEY_PARTS);
      holdsNone(inspect(kept.lines, { depth: 5 }), KEY_PARTS);
      expect(f.calls.map((c) => c.headers.Authorization)).toEqual(["Bearer first-token-0001"]);
    },
  );

  it.each([
    [
      "a value of the headers option",
      { headers: { "X-Api-Key": WORDS } },
      (t: Transport) => t.post("memory.set", {}),
      "memory.set",
      "a header of the headers option holds a character it cannot carry",
      true,
    ],
    [
      "a header name of the headers option",
      { headers: { "word-a x": "word-b" } },
      (t: Transport) => t.post("memory.set", {}),
      "memory.set",
      "a header of the headers option holds a character it cannot carry",
      false,
    ],
    [
      "onBehalfOf",
      { onBehalfOf: WORDS },
      (t: Transport) => t.post("memory.set", {}),
      "memory.set",
      "the onBehalfOf option holds a character a header cannot carry",
      false,
    ],
    [
      "a call's idempotencyKey",
      {},
      (t: Transport) => t.post("memory.set", {}, { idempotencyKey: WORDS }),
      "memory.set",
      "the idempotencyKey option holds a character a header cannot carry",
      false,
    ],
    [
      "the namespace header of a stream",
      {},
      (t: Transport) => t.stream(ASSISTANT_ROUTE, {}, { headers: { "X-Loom-Namespace": WORDS } }),
      ASSISTANT_ROUTE,
      "the namespace option holds a character a header cannot carry",
      false,
    ],
    [
      "another header of a stream",
      {},
      (t: Transport) => t.stream(ASSISTANT_ROUTE, {}, { headers: { "X-Team": WORDS } }),
      ASSISTANT_ROUTE,
      "a header of the headers option holds a character it cannot carry",
      false,
    ],
  ])(
    "does not send a request with %s that the runtime refuses: the error names the option to fix, and it and the message text of each log line hold no part of the header",
    async (_, opts, call, op, said, credential) => {
      const f = runtimeFetch();
      const kept = keptLines();
      const t = new Transport({
        baseUrl: "http://x",
        apiKey: "sk-clean",
        fetch: f.fetch,
        logger: kept.logger,
        logLevel: "debug",
        sleep: async () => {},
        ...opts,
      });
      const err = await call(t).then(
        () => undefined,
        (e: unknown) => e,
      );
      expect(err).toBeInstanceOf(LoomError);
      const refused = err as LoomError;
      expect([refused.name, refused.category, refused.retryable]).toEqual(["LoomError", "input", false]);
      expect(refused.message).toBe(`${op}: not sent: ${said} (TypeError)`);
      expect(refused.cause).toBeUndefined();
      holdsNone(inspect(refused, { depth: 5, showHidden: true }), WORD_PARTS);
      // A header outside the credential set is the debug line's argument as it is, so every row
      // reads the message text of each line, and a credential header's row each line whole.
      holdsNone(kept.lines.map((l) => l.message).join("\n"), WORD_PARTS);
      if (credential) holdsNone(inspect(kept.lines, { depth: 5 }), WORD_PARTS);
      expect(kept.lines.filter((l) => l.level === "warn")).toEqual([]);
      expect(f.calls).toEqual([]);
    },
  );

  it.each([
    ["whitespace of any kind at its ends", " \tsk-madeup-key\r\n", "Bearer sk-madeup-key"],
    ["a newline at its end", "sk-madeup-key\n", "Bearer sk-madeup-key"],
    ["a space inside", "sk made up", "Bearer sk made up"],
  ])("sends an apiKey with %s, its ends trimmed", async (_, key, sent) => {
    const f = runtimeFetch();
    await new Transport({ baseUrl: "http://x", apiKey: key, fetch: f.fetch }).post("memory.get", {});
    expect(f.calls.map((c) => c.Authorization)).toEqual([sent]);
  });

  it("sends a caller's own header that holds a Latin-1 character", async () => {
    const f = runtimeFetch();
    const t = new Transport({ baseUrl: "http://x", apiKey: KEY, headers: { "X-Team": "café" }, fetch: f.fetch });
    await t.post("memory.get", {});
    expect(f.calls.map((c) => c["X-Team"])).toEqual(["café"]);
  });

  describe("a built-in provider", () => {
    let home = "";

    beforeEach(() => {
      home = mkdtempSync(join(tmpdir(), "loom-hardening-"));
      vi.stubEnv("HOME", home);
      vi.stubEnv("USERPROFILE", home);
      for (const name of [
        "LOOM_API_KEY",
        "LOOM_BASE_URL",
        "LOOM_PROFILE",
        "LOOM_CLIENT_ID",
        "LOOM_CLIENT_KEY",
        "LOOM_CLIENT_KEY_FILE",
        "LOOM_CLIENT_KEY_SECRET",
        "LOOM_WORKLOAD_TOKEN",
        "LOOM_WORKLOAD_TOKEN_FILE",
      ])
        vi.stubEnv(name, "");
      mkdirSync(join(home, ".loom"), { mode: 0o700 });
    });
    afterEach(() => {
      rmSync(home, { recursive: true, force: true });
    });

    it.each([
      [
        "a bot's token with a line break inside",
        "bot:made",
        () => {
          vi.stubEnv("LOOM_CLIENT_ID", "made");
          vi.stubEnv("LOOM_WORKLOAD_TOKEN", "workload-word");
        },
      ],
      [
        "a stored login's token with a line break inside",
        "login:default",
        () => {
          const entry = {
            server: "http://x",
            session: "s0",
            marked: true,
            access_token: "sk-made\nup-key",
            refresh_token: "r0",
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          };
          writeFileSync(join(home, ".loom", "credentials"), JSON.stringify({ profiles: { default: entry } }), {
            mode: 0o600,
          });
        },
      ],
      [
        "a ~/.loom/token whose first line holds a tab",
        "~/.loom/token",
        () => writeFileSync(join(home, ".loom", "token"), "sk-made\tup-key\n", { mode: 0o600 }),
      ],
    ])("refuses %s before a request is built, naming %s and no part of the token", async (_, label, arrange) => {
      arrange();
      const ops: string[] = [];
      const fetch = async (url: string, init: RequestInit): Promise<Response> => {
        // The bot's sign-in answers its token; any other request is the op's.
        if (url === "http://x/oauth/token") return Response.json({ access_token: "sk-made\nup-key", expires_in: 3600 });
        ops.push(url);
        new Request(url, init);
        return new Response("{}");
      };
      const kept = keptLines();
      const t = new Transport({
        ...readEnv({ baseUrl: "http://x", fetch }),
        fetch,
        logger: kept.logger,
        logLevel: "debug",
        sleep: async () => {},
      });
      const err = await t.post("memory.get", {}).then(
        () => undefined,
        (e: unknown) => e,
      );
      expect(err).toBeInstanceOf(AuthError);
      const refused = err as AuthError;
      expect([refused.category, refused.retryable, refused.op]).toEqual(["auth", false, "memory.get"]);
      expect(refused.message).toBe(
        `the token from ${label} must be printable ASCII: it holds a line break or another character outside printable ASCII`,
      );
      expect(refused.cause).toBeUndefined();
      holdsNone(inspect(refused, { depth: 5, showHidden: true }), KEY_PARTS);
      holdsNone(inspect(kept.lines, { depth: 5 }), KEY_PARTS);
      expect(ops).toEqual([]);
    });
  });
});

describe("Retry-After", () => {
  it.each([
    ["2", 2],
    [" 0.5 ", 0.5],
    ["0", 0],
    ["-3", 0],
    ["", undefined],
    [null, undefined],
    ["soon", undefined],
  ])("parses %j as %j", (header, expected) => {
    expect(parseRetryAfter(header as string | null)).toBe(expected);
  });

  it("parses an HTTP-date relative to now and clamps the past to 0", () => {
    const now = Date.UTC(2026, 9, 21, 7, 28, 0);
    expect(parseRetryAfter("Wed, 21 Oct 2026 07:29:30 GMT", now)).toBe(90);
    expect(parseRetryAfter("Wed, 21 Oct 2026 07:00:00 GMT", now)).toBe(0);
  });

  it("reads a zoneless HTTP-date (asctime, -0000) as UTC whatever the local zone", () => {
    const saved = process.env.TZ;
    process.env.TZ = "America/Los_Angeles";
    try {
      const now = Date.UTC(2026, 9, 21, 7, 28, 0);
      expect(parseRetryAfter("Wed Oct 21 07:29:30 2026", now)).toBe(90);
      expect(parseRetryAfter("Wed, 21 Oct 2026 07:29:30 -0000", now)).toBe(90);
    } finally {
      if (saved === undefined) delete process.env.TZ;
      else process.env.TZ = saved;
    }
  });

  it("caps an oversized hint and defaults an unparseable one", () => {
    expect(retryAfterFrom(new Headers({ "Retry-After": "7" }))).toBe(7);
    expect(retryAfterFrom(new Headers({ "Retry-After": "3600" }))).toBe(DEFAULT_RETRY_AFTER_S);
    expect(retryAfterFrom(new Headers())).toBe(DEFAULT_RETRY_AFTER_S);
    expect(retryAfterFrom(new Headers({ "Retry-After": "garbage" }))).toBe(DEFAULT_RETRY_AFTER_S);
  });

  it("honours an HTTP-date on a 429 instead of silently sleeping one second", async () => {
    let clock = Date.UTC(2026, 9, 21, 7, 28, 0);
    const sleeps: number[] = [];
    const f = fakeFetch([
      {
        status: 429,
        headers: { "Retry-After": "Wed, 21 Oct 2026 07:28:03 GMT" },
        body: { detail: { code: "RATE_LIMITED", message: "slow" } },
      },
      { status: 200, body: { ok: 1 } },
    ]);
    const t = new Transport({
      baseUrl: "http://x",
      fetch: f.fetch,
      now: () => clock,
      sleep: async (ms) => {
        sleeps.push(ms);
        clock += ms;
      },
      ratelimitMaxWaitS: 10,
    });
    expect(await t.post("memory.set", {})).toEqual({ ok: 1 });
    expect(sleeps).toEqual([3000]);

    const f2 = fakeFetch([{ status: 429, headers: { "Retry-After": "Wed, 21 Oct 2026 07:29:00 GMT" }, body: {} }]);
    const t2 = new Transport({
      baseUrl: "http://x",
      fetch: f2.fetch,
      now: () => clock,
      sleep: async () => {},
      ratelimitMaxWaitS: 5,
    });
    const err = (await t2.post("memory.set", {}).catch((e) => e)) as RateLimited;
    expect(err).toBeInstanceOf(RateLimited);
    expect(err.retryAfterS).toBe(57);
  });
});

describe("identifying headers and the response envelope", () => {
  it("names the SDK, runtime and attempt on every request", async () => {
    const f = fakeFetch([
      { status: 503, body: {} },
      { status: 200, body: {} },
    ]);
    const t = new Transport({ baseUrl: "http://x", fetch: f.fetch, sleep: async () => {}, retry: { backoffMs: 1 } });
    await t.post("memory.get", {});
    expect(f.calls[0].headers["User-Agent"]).toBe(SDK_IDENT);
    expect(f.calls[0].headers["X-Loom-SDK"]).toBe(`loom-ts/${SDK_VERSION}`);
    expect(f.calls[0].headers["X-Loom-Runtime"]).toBe(runtimeIdent());
    expect(runtimeIdent()).toMatch(/^node\/\d+\.\d+\.\d+ /);
    expect(f.calls.map((c) => c.headers["X-Loom-Retry-Count"])).toEqual(["0", "1"]);
    expect(f.calls[0].headers["X-Request-Id"]).toBe(f.calls[1].headers["X-Request-Id"]);
  });

  it("counts attempts across a 429 pacing wait", async () => {
    const f = fakeFetch([
      { status: 503, body: {} },
      { status: 429, headers: { "Retry-After": "1" }, body: {} },
      { status: 503, body: {} },
      { status: 200, body: {} },
    ]);
    const t = new Transport({ baseUrl: "http://x", fetch: f.fetch, sleep: async () => {}, retry: { backoffMs: 1 } });
    const r = await t.postWithMeta("memory.get", {});
    expect(f.calls.map((c) => c.headers["X-Loom-Retry-Count"])).toEqual(["0", "1", "2", "3"]);
    expect(r.attempts).toBe(4);
  });

  it("sends a caller's request id only in the form the server keeps", async () => {
    const f = fakeFetch([
      { status: 200, body: {} },
      { status: 200, body: {} },
    ]);
    const warned: string[] = [];
    const noop = () => {};
    const logger = { debug: noop, info: noop, warn: (m: string) => warned.push(m), error: noop };
    const t = new Transport({ baseUrl: "http://x", fetch: f.fetch, logger, logLevel: "debug" });
    await t.postWithMeta("memory.get", {}, { requestId: "dbg-0001" });
    await t.postWithMeta("memory.get", {}, { requestId: "my id" });
    expect(warned).toHaveLength(1);
    expect(warned[0]).toContain('"my id"');
    expect(f.calls[0].headers["X-Request-Id"]).toBe("dbg-0001");
    expect(f.calls[1].headers["X-Request-Id"]).not.toBe("my id");
    expect(f.calls[1].headers["X-Request-Id"]).toMatch(/^[A-Za-z0-9._-]{1,64}$/);
  });

  it("postWithMeta and callWithResponse return request id, schema version, timing and rate limit", async () => {
    const f = fakeFetch([
      {
        status: 200,
        body: { hits: [] },
        headers: {
          "X-Request-Id": "srv-1",
          "X-Schema-Version": "2026-09-16",
          "Server-Timing": 'app;dur=12.5, ch;dur=3.1;desc="2 statements, 4 kB"',
          "X-RateLimit-Limit": "100",
          "X-RateLimit-Remaining": "99",
          "X-RateLimit-Reset": "5",
        },
      },
      { status: 200, body: { found: false } },
    ]);
    const t = new Transport({ baseUrl: "http://x", fetch: f.fetch, now: () => 1000 });
    const r = await t.postWithMeta<{ hits: unknown[] }>("memory.search", { org: "o" }, { requestId: "srv-1" });
    expect(r).toEqual({
      data: { hits: [] },
      status: 200,
      requestId: "srv-1",
      schemaVersion: "2026-09-16",
      serverTimingMs: 12.5,
      rateLimit: { limit: 100, remaining: 99, resetAtMs: 6000 },
      attempts: 1,
    });
    const client = new LoomClient(t);
    const r2 = await client.callWithResponse("memory.get", { org: "o", namespace: "n", agent: "a", memory_key: "k" });
    expect(r2.data.found).toBe(false);
    expect(r2.serverTimingMs).toBeUndefined();
    expect(r2.rateLimit).toBeUndefined();
    expect(r2.requestId).toMatch(/.+/);
  });
});
