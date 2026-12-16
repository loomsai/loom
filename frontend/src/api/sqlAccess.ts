// The `insights.sql_access` client, imported from here rather than through the `api.ts`
// barrel: only the namespace settings dialog and a namespace row's menu call it.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** How a grant covers the namespace: a row that names it, one for every namespace of the
 *  organization, or one for the whole deployment. */
export type SqlAccessScope = "namespace" | "organization" | "deployment";

/** One SQL user whose grant covers the namespace. */
export interface SqlAccessGrant {
  /** The SQL user's name; null for a caller who does not administer the namespace. */
  user: string | null;
  /** The views it holds, by their short names; null when its grants were not read. */
  views: string[] | null;
  scope: SqlAccessScope;
  /** When the row that covers the namespace was last written. */
  updated_at: string;
}

export interface SqlAccess {
  grants: SqlAccessGrant[];
  total: number;
  /** More SQL users are granted than the answer lists. */
  truncated: boolean;
  /** The users' views were not read: every entry's `views` is null. */
  views_unread: boolean;
  /** The SQL views leave the namespace out, so no SQL user reads it. */
  restricted: boolean;
  /** Only the server's repository configuration restricts it; the views still serve it. */
  restricted_in_configuration_only: boolean;
  /** The answer in the server's words. */
  statement: string;
}

/** The SQL users whose grant covers a namespace (`insights.sql_access`). */
export async function sqlAccess(id: Pick<Identity, "org" | "namespace">, opts: RequestOpts = {}): Promise<SqlAccess> {
  return post<SqlAccess>("/v1/insights.sql_access", { org: id.org, namespace: id.namespace }, opts.signal);
}
