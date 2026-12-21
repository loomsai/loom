// The problem report clients, imported from here rather than through the `api.ts` barrel:
// only the Review queue's Reports tab, the stewardship review dialog and the report dialog
// call them.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

type Scope = Pick<Identity, "org" | "namespace">;

export type ReportKind = "missing" | "incorrect" | "outdated" | "remove";
export type ReportState = "open" | "taken" | "needs_evidence" | "resolved" | "dismissed";
/** What a removal request asks to remove: the meeting or thread itself, or the requester's
 *  words in it. */
export type RemoveWhat = "item" | "my_words";

/** What an admin did about a removal request. `ref` is the rule id (`r_<n>`) of
 *  `rule_added` and, optionally, of `deleted_for_good`, and the erasure id of
 *  `speaker_erasure`; `reason` is a decline's. */
export interface ResolutionAction {
  kind: "excluded" | "deleted_for_good" | "rule_added" | "speaker_erasure" | "declined";
  ref?: string;
  reason?: string;
}

/** One report as the queue lists it: no words and no target state. The reported version is
 *  declared as its decimal text alone: a memory version is above 2^53, which JSON parsing
 *  rounds in the number the server sends beside it. */
export interface ReportRow {
  report_id: string;
  version: number;
  kind: ReportKind;
  state: ReportState;
  /** "" for a report with no target (missing knowledge). */
  target_kind?: "" | "memory" | "document";
  /** A memory's key or a document's address; "" for a document the caller may not know of. */
  target_key?: string;
  target_version_text?: string;
  reporter: string;
  /** "" while nobody has taken the report. */
  assignee?: string;
  created_at: string;
  updated_at: string;
  /** For a removal request; "" otherwise. A server one release behind sends neither. */
  remove_what?: RemoveWhat | "";
  /** For a removal request: what was done, or why it was declined; none while nothing was. */
  resolution_action?: ResolutionAction | null;
}

/** One hit of the search a report names. */
export interface SearchReferenceHit {
  kind: string;
  /** A memory's key or a document's address. */
  key: string;
  /** The version or revision the caller named, as decimal text; "0" for none. */
  version_text?: string;
  /** The read record held this item under the report's request id, for the reporter's
   *  token, when the report was filed. */
  recorded?: boolean;
}

/** The search behind a report with no target, as the report's caller stated it: the server
 *  confirms none of it. `hits` are the ones the caller may know of; the rest are left out,
 *  uncounted. */
export interface SearchReference {
  request_id: string;
  op: string;
  abstain_code?: string;
  term_leg?: string;
  retrieval_risk?: string;
  degraded?: string[];
  hits?: SearchReferenceHit[];
}

/** One report as its reporter or an administrator reads it. The server leaves out the
 *  words written about a target the caller cannot read now. */
export interface ReportDetail extends ReportRow {
  /** The target changed or was deleted since the report was filed. */
  target_changed?: boolean;
  /** "" when the server withheld it: a filed report always has one. */
  problem: string;
  suggested_correction?: string;
  run_id?: string;
  evidence?: string[];
  related?: string[];
  reason?: string;
  /** The revision that corrected the item, or the one the server read at the reference. */
  resolution_revision?: string;
  /** What a resolved report with no target names; "" otherwise. A server one release
   *  behind sends none of the three. */
  resolution_kind?: "" | "memory" | "shared" | "document";
  resolution_key?: string;
  /** The agent of a `memory` reference's row. */
  resolution_agent?: string;
  /** False when the caller cannot read the target now, or it is gone. */
  target_readable?: boolean;
  // A server one release behind sends none of the four below.
  filed_by_me?: boolean;
  /** The identity of the memory row the report is about; "" for a document, no target or a
   *  row the caller cannot read now. */
  target_agent?: string;
  target_user_id?: string;
  target_session_id?: string;
  /** The search a report with no target names; none when its reporter named none, and
   *  from a server one release behind. */
  search?: SearchReference | null;
  /** To the namespace's admins, for a removal request: the reporter's verified email; ""
   *  when they have none. */
  requester_email?: string;
  /** To the namespace's admins, for a removal request about a decision: the meeting or
   *  thread it cites; "" when it cites none. */
  cited_document?: string;
}

