import { post, type RequestOpts } from "../api";

export const CONNECTION_KINDS = ["gdrive", "notion", "linear"] as const;
export type ConnectionKind = (typeof CONNECTION_KINDS)[number];

/** The public connection.list entry; credentials never cross this boundary. */
export interface ConnectionEntry {
  kind: ConnectionKind;
  connected: boolean;
  connect_available?: boolean;
  /** An active connection is stored, usable or not; an older server omits it. */
  stored?: boolean;
  account_email: string | null;
  scopes: string[];
  connect_url: string;
}

export function listConnections(org: string, opts: RequestOpts = {}): Promise<{ connections: ConnectionEntry[] }> {
  return post("/v1/connection.list", { org }, opts.signal);
}

export function disconnectConnection(
  org: string,
  kind: ConnectionKind,
  opts: RequestOpts = {},
): Promise<{ disconnected: boolean }> {
  return post("/v1/connection.disconnect", { org, kind }, opts.signal);
}

export function startConnection(kind: ConnectionKind, opts: RequestOpts = {}): Promise<{ authorization_url: string }> {
  return post(`/v1/connect/${kind}/start`, {}, opts.signal);
}

/** A source worker profile of a collection, as the accounts list names it. */
export interface WorkerProfileRef {
  org: string;
  namespace: string;
  worker_id: string;
  profile_digest: string;
}

/** Start the caller's own authorization on a worker profile. The answer sets the cookie
 *  the finish needs, so the browser that starts a connection is the one that finishes it. */
export function startWorkerConnect(
  profile: WorkerProfileRef,
  opts: RequestOpts = {},
): Promise<{ status: "ok" | "unavailable"; authorization_url?: string }> {
  return post("/v1/worker-connect/start", profile, opts.signal);
}

/** What the authorization server returned: the code, or the error of a declined consent. */
export type WorkerConnectOutcome = { state: string; code: string } | { state: string; error: string };

/** Finish a connection with what the authorization server returned. `namespace` is the
 *  collection the attempt started in, answered only to the person who started it. */
export function finishWorkerConnect(
  returned: WorkerConnectOutcome,
  opts: RequestOpts = {},
): Promise<{ status: "connected" | "declined" | "expired" | "unavailable"; namespace?: string }> {
  return post("/v1/worker-connect/finish", returned, opts.signal);
}
