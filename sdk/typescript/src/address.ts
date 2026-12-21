/**
 * A server address as a text shows it: the Python SDK's `loom._address`.
 *
 * A message, a string form, a log line and a printed line that name a server show its
 * address through `serverShown`: without any `user:password@`, query or fragment, where
 * a credential can ride. `checkBaseUrl` is the check a client makes of the address it
 * is built on, so every text of that client names an address shown as given.
 * `checkOpName` is the check a call by name makes of its op name.
 */

import { classed, LoomError } from "./errors.js";
import { HEADER_TEXT } from "./runtime.js";

/** What a text holds in place of a server address that cannot be shown. No client takes it as an address. */
export const SERVER_PLACEHOLDER = "<server-url>";

/**
 * The user info of an address: its authority up to the last `@`, whatever the case of
 * the scheme. `URL` ends the authority of an http(s) address at a backslash as at a
 * slash, so an `@` after one is not the end of a user info.
 */
const USER_INFO = /^([a-z][a-z0-9+.-]*:\/\/)[^/\\?#]*@/i;

/** A part of an op name: an ASCII letter followed by ASCII letters, digits and `_`. */
const OP_NAME_PART = /^[A-Za-z][A-Za-z0-9_]*$/;

/** The longest op name a refusal repeats: a line of a log holds it whole. */
const MAX_OP_NAME_SHOWN = 64;

/** Whether `URL`, the parser a request is sent with, reads `url` as an http(s) URL; it reads none without a host. */
function sendable(url: string): boolean {
  try {
    return /^https?:$/.test(new URL(url).protocol);
  } catch {
    return false;
  }
}

/**
 * Whether `url` holds `%40` and `URL` does not read it as an http(s) address. `URL`
 * drops every tab and line break of a text before it parses, so the `%40` is looked
 * for in the text without them. `URL` reads no address with `%40` in its host or port,
 * where it would read as an `@`, and it finds them as a request does: behind any run of
 * `/` and `\` after an http(s) scheme and any `user:password@`, up to the next `/`,
 * `\`, `?` or `#`. A `%40` in an address `URL` reads stands in its `user:password@`,
 * path, query or fragment.
 */
export function escapedAtUnread(url: string): boolean {
  return url.replace(/[\t\n\r]/g, "").includes("%40") && !sendable(url);
}

/**
 * A server address as a text names it: without `user:password@`, query or fragment,
 * its host, port and path as given. An address that holds none of `@`, `?` and `#` is
 * repeated as given, unless it holds `%40` and `URL` does not read it.
 *
 * `SERVER_PLACEHOLDER` for an address that still holds `@` once its `user:password@` is
 * cut, where what stands before the `@` cannot be told from a path, for a value that
 * holds `%40` and that `URL` does not read as an http(s) address, as one with `%40` in
 * its host or port, and for a value that is no http(s) address with a host and holds
 * `@`, `?` or `#`.
 */
export function serverShown(server: string): string {
  if (!/[@?#]/.test(server)) return escapedAtUnread(server) ? SERVER_PLACEHOLDER : server;
  if (!sendable(server)) return SERVER_PLACEHOLDER;
  const shown = server.replace(USER_INFO, "$1");
  if (shown.includes("@")) return SERVER_PLACEHOLDER;
  const end = shown.search(/[?#]/);
  return end < 0 ? shown : shown.slice(0, end);
}

/**
 * Refuse a base URL a client cannot be built on: one fetch cannot send to (it fails
 * before it leaves, which would read as a lost call), and one a text would not show as
 * given. The refusal holds no part of the value; `who` names the class that was given it.
 */
export function checkBaseUrl(baseUrl: string, who = "Transport"): void {
  const shown = serverShown(baseUrl);
  if (shown === baseUrl && sendable(baseUrl)) return;
  // An `@` left in the path cannot be told from the end of a `user:password@`.
  const advice = shown === SERVER_PLACEHOLDER && baseUrl.includes("@") ? "; an @ in its path is written %40" : "";
  throw classed(
    new LoomError(`${who}: baseUrl must be an http(s) URL without user:password@, query or fragment${advice}`),
    "input",
    false,
  );
}

/**
 * Whether `name` is an op name: two or more parts joined by `.`, each an `OP_NAME_PART`.
 * Each part is tested alone, so no test reads more than one part, whatever their number.
 */
function isOpName(name: string): boolean {
  const parts = name.split(".");
  return parts.length >= 2 && parts.every((part) => OP_NAME_PART.test(part));
}

/**
 * Refuse a value that is no op name before a request is built on it. The refusal
 * repeats the value only when it is 1 to `MAX_OP_NAME_SHOWN` characters of printable ASCII.
 */
export function checkOpName(name: unknown): void {
  if (typeof name === "string" && isOpName(name)) return;
  const shown = typeof name === "string" && name.length <= MAX_OP_NAME_SHOWN && HEADER_TEXT.test(name);
  throw classed(
    new LoomError(`${shown ? name : "the op name given"}: not an op name a request can carry`),
    "input",
    false,
  );
}
