// The sign-in gate's two calls: password sign-in and self-signup. Apart from api.ts, which
// re-exports them: only the gate, which loads on demand, makes them, so the entry chunk does
// not carry them.
import { boundedSignal, readJson } from "../api";
import { apiErrorFromResponse } from "../lib/errors";

export interface SelfSignupResponse {
  token: string;
  namespace: string;
  // Personal namespace + the explicit one — what the user now owns.
  namespaces: string[];
  org: string;
  subject: string;
  expires_at: string | null;
}

// Password sign-in: classic email-or-namespace + password → JWT.
export interface LoginResponse {
  token: string;
  subject: string;
  org: string;
  namespaces: string[];
  expires_at: string | null;
}

/** `org`: the org whose account signs in; empty for the org host's, else the default org. */
export async function loginWithPassword(identifier: string, password: string, org = ""): Promise<LoginResponse> {
  const r = await fetch("/v1/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(org ? { identifier, password, org } : { identifier, password }),
    signal: boundedSignal(),
  });
  if (!r.ok) throw await apiErrorFromResponse(r);
  return readJson(r);
}

/** Mint a JWT for a chosen namespace. Returns 404 if LOOM_SELF_SIGNUP=off. */
export async function selfSignup(
  namespace: string,
  opts: { org?: string; ttl_days?: number; email?: string; password?: string } = {},
): Promise<SelfSignupResponse | null> {
  const body: Record<string, unknown> = { namespace };
  if (opts.org) body["org"] = opts.org;
  if (opts.ttl_days) body["ttl_days"] = opts.ttl_days;
  if (opts.email) body["email"] = opts.email;
  if (opts.password) body["password"] = opts.password;
  const r = await fetch("/v1/auth/self-signup", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: boundedSignal(),
  });
  if (r.status === 404) return null; // self-signup disabled
  if (!r.ok) throw await apiErrorFromResponse(r);
  return readJson(r);
}
