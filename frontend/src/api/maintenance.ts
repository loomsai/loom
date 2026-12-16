// The Health page's namespace report and an operator's repairs.
import { LONG_CALL_MS, post } from "../api";
import type { Identity, RequestOpts } from "../api";

type Scope = Pick<Identity, "org" | "namespace">;

// ===== Namespace health (viewer) =====

/** Mirrors `server/memory/api/models_admin.py::MemoryHealthOutput` (the fields read). */
export interface MemoryHealth {
  live: number;
  recalled_ever: number;
  /** Live rows not recalled in the last `silent_after_days` days. */
  silent: number;
  /** The silent rows that are also older than `silent_after_days` days. */
  silent_older: number;
  silent_share: number;
  silent_after_days: number;
  staleness: {
    expiring_7d: number;
    /** The out-of-date memories: each names a PR or issue as unfinished that merged or
     *  closed after it was written. Only repositories the caller may read count. */
    event_flagged?: number;
    /** `event_flagged` is a lower bound. */
    event_flagged_lower_bound?: boolean;
    /** The out-of-date memories, newest event first, at most 50. */
    event_flagged_rows?: EventStaleSample[];
    /** Whether out-of-date checks run for each repository the memories name. */
    event_coverage?: EventCoverage[];
  };
  /** Where the coding agents saved, over the sessions closed in the window; null with
   *  no counted session, and absent from a server that does not count them. */
  store_writes?: MemoryHealthStoreWrites | null;
  /** The weekly user-correction rate; null when it could not be read (the fleet is behind,
   *  or a read failed). A server without it sends no field. */
  user_corrections?: UserCorrectionRate | null;
  /** What the answer left out, such as `memory.health: events_unread (…)` when the
   *  out-of-date memories could not be read. */
  degraded?: string[];
}

/** Mirrors `server/memory/api/models_admin.py::MemoryHealthStoreWrites`: a count is
 *  null when no session measured it. */
export interface MemoryHealthStoreWrites {
  sessions: number;
  loom: number | null;
  native: number | null;
  harness: number | null;
  /** native / (loom + native) over the sessions that measured both, 0..1. */
  native_share: number | null;
}

/** Mirrors `server/memory/api/models_admin.py::EventStaleSample`. */
export interface EventStaleSample {
  memory_key: string;
  memory_id: string;
  /** "PR #4127 merged 2026-12-09". */
  phrase: string;
  /** The memory's writer, as its actor names it. */
  by: string;
}

/** Mirrors `server/code/domain/event_coverage.py::EventCoverage`. */
export interface EventCoverage {
  /** "github.com/o/r"; "" when only its tag is known. */
  repo: string;
  /** The `repo:<10 hex>` tag; "" for an org that indexes no repository. */
  repo_tag: string;
  /** `on`: merged and closed PRs and issues are checked; `partial`: merged PRs only. */
  state: "on" | "partial" | "off";
  cause: string;
  /** Why coverage is not on, such as "PR history is off". */
  reason: string;
  /** The server setting that cures it, when one does. */
  setting: string;
  /** The fix when no setting cures it, or "nothing to do". */
  action: string;
}

/** Mirrors `models_admin.py::UserCorrectionWeek`: one ISO week of user corrections. */
export interface UserCorrectionWeek {
  week: string;
  start: string;
  turns: number;
  sessions: number;
  corrections: number;
  /** null when captures examined no user turn that week. */
  per_100_turns: number | null;
  per_session: number | null;
}

/** Mirrors `models_admin.py::UserCorrectionRate`; `weeks` oldest first. */
export interface UserCorrectionRate {
  counting: boolean;
  weeks: UserCorrectionWeek[];
}

/** POST /v1/memory.health. The window is sent on every call, so the page never shows a
 *  report read under the op's default. */
export async function getMemoryHealth(
  id: Scope,
  opts: RequestOpts & { silentAfterDays: number },
): Promise<MemoryHealth> {
  return post(
    "/v1/memory.health",
    { org: id.org, namespace: id.namespace, silent_after_days: opts.silentAfterDays },
    opts.signal,
  );
}

/** POST /v1/memory.health with `events_only`: the out-of-date memories and the coverage of
 *  the repositories they name, without the scan of every live row. */
