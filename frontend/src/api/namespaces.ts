// Finding, joining and leaving a namespace, its guide and its taxonomy, behind the `api.ts`
// barrel.
// The namespace reads the shell makes (`listMine`, `markNamespaceSeen`) stay in `api.ts`.
import { getJson, post } from "../api";
import type {
  BrowseEntry,
  GuideRevision,
  GuideSaveResult,
  JoinResponse,
  NamespaceGuide,
  RequestOpts,
  SharingSummary,
} from "../api";

/** Where the caller's own memories go across the namespaces they hold a grant on (Flow). */
export async function getMySharingSummary(opts: RequestOpts = {}): Promise<SharingSummary> {
  return getJson<SharingSummary>("/v1/me/sharing-summary", opts);
}

export async function browseNamespaces(
  org: string,
  opts: { query?: string; limit?: number; kinds?: string[]; includeClosed?: boolean } & RequestOpts = {},
): Promise<BrowseEntry[]> {
  const body: Record<string, unknown> = { org };
  if (opts.query) body["query"] = opts.query;
  if (opts.limit) body["limit"] = opts.limit;
  if (opts.kinds && opts.kinds.length) body["kinds"] = opts.kinds;
  if (opts.includeClosed) body["include_closed"] = true;
  const r = await post<{ rows: BrowseEntry[] }>("/v1/namespace.browse", body, opts.signal);
  return r.rows;
}

/** The guide's revisions, newest first, the current one among them. */
export async function guideHistory(
  org: string,
  namespace: string,
  limit: number,
  opts: RequestOpts = {},
): Promise<GuideRevision[]> {
  const r = await post<{ revisions: GuideRevision[] }>(
    "/v1/namespace.guide_history",
    { org, namespace, limit },
    opts.signal,
  );
  return r.revisions;
}

/** The current guide, the past `revision` asked for, or with `knownAsOf` the revision that
 *  was current at that record time: `found` is false for one that cleared the guide or
 *  is not recorded. */
export async function getNamespaceGuide(
  org: string,
  namespace: string,
  opts: { revision?: number; knownAsOf?: string } & RequestOpts = {},
): Promise<NamespaceGuide> {
  const body = {
    org,
    namespace,
    ...(opts.revision ? { revision: opts.revision } : {}),
    ...(opts.knownAsOf ? { known_as_of: opts.knownAsOf } : {}),
  };
  return post<NamespaceGuide>("/v1/namespace.guide_get", body, opts.signal);
}

export async function saveNamespaceGuide(
  org: string,
  namespace: string,
  edit: { content: string; summary?: string; note: string; expected_revision: number },
): Promise<GuideSaveResult> {
  return post<GuideSaveResult>("/v1/namespace.guide_set", { org, namespace, ...edit });
}

/** Join a namespace, or ask to: the reply says whether the caller is in or waits. Every join
 *  goes through `joinMembership`. */
export async function joinNamespace(
  org: string,
  namespace: string,
  opts: { role?: "viewer" | "writer" | "admin" } = {},
): Promise<JoinResponse> {
  const body: Record<string, unknown> = { org, namespace };
  if (opts.role) body.role = opts.role;
  return post<JoinResponse>("/v1/namespace.join", body);
}

/** Withdraw the caller's own pending request. A member's request for a higher role clears
 *  pending_role and keeps their grant; a request with no grant beside it revokes the row.
 *  Every withdraw goes through `withdrawRequest`. */
export async function cancelNamespaceRequest(
  org: string,
  namespace: string,
): Promise<{ cancelled: boolean; namespace: string; cleared_role: string | null; cancelled_at: string | null }> {
  return post("/v1/namespace.cancel_request", { org, namespace });
}

/** Give up the caller's own membership of a namespace (their grant is
 *  revoked; nothing else changes). Every leave goes through `leaveMembership`. */
export async function leaveNamespace(org: string, namespace: string): Promise<{ left: boolean; namespace: string }> {
  return post("/v1/namespace.leave", { org, namespace });
}

export interface TaxonomyEntry {
  value: string;
  count: number;
}
export interface TaxonomyCommunity {
  community_id: number;
  label: string;
  size: number;
  top_entities: string[];
}
export interface TaxonomyResponse {
  tags: TaxonomyEntry[];
  entities: TaxonomyEntry[];
  memory_types: TaxonomyEntry[];
  memory_count: number;
  communities: TaxonomyCommunity[];
  communities_computed_at: string;
}

export async function getTaxonomy(
  id: { org: string; namespace: string },
  opts: { top_n_tags?: number; top_n_entities?: number; top_n_communities?: number } & RequestOpts = {},
): Promise<TaxonomyResponse> {
  return post<TaxonomyResponse>(
    "/v1/namespace.taxonomy",
    {
      org: id.org,
      namespace: id.namespace,
      top_n_tags: opts.top_n_tags ?? 20,
      top_n_entities: opts.top_n_entities ?? 40,
      top_n_communities: opts.top_n_communities ?? 12,
    },
    opts.signal,
  );
}
