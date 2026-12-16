// The schema check clients, imported from here rather than through the `api.ts` barrel: only
// the Schema check section of a document's preview and of the memory drawer, and the Review
// queue's Schema checks tab, call them.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type { ItemTarget } from "./stewardship";

/** One column the content depends on. `type` is "" when only the column must exist. */
export interface SchemaCheckObject {
  database: string;
  table: string;
  column: string;
  type?: string;
}

/** One declared object a run found not as declared. */
export interface SchemaCheckFinding {
  database: string;
  table: string;
  column: string;
  finding: string;
  /** The declared type; "" declares only that the column exists. */
  expected?: string;
  /** The column's type on the source, set when the type changed. */
  live_type?: string;
}

/** One run of a check: what the source said of the declared objects. */
export interface SchemaCheckResult {
  result_id: string;
  outcome: string;
  /** Why the run could not judge; null unless `outcome` is `unable`. */
  reason?: string | null;
  checked_at: string;
  /** `<erased>` after its user was erased. */
  checked_by: string;
  /** Whether the run read the content the target holds now. */
  of_current_content: boolean;
  /** Whether the run evaluated the definition attached now. */
  of_current_definition: boolean;
  /** How many declared objects were as declared. */
  ok_count: number;
  /** The declared objects that were not. */
  findings?: SchemaCheckFinding[];
}

/** The check attached to a target. `state` is derived by the server on every read. */
export interface SchemaCheckItem {
  target_kind: "memory" | "document";
  target_key: string;
  agent?: string;
  /** The name of the registration the check names. */
  source: string;
  objects: SchemaCheckObject[];
  definition_id: string;
  defined_by: string;
  defined_at: string;
  of_current_content: boolean;
  state: string;
  /** The target's newest result, the one a judged `state` is the outcome of; null when
   *  the target was never run. */
  last_result?: { result_id: string } | null;
}

export interface SchemaCheckRead {
  /** False for a target with no attached check. */
  found: boolean;
  item?: SchemaCheckItem | null;
  /** The target's results, newest first. */
  results?: SchemaCheckResult[];
  /** The `before` of the next page; null when no older result exists. */
  next_before?: string | null;
}

export interface SchemaCheckRun {
  item: SchemaCheckItem;
  result: SchemaCheckResult;
}

type Scope = Pick<Identity, "org" | "namespace">;

function address(id: Scope, target: ItemTarget) {
  const scope = { org: id.org, namespace: id.namespace };
  if (target.kind === "document") return { ...scope, target_kind: "document", target_key: target.uri };
  return { ...scope, target_kind: "memory", target_key: target.key, agent: target.agent };
}

/** POST /v1/knowledge.schema_checks.get (viewer): the check attached to a shared memory or a
 *  document, its state and its results, newest first. `before` reads the page of results
 *  checked before a time, the `next_before` of the page before. */
export async function getSchemaCheck(
  id: Scope,
  target: ItemTarget,
  opts: { before?: string; limit?: number } & RequestOpts = {},
): Promise<SchemaCheckRead> {
  const page = { ...(opts.before ? { before: opts.before } : {}), ...(opts.limit ? { limit: opts.limit } : {}) };
  return post<SchemaCheckRead>("/v1/knowledge.schema_checks.get", { ...address(id, target), ...page }, opts.signal);
}

// A run may take the source read's longest deadline and the server's own statements: the
// op's own bound (`client_timeout_s`), past the 60 s every other call waits.
const RUN_TIMEOUT_MS = 135_000;

/** POST /v1/knowledge.schema_checks.run (writer): run the target's check against its source
 *  now. The answer is the stored result; a run that finds drift is a successful call. */
export async function runSchemaCheck(id: Scope, target: ItemTarget): Promise<SchemaCheckRun> {
  return post<SchemaCheckRun>(
    "/v1/knowledge.schema_checks.run",
    address(id, target),
    AbortSignal.timeout(RUN_TIMEOUT_MS),
  );
}

/** The answer of a set. `changed` is false when the stored check already says what was sent
 *  or a detach found no check; `item` is null after a detach. */
export interface SchemaCheckSet {
  changed: boolean;
  item?: SchemaCheckItem | null;
}

/** POST /v1/knowledge.schema_checks.set (admin): attach a check to the content whose hash
 *  the caller read, or replace the one attached. A hash that is not the content's any more
 *  answers 409 and writes nothing. */
export async function setSchemaCheck(
  id: Scope,
  target: ItemTarget,
  check: { ifMatchSha256: string; source: string; objects: Required<SchemaCheckObject>[] },
): Promise<SchemaCheckSet> {
  return post<SchemaCheckSet>("/v1/knowledge.schema_checks.set", {
    ...address(id, target),
    if_match_sha256: check.ifMatchSha256,
    source: check.source,
    objects: check.objects,
  });
}

/** POST /v1/knowledge.schema_checks.set (admin) with no object: detach the target's check.
 *  A detach binds no content, so it carries no hash and no source. */
export async function detachSchemaCheck(id: Scope, target: ItemTarget): Promise<SchemaCheckSet> {
  return post<SchemaCheckSet>("/v1/knowledge.schema_checks.set", { ...address(id, target), objects: [] });
}

/** A target's newest result as the list serves it: without its findings. */
export interface SchemaCheckLastResult {
  result_id: string;
  outcome: string;
  /** Why the run could not judge; null unless `outcome` is `unable`. */
  reason?: string | null;
  checked_at: string;
  /** Whether the run read the content the target holds now. */
  of_current_content: boolean;
  /** Whether the run evaluated the definition attached now. */
  of_current_definition: boolean;
}

/** An attached check as the list serves it: no declared objects and no findings. */
export interface SchemaCheckSummary {
  target_kind: "memory" | "document";
  target_key: string;
  agent?: string;
  /** The name of the registration the check names. */
  source: string;
  state: string;
  /** Null when the target was never run. */
  last_result?: SchemaCheckLastResult | null;
}

/** Counts over every attached check of the namespace, whatever states were asked for. */
export interface SchemaCheckCounts {
  total?: number;
  /** Checks per state; a state with no check is left out. */
  by_state?: Record<string, number>;
}

export interface SchemaCheckList {
  items?: SchemaCheckSummary[];
  counts?: SchemaCheckCounts;
}

/** POST /v1/knowledge.schema_checks.list (viewer): every check attached in the namespace,
 *  each with its state, and the namespace's counts. `states` keeps the checks in any of
 *  them; none lists every state. The answer is the whole list: the op has no pages. */
export async function listSchemaChecks(
  id: Scope,
  opts: { states?: string[] } & RequestOpts = {},
): Promise<SchemaCheckList> {
  return post<SchemaCheckList>(
    "/v1/knowledge.schema_checks.list",
    { org: id.org, namespace: id.namespace, state: opts.states ?? [] },
    opts.signal,
  );
}
