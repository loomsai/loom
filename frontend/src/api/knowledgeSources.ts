// The `knowledge.source.*` client, imported from here rather than through the `api.ts`
// barrel (as `api/tasks.ts`): a re-export there adds bytes to the boot chunk, and only the
// repository card's Sources facet and its dialogs call these.
import { LONG_CALL_MS, post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type {
  AccessRule,
  CapabilityKey,
  EffectiveRetention,
  KnowledgeSourceAddResult,
  KnowledgeSourceChannel,
  KnowledgeSourceCheckResult,
  KnowledgeSourceDetail,
  KnowledgeSourceExcludeResult,
  KnowledgeSourceList,
  KnowledgeSourcePauseResult,
  KnowledgeSourceProbe,
  KnowledgeSourceRemoveResult,
  KnowledgeSourceRotateResult,
  KnowledgeSourceSyncNowResult,
  PendingChange,
  SourceForm,
  WouldDelete,
} from "../lib/knowledgeSources";
import { sourceAddBody } from "../lib/knowledgeSources";

// Namespace-scoped requests; the server authorizes each source-management action.

type Ns = Pick<Identity, "org" | "namespace">;

export interface KnowledgeSourceParsedLink {
  link: string;
  kind: string;
  item: Record<string, unknown>;
  unreadable: string;
}

export interface KnowledgeSourceUpdateChanges {
  add_items?: Record<string, unknown>[];
  add_links?: string[];
  remove_items?: Record<string, unknown>[];
  remove_links?: string[];
  include?: string[];
  /** A shared source only: turn decision mining on or off. */
  mine_decisions?: boolean;
  /** A slack source adding channels: the person posted the notice in each. Without it the
   *  server checks the channels and answers the notice, writing nothing. */
  members_notified?: boolean;
  /** A slack source: channels to read again from now, once public again or with the app
   *  back in them; needs `members_notified` as an added channel does. */
  read_again?: string[];
  /** A recording source: whether citations carry the Zoom share link. Turning them on
   *  needs `confirm`; without it the server answers CONFIRM_REQUIRED with the transcripts
   *  that would carry one. */
  recording_links?: boolean;
  /** The source's name, confirming a change that exposes content. */
  confirm?: string;
}

export interface KnowledgeSourceUpdateResult {
  name: string;
  items: Record<string, unknown>[];
  include: string[];
  config: Record<string, unknown>;
  added: Record<string, unknown>[];
  removed: Record<string, unknown>[];
  probe: KnowledgeSourceProbe;
  /** A slack source: its channels and the notice to post. */
  channels?: KnowledgeSourceChannel[];
  notice?: string;
  /** A recording source: its recording links as now in force. */
  recording_links?: boolean;
  /** The request fields the server did not know. */
  ignored_args?: string[];
}

/** Resolve link types without accessing the provider or importing content. */
export function parseKnowledgeSourceLinks(
  id: Ns,
  links: string[],
  opts: RequestOpts = {},
): Promise<{ links: KnowledgeSourceParsedLink[] }> {
  return post("/v1/knowledge.source.parse_links", { org: id.org, namespace: id.namespace, links }, opts.signal);
}

export function updateKnowledgeSource(
  id: Ns,
  name: string,
  changes: KnowledgeSourceUpdateChanges,
  opts: RequestOpts = {},
): Promise<KnowledgeSourceUpdateResult> {
  return post("/v1/knowledge.source.update", { ...changes, org: id.org, namespace: id.namespace, name }, opts.signal);
}

/** Pause or resume a worker source: `paused` is the one change the request names, since
 *  the server refuses it beside any other. */
export function pauseSource(id: Ns, name: string, paused: boolean): Promise<KnowledgeSourcePauseResult> {
  return post("/v1/knowledge.source.update", { org: id.org, namespace: id.namespace, name, paused });
}

export async function listKnowledgeSources(id: Ns, opts: RequestOpts = {}): Promise<KnowledgeSourceList> {
  return post<KnowledgeSourceList>("/v1/knowledge.source.list", { org: id.org, namespace: id.namespace }, opts.signal);
}

export async function inspectKnowledgeSource(
  id: Ns,
  name: string,
  opts: RequestOpts = {},
): Promise<KnowledgeSourceDetail> {
  return post("/v1/knowledge.source.inspect", { org: id.org, namespace: id.namespace, name }, opts.signal);
}

/** `dryRun` probes the credential and stores nothing. */
export async function addKnowledgeSource(id: Ns, form: SourceForm, dryRun: boolean): Promise<KnowledgeSourceAddResult> {
  return post<KnowledgeSourceAddResult>("/v1/knowledge.source.add", sourceAddBody(id.org, id.namespace, form, dryRun));
}

/** Closing the Check dialog aborts the probe through `opts.signal`. */
export async function checkKnowledgeSource(
  id: Ns,
  name: string,
  opts: RequestOpts = {},
): Promise<KnowledgeSourceCheckResult> {
  return post<KnowledgeSourceCheckResult>(
    "/v1/knowledge.source.check",
    { org: id.org, namespace: id.namespace, name },
    opts.signal,
  );
}

export async function rotateKnowledgeSource(
  id: Ns,
  name: string,
  credential: string,
): Promise<KnowledgeSourceRotateResult> {
  return post<KnowledgeSourceRotateResult>("/v1/knowledge.source.rotate", {
    org: id.org,
    namespace: id.namespace,
    name,
    credential,
  });
}

export async function removeKnowledgeSource(
  id: Ns,
  name: string,
  confirm: string,
  deleteDocuments: boolean,
): Promise<KnowledgeSourceRemoveResult> {
  return post<KnowledgeSourceRemoveResult>("/v1/knowledge.source.remove", {
    org: id.org,
    namespace: id.namespace,
    name,
    confirm,
    delete_documents: deleteDocuments,
  });
}

/** Records a sync request. `acceptAbsent`: the request also accepts the loss of the copies
 *  an assigned source's held retirement keeps, which takes a turn that lists every
 *  document, so `full` is sent true whatever it says. A server a release behind names
 *  `accept_absent` in the answer's `ignored_args` and records a plain full request. */
export async function syncKnowledgeSourceNow(
  id: Ns,
  name: string,
  full: boolean,
  acceptAbsent = false,
): Promise<KnowledgeSourceSyncNowResult> {
  return post<KnowledgeSourceSyncNowResult>("/v1/knowledge.source.sync_now", {
    org: id.org,
    namespace: id.namespace,
    name,
    ...(acceptAbsent ? { full: true, accept_absent: true } : { full }),
  });
}

/** A partial update of a source's retention. A change that deletes stored documents sends
 *  a dry run first, then `confirm` (the source's name) with the dry run's
 *  `preview_sha256`; `cancel_pending` alone stops a pending change. */
export interface SetRetentionBody {
  retention_days?: number;
  retention_scope?: "discussions" | "all";
  cancel_pending?: string;
  dry_run?: boolean;
  confirm?: string;
  preview_sha256?: string;
}

export interface SetRetentionResult {
  name: string;
  retention_days: number;
  retention_scope: string;
  effective_retention: EffectiveRetention | null;
  changed: boolean;
  would_delete: WouldDelete | null;
  pending_change: PendingChange | null;
  previous: { retention_days: number; retention_scope: string } | null;
  /** What a cancel kept, as a sentence. */
  restored: string;
  retention_unreadable: boolean;
  ignored_args?: string[];
}

/** Sets, previews or cancels a source's retention (namespace admins). Not idempotent: a
 *  failed confirm may have opened its pending change. */
export function setSourceRetention(id: Ns, name: string, body: SetRetentionBody): Promise<SetRetentionResult> {
  return post("/v1/knowledge.source.set_retention", { ...body, org: id.org, namespace: id.namespace, name });
}

/** Changes a source's exclusion list: `add` excludes the documents at these addresses,
 *  retiring their copies, and `remove` lets excluded documents back in. Each address is a
 *  document's `source_uri`. Not idempotent: a failed call may have written the list. */
export function excludeFromSource(
  id: Ns,
  name: string,
  change: { add?: string[]; remove?: string[] },
): Promise<KnowledgeSourceExcludeResult> {
  return post<KnowledgeSourceExcludeResult>("/v1/knowledge.source.exclude", {
    org: id.org,
    namespace: id.namespace,
    name,
    add: change.add ?? [],
    remove: change.remove ?? [],
  });
}

/** A worker source as its preview and its registration take it. `replaces`: the id of the
 *  caller's own source of this name whose selection the request replaces; every other
 *  field but `selection` is then that source's own. */
export interface WorkerSourceSetupBody {
  name: string;
  worker_id: string;
  profile_digest: string;
  connection_id: string;
  mode: "live" | "snapshot" | "selected_refresh";
  /** Seconds between refreshes of a `selected_refresh` source; null for another mode. */
  interval_seconds: number | null;
  team_access: boolean;
  /** The exact resources the source reads, in order. */
  selection: { type: "resource"; id: string }[];
  /** Left out by a first registration. */
  replaces?: string;
}

/** What a preview answers: with `ok`, what the source reads and keeps, the proof a
 *  registration sends back (`fingerprint`, `evidence`, usable until `expires_at`, Unix
 *  seconds) and what a replacement changes. Any other status carries nothing else. */
export interface WorkerSourcePreview {
  status: string;
  reader_policy?: string | null;
  stores_copy?: boolean | null;
  disclosure?: string | null;
  selected?: number | null;
  fingerprint?: string | null;
  evidence?: string | null;
  expires_at?: number | null;
  /** Resources the new selection adds, drops and shares with the held one. */
  adds?: number | null;
  removes?: number | null;
  keeps?: number | null;
  /** Whether each member who linked the source must link it again. */
  team_links_end?: boolean | null;
  /** Stored copies the new selection does not hold, which the next turn removes. */
  retiring?: number | null;
}

export interface WorkerSourceRegistered {
  status: string;
  source_id?: string | null;
  name?: string | null;
  /** What a replacement does to the stored copies: `retiring`, `kept` or `none`. */
  copies?: string | null;
  retiring?: number | null;
}

/** Check a worker source's selection through the caller's own account; nothing is
 *  written. The server proves access to each resource inside the call, which outlasts the
 *  default bound for a large selection, so the call takes the long one, and the caller's
 *  signal still cancels it. */
export function previewWorkerSource(
  id: Ns,
  setup: WorkerSourceSetupBody,
  opts: RequestOpts = {},
): Promise<WorkerSourcePreview> {
  const bound = AbortSignal.timeout(LONG_CALL_MS);
  return post(
    "/v1/knowledge.source.worker_preview",
    { org: id.org, namespace: id.namespace, ...setup },
    opts.signal ? AbortSignal.any([opts.signal, bound]) : bound,
  );
}

/** Register the worker source a preview showed, with that preview's proof. */
export function registerWorkerSource(
  id: Ns,
  setup: WorkerSourceSetupBody,
  fingerprint: string,
  evidence: string,
): Promise<WorkerSourceRegistered> {
  return post("/v1/knowledge.source.worker_register", {
    org: id.org,
    namespace: id.namespace,
    ...setup,
    fingerprint,
    evidence,
  });
}

/** A source's assignment to a worker subject, as the assignment and its preview take it:
 *  the whole assignment is sent each time, and the server changes the stored one to it. */
export interface SourceAssignment {
  name: string;
  worker_subject: string;
  reader: string;
  ref: string;
  generation: number;
  profile_digest: string;
  /** `selected`: the items are the documents; `listed`: the one item is a container. */
  selection: string;
  changed_since: boolean;
  items: { id: string }[];
  max_documents: number;
  paused: boolean;
}

/** What an assignment would do: whether it makes or changes the source, who reads the
 *  copies, whether a copy is stored, whether later matches are included and how many
 *  items it names. */
export interface AssignmentPreview {
  name: string;
  source_id: string;
  created: boolean;
  changed: boolean;
  access_rule: AccessRule;
  stores_copy: boolean;
  includes_later_matches: boolean;
  item_count: number;
}

export interface AssignmentSaved {
  name: string;
  source_id: string;
  created: boolean;
  changed: boolean;
}

/** Preview an assignment with the assignment's own checks; nothing is written. */
export function previewAssignment(
  id: Ns,
  assignment: SourceAssignment,
  opts: RequestOpts = {},
): Promise<AssignmentPreview> {
  return post(
    "/v1/knowledge.source.worker_assign_preview",
    { org: id.org, namespace: id.namespace, ...assignment },
    opts.signal,
  );
}

/** Send a source's whole assignment; only the subject that assigned it is answered. */
export function assignSource(id: Ns, assignment: SourceAssignment): Promise<AssignmentSaved> {
  return post("/v1/knowledge.source.worker_assign", { org: id.org, namespace: id.namespace, ...assignment });
}

/** Position in a collection's ordered worker profile list: an answer's `next_page`. */
export interface WorkerProfileCursor {
  worker_id: string;
  profile_digest: string;
}

/** One approved worker profile with the caller's own account on it: ids only. */
export interface WorkerAccountChoice {
  worker_id: string;
  profile_digest: string;
  approved_modes: string[];
  approved_team_access: boolean;
  /** Who creates an account on the profile; a server that does not say reads as `operator`. */
  authorization?: "person" | "operator";
  account_linked: boolean;
  connection_id?: string | null;
  /** Exact decimal text; "0" when the caller has no account. */
  connection_generation: string;
}

export interface WorkerAccountsPage {
  status: "ok" | "denied" | "unavailable";
  profiles?: WorkerAccountChoice[];
  next_page?: WorkerProfileCursor | null;
}

export interface WorkerDisconnectResult {
  status: "ok" | "denied" | "overloaded" | "unavailable";
  credential?: "deleted" | "kept" | "pending" | "none";
}

/** The worker profiles a collection approves, with the caller's own account on each. */
export function listWorkerAccounts(
  org: string,
  namespace: string,
  page: { limit: number; after?: WorkerProfileCursor | null },
  opts: RequestOpts = {},
): Promise<WorkerAccountsPage> {
  const body = { org, namespace, limit: page.limit, ...(page.after ? { after: page.after } : {}) };
  return post("/v1/knowledge.source.worker_accounts", body, opts.signal);
}

/** Disconnect the caller's own accounts on one profile of a collection. */
export function disconnectWorkerAccount(
  org: string,
  namespace: string,
  workerId: string,
  profileDigest: string,
  opts: RequestOpts = {},
): Promise<WorkerDisconnectResult> {
  return post(
    "/v1/knowledge.source.worker_disconnect",
    { org, namespace, worker_id: workerId, profile_digest: profileDigest },
    opts.signal,
  );
}

/** What the server behind a worker account supports. With `ok`, a word for each key:
 *  `supported`, `unsupported` or `unknown`; any other status carries none. */
export type WorkerCapabilities = { status: string } & Partial<Record<CapabilityKey, string | null>>;

/** One worker account: its worker, its profile and the caller's own connection on it. */
export interface WorkerAccountIds {
  workerId: string;
  profileDigest: string;
  connectionId: string;
}

/** Ask the worker what the server behind the caller's own account supports. The answer is
 *  returned as sent and kept nowhere: each call asks the worker again. */
export function workerCapabilities(
  org: string,
  namespace: string,
  account: WorkerAccountIds,
  opts: RequestOpts = {},
): Promise<WorkerCapabilities> {
  return post(
    "/v1/knowledge.source.worker_capabilities",
    {
      org,
      namespace,
      worker_id: account.workerId,
      profile_digest: account.profileDigest,
      connection_id: account.connectionId,
    },
    opts.signal,
  );
}

/** One resource of a worker account: the exact id a selection names, and the server's
 *  title for it. */
export interface WorkerResource {
  id: string;
  title: string;
}

export type WorkerResourcesStatus =
  | "ok"
  | "denied"
  | "reconnect"
  | "unsupported"
  | "overloaded"
  | "timeout"
  | "unavailable";

/** One page of an account's resources. `next_cursor` reads the page after it, with the
 *  same query. `complete` says this page is the last the server offers and holds every row
 *  of it; without it the pages read may not be everything. Only `ok` carries rows. */
export interface WorkerResourcesPage {
  status: WorkerResourcesStatus;
  items: WorkerResource[];
  next_cursor?: string | null;
  complete?: boolean;
}

/** List the resources of the caller's own worker account, or search them with `query`.
 *  The answer is returned as sent and kept nowhere: each call asks the worker again. */
export function listWorkerResources(
  id: Ns,
  account: WorkerAccountIds,
  opts: { query?: string; cursor?: string | null; signal?: AbortSignal } = {},
): Promise<WorkerResourcesPage> {
  return post(
    "/v1/knowledge.source.worker_resources",
    {
      org: id.org,
      namespace: id.namespace,
      worker_id: account.workerId,
      profile_digest: account.profileDigest,
      connection_id: account.connectionId,
      query: opts.query ?? "",
      ...(opts.cursor ? { cursor: opts.cursor } : {}),
    },
    opts.signal,
  );
}