export interface ReportList {
  reports?: ReportRow[];
  /** More reports match than were asked for. A server one release behind sends none. */
  truncated?: boolean;
  /** The inputs the server did not read. */
  ignored_args?: string[];
}

/** One reported revision as the fold answers it: how many reports name it, from how many
 *  reporters and runs, and when the newest was filed. No words and no person. As on a
 *  report's row, the version is declared as its decimal text alone. */
export interface ReportTarget {
  target_kind: "memory" | "document";
  /** A memory's key or a document's address; "" for a document the caller may not know of. */
  target_key?: string;
  target_version_text?: string;
  /** The identity of the memory row the reports are about; "" for a document. */
  target_agent?: string;
  target_user_id?: string;
  target_session_id?: string;
  report_count: number;
  reporter_count: number;
  /** The distinct runs the reports name; 0 when none names one. */
  run_count: number;
  last_reported_at: string;
}

export interface ReportFold {
  targets: ReportTarget[];
  /** More revisions are reported than were asked for. */
  truncated?: boolean;
  /** The inputs the server did not read: `group_by` from a server one release behind,
   *  whose answer is then no fold. */
  ignored_args?: string[];
}

/** The filters of the report queue, for its list and for its fold. */
export interface ReportFilters {
  states: ReportState[];
  kinds: ReportKind[];
  targetKind?: "memory" | "document";
  targetKey?: string;
  /** One revision of `targetKey`, as the decimal text the server served. */
  targetVersion?: string;
  assignedToMe?: boolean;
  filedByMe?: boolean;
  limit: number;
}

/** The body both reads of the queue send, so the fold counts what the list would show. */
function queueBody(id: Scope, opts: ReportFilters) {
  return {
    org: id.org,
    namespace: id.namespace,
    // Empty lists every state, and every kind.
    states: opts.states,
    kinds: opts.kinds,
    limit: opts.limit,
    ...(opts.targetKind ? { target_kind: opts.targetKind } : {}),
    ...(opts.targetKey ? { target_key: opts.targetKey } : {}),
    // The text as served: a number would round a memory version.
    ...(opts.targetVersion ? { target_version: opts.targetVersion } : {}),
    ...(opts.assignedToMe ? { assigned_to_me: true } : {}),
    ...(opts.filedByMe ? { filed_by_me: true } : {}),
  };
}

/** POST /v1/knowledge.reports.list (viewer): the namespace's reports for an administrator,
 *  the reports the caller filed for anyone else, the latest change first. Every filter runs
 *  on the server, which also decides whose reports the caller reads: no person is named
 *  here, and `assignedToMe` and `filedByMe` are the token's own person. */
export async function listReports(id: Scope, opts: ReportFilters & RequestOpts): Promise<ReportList> {
  return post<ReportList>("/v1/knowledge.reports.list", queueBody(id, opts), opts.signal);
}

/** POST /v1/knowledge.reports.list (viewer) with `group_by: ["target"]`: the revisions the
 *  same reports are about, each with its counts, the one reported last first. The server
 *  groups, counts, orders and cuts; `targets` is empty when the answer holds none. */
export async function foldReports(id: Scope, opts: ReportFilters & RequestOpts): Promise<ReportFold> {
  const answer = await post<Omit<ReportFold, "targets"> & { targets?: ReportTarget[] }>(
    "/v1/knowledge.reports.list",
    { ...queueBody(id, opts), group_by: ["target"] },
    opts.signal,
  );
  return { targets: answer.targets ?? [], truncated: answer.truncated, ignored_args: answer.ignored_args };
}

/** POST /v1/knowledge.reports.get (viewer): one report. `found` is false, with no refusal,
 *  for a report that does not exist and for one the caller may not read. */
export async function getReport(
  id: Scope,
  reportId: string,
  opts: RequestOpts = {},
): Promise<{ found: boolean; report?: ReportDetail | null }> {
  return post("/v1/knowledge.reports.get", { org: id.org, namespace: id.namespace, report_id: reportId }, opts.signal);
}

/** The search a new report with no target names, within what the server takes: the id of
 *  the search's response, the op that searched, the verdict a memory search answered and
 *  the memories or documents it served. It holds no query and no filter. */
