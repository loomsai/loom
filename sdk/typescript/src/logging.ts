/**
 * Logging with one redaction point. A `Logger` is four
 * methods; the SDK filters by level, writes one line per completed call at
 * `info`, retries at `warn`, final failures at `error`, and headers and
 * body sizes at `debug`. Credentials never reach the sink: `redactHeaders`
 * is the single place a header value is prepared for a log line, and a header
 * is a credential by the end of its name (`CREDENTIAL_SUFFIXES`), or when its
 * name is not an HTTP token.
 */

import { LoomError } from "./errors.js";

export type LogLevel = "debug" | "info" | "warn" | "error" | "off";

export interface Logger {
  debug(message: string, ...args: unknown[]): void;
  info(message: string, ...args: unknown[]): void;
  warn(message: string, ...args: unknown[]): void;
  error(message: string, ...args: unknown[]): void;
}

export const LOG_LEVELS: readonly LogLevel[] = ["debug", "info", "warn", "error", "off"];
export const DEFAULT_LOG_LEVEL: LogLevel = "warn";

const RANK: Record<LogLevel, number> = { debug: 0, info: 1, warn: 2, error: 3, off: 4 };
const PREFIX = "[loom]";

// `LOOM_LOG_LEVEL` is shared with the server and the Python SDK, which take
// Python's level names.
const STDLIB_ALIASES: Record<string, LogLevel> = {
  warning: "warn",
  critical: "error",
  fatal: "error",
  notset: "debug",
};

/** A level from a string, naming where it came from when it is not one. */
export function parseLogLevel(value: string, source: string): LogLevel {
  const v = value.trim().toLowerCase();
  if ((LOG_LEVELS as readonly string[]).includes(v)) return v as LogLevel;
  const alias = STDLIB_ALIASES[v];
  if (alias) return alias;
  throw new LoomError(`${source}: invalid log level "${value}"; expected one of ${LOG_LEVELS.join(", ")}`);
}

/** The default sink: `console`, prefixed `[loom]`. */
export const consoleLogger: Logger = {
  debug: (m, ...a) => console.debug(`${PREFIX} ${m}`, ...a),
  info: (m, ...a) => console.info(`${PREFIX} ${m}`, ...a),
  warn: (m, ...a) => console.warn(`${PREFIX} ${m}`, ...a),
  error: (m, ...a) => console.error(`${PREFIX} ${m}`, ...a),
};

const drop = (): void => {};

/** `sink` filtered to `level` and above. */
export function withLevel(sink: Logger, level: LogLevel): Logger {
  const on = (at: LogLevel) => RANK[at] >= RANK[level];
  return {
    debug: on("debug") ? (m, ...a) => sink.debug(m, ...a) : drop,
    info: on("info") ? (m, ...a) => sink.info(m, ...a) : drop,
    warn: on("warn") ? (m, ...a) => sink.warn(m, ...a) : drop,
    error: on("error") ? (m, ...a) => sink.error(m, ...a) : drop,
  };
}

export const NOOP_LOGGER: Logger = { debug: drop, info: drop, warn: drop, error: drop };

/** Whether `log` writes a debug line: `withLevel` hands `drop` for a level it filters. */
export function writesDebug(log: Logger): boolean {
  return log.debug !== drop;
}

/**
 * A credential header is one whose name, in lower case, ends in one of these words
 * (`X-Api-Key`, `Proxy-Authorization`, `X-Auth-Token`, `apikey`), or whose name is not an
 * HTTP token (`HEADER_NAME`): at most the last four characters of the last word of its
 * value survive, and for a name that ends in `authorization` a scheme word of `SCHEMES`.
 * A name is read as given: its ends are not trimmed, so a name with a space at an end is
 * not a token.
 */
const CREDENTIAL_SUFFIXES = ["authorization", "cookie", "key", "secret", "token"] as const;

/** The one name that ends in such a word and is shown: a replay label, read to tell which send a retry repeats. */
const NOT_A_CREDENTIAL = "idempotency-key";

/** A header name: one or more HTTP token characters. */
const HEADER_NAME = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;

/**
 * A name that is not a string, or that is not an HTTP token, is a credential header: what
 * cannot be read as a header name is not shown.
 */
function isCredentialHeader(name: unknown): boolean {
  if (typeof name !== "string" || !HEADER_NAME.test(name)) return true;
  const lower = name.toLowerCase();
  return lower !== NOT_A_CREDENTIAL && CREDENTIAL_SUFFIXES.some((word) => lower.endsWith(word));
}

/** The scheme words a line keeps, in lower case. Any other first word is part of the secret. */
const SCHEMES: ReadonlySet<string> = new Set(["bearer", "basic", "token"]);

/** A secret as a log line or `toJSON` may show it: `…` and, past 8 characters, its last four. */
export function redactSecret(secret: string): string {
  return secret.length > 8 ? `…${secret.slice(-4)}` : "…";
}

/**
 * The value of header `name` as a log line may show it. No name and no value makes it
 * throw, whatever their types: a caller written in JavaScript can pass anything.
 */
export function redactHeaderValue(name: string, value: string): string {
  if (!isCredentialHeader(name)) return value;
  // A credential that is not text is never converted: no character of it is shown.
  if (typeof name !== "string" || typeof value !== "string") return "…";
  // The eight characters are counted on the last word, so a short one shows no character.
  const words = value.trim().split(/\s+/);
  const secret = redactSecret(words[words.length - 1]);
  const scheme = words[0].toLowerCase();
  const keepsScheme = name.toLowerCase().endsWith("authorization") && SCHEMES.has(scheme);
  // A Basic credential decodes to a user name and a password: it shows no character under
  // any credential header, and its scheme word only where a name keeps one.
  if (words.length > 1 && scheme === "basic" && !keepsScheme) return "…";
  if (words.length < 2 || !keepsScheme) return secret;
  return scheme === "basic" ? `${words[0]} …` : `${words[0]} ${secret}`;
}

/** A copy of `headers` safe for a log line. The one redaction point. */
export function redactHeaders(headers: Record<string, string> | Headers): Record<string, string> {
  const out: Record<string, string> = {};
  if (headers instanceof Headers) {
    headers.forEach((v, k) => {
      out[k] = redactHeaderValue(k, v);
    });
    return out;
  }
  for (const [k, v] of Object.entries(headers)) out[k] = redactHeaderValue(k, v);
  return out;
}