export async function getOutOfDateMemories(id: Scope, opts: RequestOpts = {}): Promise<MemoryHealth> {
  return post("/v1/memory.health", { org: id.org, namespace: id.namespace, events_only: true }, opts.signal);
}

/** Mirrors `server/memory/api/models_calibration.py::CalibrationGetOutput` (the gates). */
export interface Calibration {
  /** Which tier answered: the namespace's, the cluster's, or the scalar settings. */
  source: string;
  embedder_model: string;
  noise_floor: number;
  abstain_threshold: number;
  conflict_threshold: number;
  duplicate_threshold: number;
}

export async function getCalibration(id: Scope, opts: RequestOpts = {}): Promise<Calibration> {
  return post("/v1/calibration.get", { org: id.org, namespace: id.namespace }, opts.signal);
}

/** One deferred memory.set_from_messages batch. */
export interface ExtractionBatch {
  queue_id: string;
  agent: string;
  status: string;
  attempts: number;
  message_count: number;
  written: number;
  last_error: string;
  enqueued_at: string | null;
}

/** The newest batches in any state; the counts cover those batches only. */
export interface ExtractionBatches {
  batches: ExtractionBatch[];
  pending: number;
  failed: number;
}

export const EXTRACTION_LIMIT = 50;

/** POST /v1/memory.extraction_status, across the namespace's agents and users. */
export async function getExtractionBatches(id: Scope, opts: RequestOpts = {}): Promise<ExtractionBatches> {
  return post(
    "/v1/memory.extraction_status",
    { org: id.org, namespace: id.namespace, agent: "*", limit: EXTRACTION_LIMIT },
    opts.signal,
  );
}

/** One user correction (`models_user_corrections.py::UserCorrectionEvent`, the fields read). */
export interface UserCorrectionEvent {
  event_id: string;
  observed_at: string;
  subject: string;
  claim: string;
  instruction: string;
  memory_key: string;
  dismissed: boolean;
}

/** `memory.user_corrections.list`'s answer (the fields read). */
export interface UserCorrectionList {
  counting: boolean;
  shown: "own" | "all" | "totals";
  events: UserCorrectionEvent[];
}

export const USER_CORRECTIONS_LIMIT = 50;

/** POST /v1/memory.user_corrections.list: the caller's own corrections, newest first. */
export async function listUserCorrections(id: Scope, opts: RequestOpts = {}): Promise<UserCorrectionList> {
  return post(
    "/v1/memory.user_corrections.list",
    { org: id.org, namespace: id.namespace, scope: "mine", limit: USER_CORRECTIONS_LIMIT },
    opts.signal,
  );
}

/** POST /v1/memory.user_corrections.dismiss for one event of the caller's. */
export async function dismissUserCorrection(
  id: Scope,
  eventId: string,
): Promise<{ dismissed: number; reason: string }> {
  return post("/v1/memory.user_corrections.dismiss", { org: id.org, namespace: id.namespace, event_id: eventId });
}

// ===== Repairs (namespace admin) =====

export interface ExpirySweep {
  scanned: number;
  tombstoned: number;
  demoted: number;
  anonymized: number;
  locked_skipped: number;
  /** What the pass could not do (`scan:`, `insert:`, `mirror:`); empty when it all landed. */
  failures: string[];
}

export const SWEEP_LIMIT = 500;

/** POST /v1/memory.sweep_expired: the expiry worker's pass, now, for this namespace. */
export async function sweepExpired(id: Scope, dryRun: boolean): Promise<ExpirySweep> {
  return post("/v1/memory.sweep_expired", {
    org: id.org,
    namespace: id.namespace,
    dry_run: dryRun,
    limit: SWEEP_LIMIT,
  });
}

export const REEMBED_LIMIT = 200;

/** POST /v1/memory.reindex: re-embed up to REEMBED_LIMIT memories with no vector of the current model, below `cursor`. */
export async function reembedMemories(
  id: Scope,
  cursor?: string,
): Promise<{ processed: number; left_out: number; target_model: string; next_cursor: string | null }> {
  // A page with texts the provider refuses is split until each is alone, which can outlast the 60 s default.
  return post(
    "/v1/memory.reindex",
    { org: id.org, namespace: id.namespace, limit: REEMBED_LIMIT, cursor },
    AbortSignal.timeout(LONG_CALL_MS),
  );
}

