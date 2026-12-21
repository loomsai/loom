// The Review queue's conflict decisions, and its duplicate, proposal and revision reads and
// decisions.
import { LONG_CALL_MS, post } from "../api";
import type { Identity, MemoryStage, RequestOpts, ReviewCounts } from "../api";

export type Scope = Pick<Identity, "org" | "namespace">;

/** The open conflicts a count says wait, as a person counts them, or the conflicted rows
 *  from a replica a release behind, which answers no `open_conflicts`; null when it says
 *  neither. */
export const openConflicts = (r: Pick<ReviewCounts, "total" | "open_conflicts">): number | null =>
  r.open_conflicts ?? r.total ?? null;

// ===== Conflicts (the decisions, and the pairs allowed to differ) =====

export type ResolveDecision = "revise" | "contract" | "allow";

export interface AllowlistRow {
  memory_key_a: string;
  memory_key_b: string;
  allowed_at: string;
  allowed_by: string;
  reason: string;
  /** True when the exception applies only to the two texts it was allowed for. Absent
   *  from a server that keeps every exception by key, which applies to any text. */
  bound?: boolean;
}

export async function listAllowlist(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit?: number } & RequestOpts = {},
): Promise<{ rows: AllowlistRow[] }> {
  return post(
    "/v1/conflicts.allowlist_list",
    {
      org: id.org,
      namespace: id.namespace,
      limit: opts.limit || 100,
    },
    opts.signal,
  );
}

export async function removeAllowlist(
  id: Pick<Identity, "org" | "namespace">,
  memory_key_a: string,
  memory_key_b: string,
  opts: { reason?: string; removed_by?: string } = {},
): Promise<{ removed: boolean }> {
  return post("/v1/conflicts.allowlist_remove", {
    org: id.org,
    namespace: id.namespace,
    memory_key_a,
    memory_key_b,
    reason: opts.reason ?? "",
    removed_by: opts.removed_by ?? "",
  });
}

export interface ResolverAcceptItem {
  memory_id: string;
  peer_id: string;
  memory_sha256: string;
  peer_sha256: string;
}

export interface ResolverAcceptResult {
  memory_id: string;
  peer_id: string;
  status: "resolved" | "stale" | "failed";
  reason?: string;
}

/** Accept a bounded batch of reviewed decisions: each `memory_id` supersedes its `peer_id`. */
export async function acceptResolverSuggestions(
  id: Pick<Identity, "org" | "namespace">,
  items: ResolverAcceptItem[],
  opts: RequestOpts = {},
): Promise<{
  results: ResolverAcceptResult[];
  requested: number;
  resolved: number;
  stale: number;
  failed: number;
}> {
  return post("/v1/conflicts.bulk_accept", { org: id.org, namespace: id.namespace, items }, opts.signal);
}

export async function resolveConflict(
  id: Pick<Identity, "org" | "namespace">,
  memory_id: string,
  decision: ResolveDecision,
  opts: { peer_id?: string; reason?: string; resolved_by?: string } = {},
): Promise<{
  resolved: boolean;
  affected_memory_ids: string[];
  /** The namespace's conflicted rows, and its open conflicts as a person counts them, after the
   *  writes (`openConflicts`); null when nothing was resolved or the count failed. */
  total?: number | null;
  open_conflicts?: number | null;
}> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    memory_id,
    decision,
    reason: opts.reason ?? "",
    resolved_by: opts.resolved_by ?? "",
  };
  if (opts.peer_id) body["peer_id"] = opts.peer_id;
  return post("/v1/conflicts.resolve", body);
}

// ===== Duplicate memories (the dedup worker's pairs) =====

/** How many clusters each duplicate list asks for: the largest first. */
export const DUPLICATE_LIST_LIMIT = 50;

/** The fields of `server/memory/api/models_graph.py::_DedupCluster` the tab reads. */
export interface MemoryDuplicateCluster {
  canonical_id: string;
  canonical_key: string;
  canonical_agent: string;
  dup_count: number;
  duplicates: { memory_id: string; memory_key: string; agent: string }[];
}

export async function listMemoryDuplicates(
  id: Scope,
  opts: RequestOpts = {},
): Promise<{ clusters: MemoryDuplicateCluster[] }> {
  return post(
    "/v1/memory.dedup_list",
    { org: id.org, namespace: id.namespace, limit: DUPLICATE_LIST_LIMIT },
    opts.signal,
  );
}

