// A namespace's grant writes behind the `api.ts` barrel: the members dialog and a
// repository's Access tab call them. The grant reads the shell makes stay in `api.ts`.
import { post } from "../api";
import type { GrantRole, Identity } from "../api";

export async function createGrant(
  id: Pick<Identity, "org" | "namespace">,
  subject: string,
  role: GrantRole,
  /** The server refuses a create below the subject's current role (409
   *  GRANT_WOULD_DOWNGRADE) unless `replace` is set. Only the explicit "change role"
   *  control passes it; "add member" never does, so re-adding an existing admin as writer
   *  cannot demote them. */
  opts: { replace?: boolean } = {},
): Promise<unknown> {
  return post("/v1/grants.create", {
    org: id.org,
    namespace: id.namespace,
    subject,
    role,
    granted_by: "dashboard",
    ...(opts.replace ? { replace: true } : {}),
  });
}

export async function revokeGrant(
  id: Pick<Identity, "org" | "namespace">,
  subject: string,
): Promise<{ revoked: boolean }> {
  return post<{ revoked: boolean }>("/v1/grants.revoke", {
    org: id.org,
    namespace: id.namespace,
    subject,
  });
}

export async function approveGrant(
  id: Pick<Identity, "org" | "namespace">,
  subject: string,
  decision: "approve" | "reject" = "approve",
  /** Approve with a different role than was asked for (a maintainer request answered as reader). Omit = as asked. */
  role?: GrantRole,
): Promise<{ decision: string; role: GrantRole | null }> {
  const body: Record<string, unknown> = { org: id.org, namespace: id.namespace, subject, decision };
  if (role) body.role = role;
  return post("/v1/grants.approve", body);
}
