import type { WhoAmI } from "../api";
import { tokenPayload } from "./boot";

/** The read scope a token's claims pin it to. */
export interface TokenReadScope {
  /** `own_session`, or `own_user` from that claim or from a `read_user_id` alone (the
   *  server narrows both the same way); null for a namespace-wide token. An end-user token
   *  is pinned by its issuer, which the claims do not name, so it reads null here. */
  readScope: "own_user" | "own_session" | null;
  /** The user `read_user_id` pins the token to; null when the claims name none. */
  readUserId: string | null;
}

/** Whether the token is an end user's: `sub: user:<id>` with no namespace or service-account
 *  claim. The server pins its reads to that user, which `tokenReadScope` cannot see. */
export function endUserToken(jwt: string | null | undefined): boolean {
  const json = tokenPayload(jwt);
  return typeof json?.sub === "string" && json.sub.startsWith("user:") && !("namespaces" in json) && !("sa" in json);
}

/** The token's read scope, read without verification: it gates what the page offers, never
 *  what the server answers. Null for a missing or unparseable token. */
export function tokenReadScope(jwt: string | null | undefined): TokenReadScope | null {
  const json = tokenPayload(jwt);
  if (!json) return null;
  // Trimmed, as the server reads it: a blank pin pins nothing.
  const pinned = typeof json.read_user_id === "string" ? json.read_user_id.trim() : "";
  const readScope =
    json.read_scope === "own_session" ? "own_session" : json.read_scope === "own_user" || pinned ? "own_user" : null;
  return { readScope, readUserId: pinned || null };
}

/** Whether the server narrows the token to one user or session, by its claims or as an end
 *  user's: it refuses such a token every op that cannot keep inside that scope. */
export function narrowedToken(jwt: string | null | undefined): boolean {
  return endUserToken(jwt) || !!tokenReadScope(jwt)?.readScope;
}

/** A proxy can hide the token. Keep an explicit pin when it is visible so that
 *  switching users under the same subject also changes the list identity. */
export function memoryReadLimits(token: string | null, whoami: WhoAmI | null) {
  const claims = tokenReadScope(token);
  const readUserId = claims?.readUserId;
  const pinned = !!readUserId || !!whoami?.read_user_pinned || endUserToken(token);
  const readScope = whoami?.read_scope ?? claims?.readScope ?? (pinned ? "own_user" : null);
  return { readScope, readUserId, pinned };
}