export type MemoryDuplicateDecision = "keep_canonical" | "keep_duplicate" | "keep_both";

/** POST /v1/memory.dedup_resolve: settles one pair; the server asks for the canonical key
 *  again as its confirmation. */
export async function resolveMemoryDuplicate(
  id: Scope,
  cluster: MemoryDuplicateCluster,
  duplicateId: string,
  decision: MemoryDuplicateDecision,
): Promise<{ canonical_tombstoned: boolean; duplicate_tombstoned: boolean }> {
  return post("/v1/memory.dedup_resolve", {
    org: id.org,
    namespace: id.namespace,
    canonical_id: cluster.canonical_id,
    duplicate_id: duplicateId,
    decision,
    confirm_canonical_key: cluster.canonical_key,
  });
}

/** The fields of `server/memory/api/models_graph.py::MemoryDedupCollapseOutput` the tab reads. */
export interface DuplicateCollapse {
  /** Search rows of duplicates still marked as live; a run marks them `duplicate`. */
  mirror_stale: number;
  restamped: number;
  truncated: boolean;
}

/** The most duplicate pairs one `memory.dedup_collapse` reads (the op's own maximum); it
 *  reads the same first pairs every call. */
export const COLLAPSE_PAIRS = 5000;

/** POST /v1/memory.dedup_collapse: marks the search rows of duplicates `duplicate`, so search
 *  skips them; no model call, and no value, key or memory changes. `dryRun` counts them. */
export async function collapseMemoryDuplicates(id: Scope, dryRun: boolean): Promise<DuplicateCollapse> {
  return post("/v1/memory.dedup_collapse", {
    org: id.org,
    namespace: id.namespace,
    dry_run: dryRun,
    limit: COLLAPSE_PAIRS,
  });
}

/** POST /v1/memory.resolve_orphan_duplicates: duplicates whose canonical is gone come back. */
export async function repairOrphanDuplicates(
  id: Scope,
  dryRun: boolean,
): Promise<{ candidates: number; reactivated: number }> {
  return post("/v1/memory.resolve_orphan_duplicates", { org: id.org, namespace: id.namespace, dry_run: dryRun });
}

/** How many of the agent's newest eligible memories a preview reads, and how old one must be. */
export const CONSOLIDATE_READ = 200;
// The preview's note says "the last hour": change both together.
export const CONSOLIDATE_MIN_AGE_SECONDS = 3600;
/** The most clusters one `memory.consolidate_apply` takes (the op's own maximum). */
export const CONSOLIDATE_APPLY_MAX = 50;

/** One memory of a previewed cluster (`models_admin.py::ConsolidateMember`). */
export interface ConsolidationMember {
  memory_key: string;
  memory_id: string;
  content_sha256: string;
  /** The start of the memory's text; `value_truncated` when the server cut it. */
  value: string;
  value_truncated: boolean;
}

/** One previewed cluster (`models_admin.py::MemoryConsolidateResult`). */
export interface ConsolidationCluster {
  /** What `memory.consolidate_apply` takes to write the cluster as previewed. Absent,
   *  with `members`, from a server a release behind. */
  cluster_hash?: string;
  canonical_key: string;
  canonical_value: string;
  merged_keys: string[];
  cluster_size: number;
  members?: ConsolidationMember[];
}

/** The fields of `models_admin.py::MemoryConsolidateOutput` the tab reads. */
export interface ConsolidationPreview {
  /** One entry per cluster the model merged. */
  consolidated: ConsolidationCluster[];
  examined: number;
  clusters_found: number;
  clusters_failed: number;
  clusters_refused_lossy: number;
  /** Clusters left alone because a required regression suite covers one of their keys. */
  clusters_checks_required?: number;
}

/** One cluster's answer (`models_admin.py::ConsolidateApplyResult`). */
export interface ConsolidationApplyResult {
  cluster_hash: string;
  status: string;
  reason: string;
  canonical_key: string;
  retired_keys: string[];
}

/** POST /v1/memory.consolidate as a dry run: one model call per cluster of near-duplicate
 *  memories of one agent, those that belong to `userId` or, when it is empty, to no user;
 *  nothing is written. */