export interface NewReportSearch {
  request_id: string;
  op: "memory.search" | "knowledge.search";
  abstain_code?: string;
  term_leg?: string;
  retrieval_risk?: string;
  degraded: string[];
  hits: { kind: "memory" | "document"; key: string; version?: string }[];
}

/** The longest key the server takes in a hit of a search reference. */
export const HIT_KEY_MAX = 512;

/** A `memory.search` answer, as far as a reference reads it. */
interface MemoryAnswer {
  results: { memory_key: string; version_text?: string }[];
  abstain_code?: string;
  term_leg?: string;
  retrieval_risk?: string;
  degraded?: string[];
}

/** A `knowledge.search` answer, as far as a reference reads it. */
interface DocumentAnswer {
  results: { source_uri: string; revision?: number }[];
  degraded?: string[];
}

/** The documents a `knowledge.search` answer served, one hit a document in the order served,
 *  each at the revision its passage was read from. The server counts a reference's hits
 *  before it drops repeats, and a search serves several passages of one document. An
 *  address longer than a hit's key is left out: one refused hit refuses the report. */
function documentHits(results: DocumentAnswer["results"]): NewReportSearch["hits"] {
  const seen = new Set<string>();
  return results.flatMap((hit) => {
    if (seen.has(hit.source_uri) || hit.source_uri.length > HIT_KEY_MAX) return [];
    seen.add(hit.source_uri);
    return [
      {
        kind: "document" as const,
        key: hit.source_uri,
        ...(hit.revision && hit.revision > 0 ? { version: String(hit.revision) } : {}),
      },
    ];
  });
}

/** What a report of missing knowledge says of a search's answer and the `X-Request-Id` of
 *  its response: the op, up to 8 degraded notes and up to 20 hits. A `memory.search` answer
 *  gives its verdict and the memories served, each at the version the search read; a
 *  `knowledge.search` answer has no verdict and gives the documents served. */
export function searchReference(requestId: string, op: "memory.search", answer: MemoryAnswer): NewReportSearch;
export function searchReference(requestId: string, op: "knowledge.search", answer: DocumentAnswer): NewReportSearch;
export function searchReference(
  requestId: string,
  op: NewReportSearch["op"],
  answer: MemoryAnswer | DocumentAnswer,
): NewReportSearch {
  // The overloads tie the answer to the op.
  const memory = op === "memory.search" ? (answer as MemoryAnswer) : null;
  const hits = memory
    ? memory.results.map((hit) => ({
        kind: "memory" as const,
        key: hit.memory_key,
        // The decimal text the search served: a number would round it.
        ...(hit.version_text ? { version: hit.version_text } : {}),
      }))
    : documentHits((answer as DocumentAnswer).results);
  return {
    request_id: requestId,
    op,
    ...(memory?.abstain_code ? { abstain_code: memory.abstain_code } : {}),
    ...(memory?.term_leg ? { term_leg: memory.term_leg } : {}),
    ...(memory?.retrieval_risk ? { retrieval_risk: memory.retrieval_risk } : {}),
    degraded: (answer.degraded ?? []).slice(0, 8).map((note) => note.slice(0, 200)),
    hits: hits.slice(0, 20),
  };
}

/** What a filed report says. A memory's `target_version` is the decimal text an op served,
 *  which a number would round. */
export interface NewReport {
  kind: ReportKind;
  target_kind?: "memory" | "document";
  target_key?: string;
  agent?: string;
  user_id?: string;
  session_id?: string;
  target_version?: string | number;
  target_sha256?: string;
  target_doc_id?: string;
  problem: string;
  suggested_correction?: string;
  /** The run that hit the problem. */
  run_id?: string;
  /** For a report with no target: the search that found nothing usable. */
  search?: NewReportSearch;
  /** References the report cites, each `<kind>:<id>`. */
  evidence?: string[];
}

/** POST /v1/knowledge.reports.submit (writer): file a report. A target that holds another
 *  write now answers 409 and files nothing; the same words from the same reporter about the
 *  same target answer with the report already filed, in the `state` it is in now. A call
 *  sent again with the same `idempotencyKey` and words answers what the first one did. */
