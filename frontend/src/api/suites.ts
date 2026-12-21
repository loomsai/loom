// The regression suites client: a namespace's suites, one suite with its cases and its
// pending drafts, the publish that creates, changes or retires one, and the dismissal of
// drafts. Imported by path, so it loads with the page and not at boot.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

// ===== Regression suites =====

type Scope = Pick<Identity, "org" | "namespace">;

/** `expect`: the answer must show `expectation`. `decline`: the agent must decline.
 *  `must_not_state`: the answer must not make the statement in `withdrawn`. */
export type SuiteCaseKind = "expect" | "decline" | "must_not_state";

/** A run or a report a case was written from: one of the two ids is set. */
export interface SuiteOrigin {
  /** The namespace that holds the run or the report. */
  namespace: string;
  /** The run; empty in an entry that names a report. */
  run_id: string;
  /** The report; empty in an entry that names a run, absent from a server a release behind. */
  report_id?: string;
}

/** What a pin names: a document by its address (`key`), a memory key (`key`) or an
 *  indexed file (`path`). */
export type SuitePinKind = "document_revision" | "memory_version" | "commit";

/** One item of the suite's namespace a case rests on, at the revision and digest a publish
 *  stored. A pin sent with an empty `revision` is stored at the item's current one. */
export interface SuitePin {
  kind: SuitePinKind;
  /** Empty: the suite's own namespace. */
  namespace: string;
  key: string;
  path: string;
  revision: string;
  /** The SHA-256 of a document's title and text or of a memory value, or a file's git
   *  blob id. */
  digest: string;
}

export interface SuiteCase {
  case_id: string;
  kind: SuiteCaseKind;
  /** What the evaluation job asks the agent. */
  prompt: string;
  /** The expected behaviour, or the rubric a grader follows; empty when the kind needs none. */
  expectation: string;
  /** The statement the answer must not make; empty unless the kind is `must_not_state`. */
  withdrawn: string;
  /** The origin runs and reports the server served this caller, which leaves the others
   *  out; on a case no revision holds yet, the entries the page's form names. */
  origin: SuiteOrigin[];
  /** The evidence the case rests on; absent from a server a release behind and on a draft. */
  pins?: SuitePin[];
}

/** A suite's current revision as the list reads it: what it covers and its cases counted by
 *  kind, with no case text or id. All four selections are empty for a retired suite. */
export interface SuiteHead {
  suite: string;
  revision: number;
  memory_keys: string[];
  memory_key_prefixes: string[];
  /** The document addresses the suite covers; absent from a server a release behind, which
   *  holds none. */
  source_uris?: string[];
  /** The prefixes of document addresses the suite covers; absent as `source_uris` is. */
  source_uri_prefixes?: string[];
  case_counts: Record<string, number>;
  written_by: string;
  written_at: string;
  /** How many drafts of the suite are pending; absent from a server that holds no drafts. */
  pending_drafts?: number;
  /** Whether an accept of a covered key needs satisfied checks; absent from a server a
   *  release behind. */
  required?: boolean;
}

export interface SuiteList {
  suites: SuiteHead[];
}

/** POST /v1/knowledge.suites.list: the current revision of every suite of the namespace. */
export async function listSuites(id: Scope, opts: RequestOpts = {}): Promise<SuiteList> {
  return post<SuiteList>("/v1/knowledge.suites.list", { org: id.org, namespace: id.namespace }, opts.signal);
}

/** A case an agent filed for the suite that no revision holds yet. */
export interface SuiteDraft {
  /** The id the server issued; the case keeps it when it is added to the suite. */
  case_id: string;
  /** The draft as a case under that id, with the origin the server served this caller. */
  case: SuiteCase;
  drafted_by: string;
  drafted_at: string;
}

export interface SuiteDetail {
  /** False when the namespace holds no suite of this name: every other field is then empty. */
  found: boolean;
  revision: number;
  memory_keys: string[];
  memory_key_prefixes: string[];
  /** The document addresses the suite covers; absent from a server a release behind, which
   *  holds none. */
  source_uris?: string[];
  /** The prefixes of document addresses the suite covers; absent as `source_uris` is. */
  source_uri_prefixes?: string[];
  /** The revision's cases, sorted by id. */
  cases: SuiteCase[];
  written_by: string;
  written_at: string | null;
  /** The suite's pending drafts, oldest first; absent from a server that holds no drafts. */
  drafts?: SuiteDraft[];
  /** Whether an accept of a covered key needs satisfied checks; absent from a server a
   *  release behind. */
  required?: boolean;
  /** The ids of the cases whose pinned evidence changed since the revision was published:
   *  their results stop counting until a publish pins the current evidence. Absent from a
   *  server a release behind, which reads none. */
  drifted?: string[];
}