export async function consolidateMemories(id: Scope, agent: string, userId: string): Promise<ConsolidationPreview> {
  // One model call per cluster runs inside the call: the long bound, so a slow preview is
  // not reported as failed while it goes on.
  return post(
    "/v1/memory.consolidate",
    {
      org: id.org,
      namespace: id.namespace,
      agent,
      // Sent only when named: the server reads an absent user as none.
      ...(userId ? { user_id: userId } : {}),
      limit: CONSOLIDATE_READ,
      min_age_seconds: CONSOLIDATE_MIN_AGE_SECONDS,
      dry_run: true,
    },
    AbortSignal.timeout(LONG_CALL_MS),
  );
}

/** POST /v1/memory.consolidate_apply: writes previewed clusters as previewed, with no
 *  model call. Each goes back with its hash, key, text and members; a member's text stays
 *  here. `userId` is the user the clusters were previewed for, empty for none: the server
 *  skips a cluster sent under another. */
export async function consolidateApply(
  id: Scope,
  agent: string,
  clusters: ConsolidationCluster[],
  userId: string,
): Promise<{ clusters: ConsolidationApplyResult[] }> {
  // The server works on one call for most of a minute, which the default bound cuts close.
  return post(
    "/v1/memory.consolidate_apply",
    {
      org: id.org,
      namespace: id.namespace,
      agent,
      ...(userId ? { user_id: userId } : {}),
      clusters: clusters.map((c) => ({
        cluster_hash: c.cluster_hash,
        canonical_key: c.canonical_key,
        canonical_value: c.canonical_value,
        members: (c.members ?? []).map((m) => ({
          memory_key: m.memory_key,
          memory_id: m.memory_id,
          content_sha256: m.content_sha256,
        })),
      })),
    },
    AbortSignal.timeout(LONG_CALL_MS),
  );
}

/** POST /v1/memory.agents_list: the agents that wrote into the namespace. */
export async function listMemoryAgents(id: Scope, opts: RequestOpts = {}): Promise<string[]> {
  const r = await post<{ agents: string[] }>(
    "/v1/memory.agents_list",
    { org: id.org, namespace: id.namespace },
    opts.signal,
  );
  return r.agents ?? [];
}

// ===== Duplicate documents =====

export interface DocumentDuplicateCluster {
  content_sha256: string;
  doc_count: number;
  docs: { doc_id: string; source_uri: string; title: string; ingested_at: string }[];
}

export async function listDocumentDuplicates(
  id: Scope,
  opts: RequestOpts = {},
): Promise<{ doc_clusters: DocumentDuplicateCluster[] }> {
  return post(
    "/v1/knowledge.dedup_list",
    { org: id.org, namespace: id.namespace, limit: DUPLICATE_LIST_LIMIT },
    opts.signal,
  );
}

/** POST /v1/knowledge.dedup_resolve: `duplicateUri` is superseded by `canonicalUri`. */
export async function retireDocumentDuplicate(id: Scope, canonicalUri: string, duplicateUri: string): Promise<unknown> {
  return post("/v1/knowledge.dedup_resolve", {
    org: id.org,
    namespace: id.namespace,
    canonical_uri: canonicalUri,
    duplicate_uri: duplicateUri,
    decision: "keep_canonical",
    confirm_duplicate_uri: duplicateUri,
  });
}

// ===== Proposals (facts on trial) =====

/** One reason for a proposal's advice: the server's code, and the words every client shows. */
export interface ProposalAdviceReason {
  code: string;
  title: string;
}

