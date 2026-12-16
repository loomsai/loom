// The conflict rows and their keys, behind the `api.ts` barrel. The Review queue, the
// Memories page and the memory drawer call them; the count the sidebar polls (`countReview`)
// stays in `api.ts`, and the decision on a conflict is in `api/review.ts`.
import { post } from "../api";
import type { ConflictRow, Identity, RequestOpts } from "../api";

export async function listConflicts(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit?: number; before_version?: number } & RequestOpts = {},
): Promise<{ rows: ConflictRow[]; next_before_version: number | null }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit || 50,
  };
  if (opts.before_version) body["before_version"] = opts.before_version;
  return post("/v1/conflicts.list", body, opts.signal);
}

/** The conflicted memory keys of a namespace, for the cards' chips
 *  — the same operation with `keys_only`, one FINAL read of the key columns and no value
 *  column. */
export async function conflictKeys(id: Pick<Identity, "org" | "namespace">, opts: RequestOpts = {}): Promise<string[]> {
  const r = await post<{ keys?: string[] | null }>(
    "/v1/conflicts.list",
    { org: id.org, namespace: id.namespace, keys_only: true },
    opts.signal,
  );
  return r.keys ?? [];
}