/** POST /v1/facts.expire_by_adapter: tombstone the graph facts one extractor emitted. */
export async function expireAdapterFacts(
  id: Scope,
  adapter: string,
): Promise<{ expired_triples: number; expired_triple_memories: number }> {
  return post("/v1/facts.expire_by_adapter", { org: id.org, namespace: id.namespace, adapter_name: adapter });
}

/** A memory a required regression suite holds. Mirrors
 *  `server/memory/api/models_common.py::ChecksHeld` (what the panel shows). */
export interface ChecksHeld {
  memory_key: string;
  suite: string;
  revision: number;
  /** "" for a token narrowed below the namespace. */
  state?: string;
  /** "" for a memory graded `high`. */
  content_sha256?: string;
}

/** Mirrors `server/identity/api/models.py::NamespaceRollbackOutput` (the counts, and
 *  the reinstated memories a required regression suite holds). A server that answers
 *  no `held` holds none. */
export interface Rollback {
  reinstate: number;
  remove: number;
  truncated: boolean;
  /** Up to 20 of the planned moves, each naming its key. */
  sample?: { memory_key: string }[];
  held?: ChecksHeld[];
  held_total?: number;
}

/** POST /v1/namespace.rollback: every memory head back to its version at `asOf` (ISO). */
export async function rollbackNamespace(id: Scope, asOf: string, dryRun: boolean): Promise<Rollback> {
  return post("/v1/namespace.rollback", { org: id.org, namespace: id.namespace, as_of: asOf, dry_run: dryRun });
}

/** POST /v1/namespace.snapshot: the namespace's curated state as one JSON payload. */
export async function snapshotNamespace(id: Scope): Promise<Record<string, unknown>> {
  return post("/v1/namespace.snapshot", { org: id.org, namespace: id.namespace });
}

/** POST /v1/namespace.restore: a snapshot payload into `target`. A snapshot already
 *  restored there answers `restored: false`. */
export async function restoreNamespace(
  org: string,
  target: string,
  payload: unknown,
): Promise<{ restored: boolean; counts: { memories: number; erased_skipped: number } }> {
  return post("/v1/namespace.restore", { org, target_namespace: target, payload });
}

// ===== Projection failures (org admin) =====

/** Mirrors `server/insights/api/models_ops.py::ProjectionFailureRow`. */
export interface ProjectionFailure {
  failure_id: string;
  namespace: string;
  projection: string;
  source_operation: string;
  memory_keys: string[];
  error_type: string;
  error_message: string;
  created_at: string | null;
}

export const FAILURE_LIST_LIMIT = 100;

/** The projection failure ops take an optional namespace: with none picked they read and
 *  retry the org's, so a blank one is left out rather than sent. */
const namespaceIfPicked = (id: Scope) => (id.namespace ? { namespace: id.namespace } : {});

export async function listProjectionFailures(
  id: Scope,
  opts: RequestOpts = {},
): Promise<{ rows: ProjectionFailure[] }> {
  return post(
    "/v1/ops.projection_failures.list",
    { org: id.org, ...namespaceIfPicked(id), limit: FAILURE_LIST_LIMIT },
    opts.signal,
  );
}

/** Mirrors `server/insights/api/models_ops.py::ProjectionFailureRetryRow`. `reason` says
 *  why a row was given up on or not retried: `pending` (too new, or the org is under
 *  erasure) and `model_calls_held` wait for a later pass, `unsupported_projection` has no
 *  retry. `error` is set when a retry failed again. */
export interface ProjectionRetry {
  failure_id: string;
  projection: string;
  retried: boolean;
  resolved: boolean;
  abandoned: boolean;
  reason: string;
  error: string;
}

export const RETRY_LIMIT = 50;

export async function retryProjectionFailures(
  id: Scope,
): Promise<{ results: ProjectionRetry[]; retried: number; resolved: number; abandoned: number }> {
  return post("/v1/ops.projection_failures.retry", { org: id.org, ...namespaceIfPicked(id), limit: RETRY_LIMIT });
}

export async function resolveProjectionFailures(org: string, ids: string[]): Promise<{ resolved: number }> {
  return post("/v1/ops.projection_failures.resolve", { org, failure_ids: ids });
}