/** The fields of `server/memory/api/models_proposals.py::MemoryProposal` the tab reads. */
export interface MemoryProposal {
  content_sha256: string;
  memory_key: string;
  memory_id: string;
  agent: string;
  /** Who proposed it (`human:<subject>`, `process:<subject>` or a pipeline's actor); absent
   *  from a server a release behind. */
  actor?: string;
  /** "" for a high row: its value is read by key. */
  value_preview: string;
  sensitivity: "" | "low" | "medium" | "high";
  created_at: string;
  graded_passes: number;
  graded_fails: number;
  /** Graded runs that relied on the key and started before the proposal's current text was
   *  written; they count toward neither number above. Absent from a server a release
   *  behind, whose two numbers count every run that named the key. */
  graded_set_aside?: number;
  /** By the policy thresholds: `accept` = enough passes for a person to review, `reject` = at the fail limit. */
  ready: "" | "accept" | "reject";
  /** `ready` with `accept` emptied by a blocker: advice, not a decision. Absent from a
   *  server a release behind. */
  advice?: "" | "accept" | "reject";
  /** Why, in the server's order and words; absent from a server a release behind. */
  advice_reasons?: ProposalAdviceReason[];
  /** The facts it contradicted while on trial: accepted, it waits in Conflicts. */
  conflict_with?: string[];
  /** The state of the regression suite that covers the key, for this content. Null when no
   *  suite covers the key or the server could not read the checks; absent from a server a
   *  release behind. */
  checks?: SuiteChecks | null;
  /** The namespace a copy rule's run copied the text from; "" for a proposal no rule's run
   *  wrote and for a source the caller does not read, and absent from a server a release
   *  behind. */
  copied_from?: string;
  /** `<rule_id>@<revision>` of the copy rule whose run wrote the text; "" for a proposal no
   *  rule's run wrote, and set without `copied_from` for a source the caller does not read. */
  copy_rule?: string;
  /** The proposal's citations as the server checked them for this caller on this read.
   *  Null for a proposal that cites nothing; absent from a server a release behind. */
  citation_check?: ProposalCitationCheck | null;
  /** Where the writer said the text came from and whether this caller can read it now;
   *  absent from a server a release behind. */
  source?: ProposalSource | null;
  /** Up to five other keys, in key order, under which a pending proposal this caller can
   *  read holds the same stored text; absent from a server a release behind. */
  same_text_keys?: string[];
  /** How many other keys hold the same text, also past the ones listed; absent from a
   *  server a release behind. */
  same_text_total?: number;
  /** On a session memory, where the namespace is the caller's own: the memories a keep of it
   *  replaces, at most five; `replaces_total` counts them all. Absent from a server a release
   *  behind. */
  replaces?: ReplacedMemory[];
  replaces_total?: number;
  /** How many memories an accept flags as conflicting beside it. Absent from a server a
   *  release behind, where the `conflict_with` count stands for it. */
  flagged_total?: number;
  /** Who said it, from its role tags: `user`, `assistant`, `mixed`, or "" for a row with none.
   *  Absent from a server a release behind. */
  said_by?: string;
  /** `undecided` for an idea put forward in a session that no person decided. Absent from a
   *  server a release behind. */
  stage?: MemoryStage;
}

/** The fields of `server/memory/api/models_proposals.py::ReplacedMemory` the tab reads: a
 *  memory a keep of a session memory replaces. */
export interface ReplacedMemory {
  memory_id: string;
  /** The first 400 characters of its text; "" for a sensitive memory. */
  value_preview: string;
  /** Pinned, locked or a definition: a keep leaves it beside the kept memory, flagged as a
   *  conflict, instead of replacing it. */
  by_edit: boolean;
}

/** `server/memory/api/models_proposals.py::ProposalSource`: the source a proposal's writer
 *  stated, which the server stores and does not verify. `refs` holds ids only for
 *  `readable`; `unavailable` covers a source that does not exist and one the caller may
 *  not read; "" is a state the server could not read. */
export interface ProposalSource {
  source_class: string;
  kind: string;
  refs: string[];
  state: "readable" | "unavailable" | "none" | "not_recorded" | "";
}

/** The fields of `server/memory/api/models_proposals.py::ProposalCitationCheck` the tab
 *  reads. A proposal no check read answers `checked: false` with no count: `reason` is
 *  `over_budget` for one past the citations a page's check takes. */
export interface ProposalCitationCheck {
  checked: boolean;
  reason?: string;
  /** The citations by verdict: `found`, `not_in_cited_revision`, `unchecked`. */
  verdict_counts?: Record<string, number>;
  /** The citations by each reason that occurred. */
  reason_counts?: Record<string, number>;
  /** One entry per cited document the caller can read; any other is counted, not named.
   *  `verdict` is that of the quotes checked on this read; `missed` counts the quotes not
   *  found when the proposal was written, which are counted as not in the cited revision. */
  documents?: {
    namespace?: string;
    key: string;
    revision: number;
    verdict: string;
    reason?: string;
    missed?: number;
  }[];
}

/** `server/memory/api/models_proposals.py::ProposalChecks`: the covering suite, its current
 *  revision, the state of the proposal's content under it, and the deciding result set's
 *  cases by outcome. */
export interface SuiteChecks {
  suite: string;
  revision: number;
  /** `satisfied`, `failed`, `missing` or `outdated`; a later server may send another word. */
  state: string;
  passed: number;
  failed: number;
  unavailable: number;
  /** The current revision's cases whose pinned evidence changed or is gone, left out of
   *  the counts, with or without a deciding set; absent from a server a release behind. */
  drifted?: number;
  /** Whether an accept needs the checks satisfied; absent from a server a release behind. */
  required?: boolean;
}