/** POST /v1/knowledge.suites.get: a suite's current revision, with its cases. */
export async function getSuite(id: Scope, suite: string, opts: RequestOpts = {}): Promise<SuiteDetail> {
  return post<SuiteDetail>("/v1/knowledge.suites.get", { org: id.org, namespace: id.namespace, suite }, opts.signal);
}

export interface SuitePublished {
  /** True when the call wrote a new revision. */
  written: boolean;
  /** True when the suite moved past the revision published on: nothing was written. */
  conflict: boolean;
  /** The suite's current revision after the call. */
  revision: number;
  /** The suite's requirement after the call; absent from a server a release behind, which
   *  took none. */
  required?: boolean;
  /** The request fields the server holds no field for and did not apply: a server a
   *  release behind names `source_uris` and `source_uri_prefixes` here. */
  ignored_args?: string[];
}

/** The request fields that state a suite's document selection. */
const DOCUMENT_ARGS = ["source_uris", "source_uri_prefixes"];

/** Whether the server that took a publish named a document list as ignored: it wrote the
 *  revision without the selection the request stated. */
export const documentsIgnored = (answer: SuitePublished): boolean =>
  (answer.ignored_args ?? []).some((arg) => DOCUMENT_ARGS.includes(arg));

/** What one revision holds: the whole of what a publish sends for a suite. */
export interface SuiteDocument {
  memory_keys: string[];
  memory_key_prefixes: string[];
  /** The document addresses, on a publish that states them: without the list the suite
   *  keeps its own. */
  source_uris?: string[];
  /** The prefixes of document addresses, stated or kept as `source_uris` is. */
  source_uri_prefixes?: string[];
  cases: SuiteCase[];
  /** The requirement, on a publish that changes it: without it the suite keeps its own. */
  required?: boolean;
}

/** POST /v1/knowledge.suites.publish: `document` as the suite's next revision. `revision`
 *  is the one the document was made from (0 creates the suite), so a suite published
 *  since answers `conflict` and stays as it is. */
export async function publishSuite(
  id: Scope,
  suite: string,
  revision: number,
  document: SuiteDocument,
): Promise<SuitePublished> {
  return post<SuitePublished>("/v1/knowledge.suites.publish", {
    org: id.org,
    namespace: id.namespace,
    suite,
    expected_revision: revision,
    memory_keys: document.memory_keys,
    memory_key_prefixes: document.memory_key_prefixes,
    cases: document.cases,
    ...(document.source_uris === undefined ? {} : { source_uris: document.source_uris }),
    ...(document.source_uri_prefixes === undefined ? {} : { source_uri_prefixes: document.source_uri_prefixes }),
    ...(document.required === undefined ? {} : { required: document.required }),
  });
}

/** A publish with nothing covered: the suite keeps the cases of `held`, its current
 *  revision, and covers no key and no document. The two document lists go out, empty, only
 *  when `held` selects a document: a suite without one is retired by the request a server a
 *  release behind expects. `revision` is the one the caller was shown. */
export async function retireSuite(
  id: Scope,
  suite: string,
  revision: number,
  held: Pick<SuiteDetail, "cases" | "source_uris" | "source_uri_prefixes">,
): Promise<SuitePublished> {
  const documents = (held.source_uris?.length ?? 0) + (held.source_uri_prefixes?.length ?? 0) > 0;
  return publishSuite(id, suite, revision, {
    memory_keys: [],
    memory_key_prefixes: [],
    cases: held.cases,
    ...(documents ? { source_uris: [], source_uri_prefixes: [] } : {}),
  });
}

export interface DraftsDismissed {
  /** How many of the named drafts were pending and are now dismissed. */
  dismissed: number;
}

/** POST /v1/knowledge.suites.dismiss_drafts: dismiss the suite's pending drafts `caseIds`
 *  names. A dismissed draft cannot be restored; an id that is no pending draft is skipped. */
export async function dismissDrafts(id: Scope, suite: string, caseIds: string[]): Promise<DraftsDismissed> {
  return post<DraftsDismissed>("/v1/knowledge.suites.dismiss_drafts", {
    org: id.org,
    namespace: id.namespace,
    suite,
    case_ids: caseIds,
  });
}