export async function submitReport(
  id: Scope,
  report: NewReport,
  opts: { idempotencyKey?: string } = {},
): Promise<{ report_id: string; state: ReportState; version: number }> {
  return post("/v1/knowledge.reports.submit", { org: id.org, namespace: id.namespace, ...report }, undefined, opts);
}

/** What a removal request names: a transcript's or thread's address (or a Slack or Drive
 *  link to it), or a discussion decision's memory id. */
export type RemovalTarget = { source_uri: string } | { memory_id: string };

/** The most characters the server takes as a removal request's note, and as a decline's
 *  reason. */
export const NOTE_MAX = 2000;
export const DECLINE_REASON_MAX = 500;

/** POST /v1/knowledge.reports.request_removal (viewer): ask the namespace's admins to
 *  remove a meeting or thread, or the caller's words in it. An item the caller cannot read
 *  answers 404; asking again answers the same request, and a declined one opens again. */
export async function requestRemoval(
  id: Scope,
  body: { target: RemovalTarget; remove_what: RemoveWhat; note?: string },
): Promise<{ report_id: string; state: ReportState }> {
  return post("/v1/knowledge.reports.request_removal", { org: id.org, namespace: id.namespace, ...body });
}

/** The states of a report that asks for nothing more: the same words filed again answer
 *  with that report and file nothing. */
export const CLOSED_STATES: readonly string[] = ["resolved", "dismissed"];

/** The most characters the server takes as a report's problem, and as its suggested
 *  correction. */
export const PROBLEM_MAX = 2000;
export const CORRECTION_MAX = 4000;

/** The most characters the server takes as the reason of a change to a report, and as a
 *  report's id. */
export const REASON_MAX = 2000;
export const REPORT_ID_MAX = 64;

/** A maintainer's action on a report that names no revision and no item. */
export type ReportAction = "take" | "release" | "request_evidence" | "dismiss" | "reopen";

/** What a resolve names. A report about an item names the revision readers are served now,
 *  as the decimal text the read served. A report with no target names a reference: the
 *  namespace's shared copy at a key, a memory row stored under an agent and no user, or a
 *  document at an address. The server reads a reference's revision, so none is sent. */
export type ReportResolution =
  | { resolution_revision: string }
  | { resolution_kind: "shared" | "document"; resolution_key: string }
  | { resolution_kind: "memory"; resolution_key: string; resolution_agent: string };

/** One change to a report: an action with its reason, report ids to link, or a resolve,
 *  with the maintainer's note as its reason when one is given. A removal request is
 *  resolved with what was done, and declined with `dismiss` and a `declined` action whose
 *  reason its requester reads. */
export type ReportChange =
  | { action?: ReportAction; reason?: string; related?: string[] }
  | ({ action: "resolve"; reason?: string } & ReportResolution)
  | { action: "resolve"; resolution_action: ResolutionAction }
  | { action: "dismiss"; resolution_action: { kind: "declined"; reason: string } };

/** What a write to a report answers: its state and version after the write. */
export interface ReportWritten {
  report_id: string;
  state: ReportState;
  version: number;
}

/** POST /v1/knowledge.reports.update (admin): one action on a report, or report ids to link
 *  to it, which the server adds to the links it holds. `expected_version` is the version
 *  the caller read: a report changed since answers 409 `PRECONDITION_FAILED` and is not
 *  written. A refused resolve answers 422 with the rule it broke as `detail.reason`. The
 *  body holds the keys of `change` and no other. */
export async function updateReport(
  id: Scope,
  reportId: string,
  change: ReportChange & { expected_version: number },
): Promise<ReportWritten> {
  return post("/v1/knowledge.reports.update", { org: id.org, namespace: id.namespace, report_id: reportId, ...change });
}

/** POST /v1/knowledge.reports.evidence (writer): the reporter adds evidence references
 *  (`run:<id>`, `gap:<id>`, `reflection:<id>`) to their own report. Any other caller is
 *  answered 404. */
export async function addEvidence(id: Scope, reportId: string, evidence: string[]): Promise<ReportWritten> {
  return post("/v1/knowledge.reports.evidence", {
    org: id.org,
    namespace: id.namespace,
    report_id: reportId,
    evidence,
  });
}