/** One key's outcome, the fields of
 *  `server/memory/api/models_proposals.py::MemoryProposalDecision` the tab reads. */
export interface ProposalDecision {
  memory_key: string;
  decided: boolean;
  /** The row's status after the call. */
  status: string;
  /** Why the key was left as it is, as the server's sentence; "" when decided. */
  reason: string;
  /** The same as one word of a closed set; absent from a server a release behind. */
  code?: string;
  /** The row decided or judged, which for a key with no pending proposal is the key's
   *  newest row; "" when the key named none, and absent from a server a release behind. */
  memory_id?: string;
  /** The accepted row's citations as the server checked them after the decision; null for
   *  a rejection, a key left undecided and a row that cites nothing, and absent from a
   *  server a release behind. */
  citation_check?: ProposalCitationCheck | null;
}

/** How many proposals the Review queue asks for, from one end of the queue. */
export const PROPOSAL_LIST_LIMIT = 100;

/** The end of the queue a proposal list starts from. */
export type ProposalOrder = "newest" | "oldest";

/** POST /v1/memory.proposals: the newest pending proposals, with `order: "oldest"` the ones
 *  that waited longest, with `keys` only those under these keys, and with `mine` only the
 *  session memories waiting for the caller's review. `cursor` is the `next_cursor` of the
 *  answer before, asked with the same order, keys and `mine`, and reads the page after it;
 *  an answer without `next_cursor` ended the queue. A server a release behind lists every
 *  proposal newest first, names `memory_keys`, `order`, `cursor` and `mine` in
 *  `ignored_args` and answers no cursor. `degraded` names what the server could not read
 *  for this answer. `legend` is one line explaining the labels this page's proposals carry,
 *  its parts joined by "; "; "" when none carries one, and absent from a server a release
 *  behind. */
export async function listProposals(
  id: Scope,
  opts: RequestOpts & { keys?: string[]; order?: ProposalOrder; cursor?: string; mine?: boolean } = {},
): Promise<{
  proposals: MemoryProposal[];
  total: number;
  next_cursor?: string;
  ignored_args?: string[];
  degraded?: string[];
  legend?: string;
}> {
  return post(
    "/v1/memory.proposals",
    {
      org: id.org,
      namespace: id.namespace,
      limit: PROPOSAL_LIST_LIMIT,
      ...(opts.keys ? { memory_keys: opts.keys } : {}),
      // The default order is sent as no field, which every server lists the same.
      ...(opts.order === "oldest" ? { order: opts.order } : {}),
      // The first page is asked with no field, so no server names one it ignored.
      ...(opts.cursor ? { cursor: opts.cursor } : {}),
      // Every proposal is asked with no field, as the default order is.
      ...(opts.mine ? { mine: true } : {}),
    },
    opts.signal,
  );
}

/** POST /v1/memory.proposal_decide. `approvedSha256` names, per key, the hash served with
 *  the text the reviewer read, or for a reopen the hash it was rejected with; `reason` is
 *  kept on each rejected fact. The answer holds one result per key. */
export async function decideProposals(
  id: Scope,
  keys: string[],
  decision: "accept" | "reject" | "reopen",
  approvedSha256: Record<string, string> = {},
  reason = "",
): Promise<{ decided: number; results: ProposalDecision[] }> {
  return post("/v1/memory.proposal_decide", {
    org: id.org,
    namespace: id.namespace,
    memory_keys: keys,
    decision,
    ...(Object.keys(approvedSha256).length > 0 ? { approved_sha256: approvedSha256 } : {}),
    ...(decision === "reject" && reason ? { reason } : {}),
  });
}

// ===== Revision suggestions for a conflict =====

export interface RevisionSuggestion {
  decision: "revise" | "contract" | "allow";
  rationale: string;
}

/** POST /v1/conflicts.propose_revision: what to do about a conflict with all its peers,
 *  changing nothing. */
export async function proposeRevision(
  id: Scope,
  memoryId: string,
): Promise<{ found: boolean; suggestions: RevisionSuggestion[] }> {
  return post("/v1/conflicts.propose_revision", { org: id.org, namespace: id.namespace, memory_id: memoryId });
}
