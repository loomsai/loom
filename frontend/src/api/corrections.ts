// The correction clients, imported from here rather than through the `api.ts` barrel: only
// the Review queue's Corrections tab, the worklist card's read and the opened report's list
// of its corrections call them.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

type Scope = Pick<Identity, "org" | "namespace">;

/** One correction as the list serves it. `state`, `result` and `plan_state` are the
 *  server's codes; a code this build does not know is drawn as sent. */
export interface CorrectionRow {
  correction_id: string;
  state: string;
  /** "" while the correction is open or cancelled. */
  result?: string;
  /** "" with no plan. */
  plan_state?: string;
  plan_items?: number;
  applied_items?: number;
  opened_by: string;
  /** The reports among its inputs: what it was opened on. */
  report_ids?: string[];
  attempt: number;
  cost_usd?: number;
  /** Open, with no write for longer than its `max_idle_s`. */
  interrupted?: boolean;
  opened_at: string;
  updated_at: string;
}

/** A reference with the revision that was read. The revision is declared as its decimal
 *  text alone: a memory version is above 2^53, which JSON parsing rounds in the number the
 *  server sends beside it. */
export interface CorrectionReference {
  /** "" for a record the caller cannot read now. */
  ref: string;
  kind: string;
  /** "0" for a kind with no revision and for a reference that was not read. */
  revision_text?: string;
  /** null for a reference that was not read and for a record the caller cannot read now. */
  changed_since?: boolean | null;
}

/** A reference one stage inspected: `read`, `missing` or `unreadable`. */
export interface CorrectionInspected extends CorrectionReference {
  state: string;
}

/** A source the host read under its own credentials. The server read none of it. */
export interface CorrectionExternal {
  label: string;
  address?: string;
  state: string;
}

export interface CorrectionStage {
  stage: string;
  outcome: string;
  reason?: string;
  inspected?: CorrectionInspected[];
  external?: CorrectionExternal[];
  outputs?: string[];
  cost: { usd?: number; input_tokens?: number; output_tokens?: number; model?: string; source: string };
}

export interface CorrectionLimits {
  max_stages: number;
  max_refs: number;
  max_usd: number;
  max_idle_s: number;
}

/** A value a plan item holds: a memory row's value, or a procedure's graph. */
export type CorrectionValue = Record<string, unknown> | unknown[] | string | number | boolean | null;

/** What the row an item revises holds now, as this reader reads it. Its `version` is not
 *  declared: a memory version is above 2^53, which JSON parsing rounds. */
export interface CorrectionPlanExisting {
  value?: CorrectionValue;
  content_sha256?: string;
  /** A procedure: the graph it serves now. */
  graph?: Record<string, unknown> | null;
}

/** One citation of an item as the server checked it for this reader on this read. */
export interface CorrectionPlanCitation {
  /** null for a document this reader cannot be told of, as `version` is. */
  key?: string | null;
  version?: number | null;
  verdict: string;
  reason?: string;
  /** With `found`: the document's text around the quote. */
  passage?: string;
  /** With `found`: each quote's [start, end] in code points of `passage`. */
  quote_spans?: number[][];
}

/** A supporting or conflicting reference; `ref` is null for a record this reader cannot read. */
export interface CorrectionPlanReference {
  ref?: string | null;
  kind: string;
}

export interface CorrectionPlanAffected {
  kind?: string;
  memory_key: string;
}

/** One change of a plan as this reader is served it. */
export interface CorrectionPlanItem {
  item: string;
  action: string;
  /** null once a redaction of the version the item published removed it. */
  proposed?: CorrectionValue;
  /** null for an add and for a row this reader cannot read. */
  existing?: CorrectionPlanExisting | null;
  target_changed?: boolean | null;
  citations?: CorrectionPlanCitation[];
  verdict_counts?: Record<string, number>;
  reason_counts?: Record<string, number>;
  supports?: CorrectionPlanReference[];
  conflicting?: CorrectionPlanReference[];
  resolves?: string[];
  readers: string;
  affects?: CorrectionPlanAffected[];
}

/** What an accept did with one item: `applied`, `refused` or `stale`. Its `version` is not
 *  declared, for the reason `CorrectionPlanExisting` gives. */
export interface CorrectionOutcome {
  item: string;
  state: string;
  content_sha256?: string;
  /** refused: the error code of the write. */
  code?: string;
  /** stale: why. */
  reason?: string;
  under_test?: boolean;
  /** applied, a definition: the shared layer serves it to every reader. */
  promoted?: boolean;
  /** applied, a procedure: the revision that serves the graph. */
  revision?: number;
}

/** What an accept did with one report the plan resolves: `resolved`, `dismissed` or `open`. */
export interface CorrectionReportLine {
  report_id: string;
  state: string;
  resolution_revision?: string;
  reason?: string;
  item?: string;
}

/** One correction as its opener or an administrator reads it. */
export interface CorrectionDetail extends CorrectionRow {
  /** Who cancelled it, or accepted or rejected its plan; "" while nobody has. */
  decided_by?: string;
  /** Why the plan was rejected, in the rejecter's words; "" unless the plan is rejected,
   *  and once a redaction or the rejecter's erasure removed it. */
  decision_reason?: string;
  /** Why it was closed or cancelled, in the host's or the canceller's words; "" while it
   *  is open. */
  reason?: string;
  /** The run it was made in; "" for none. */
  run_id?: string;
  /** The change plan, one entry per change; empty with no plan. */
  plan?: CorrectionPlanItem[];
  /** The hash of the stored plan: what an accept approves. */
  plan_sha256?: string;
  outcomes?: CorrectionOutcome[];
  reports?: CorrectionReportLine[];
  limits: CorrectionLimits;
  inputs?: CorrectionReference[];
  stages?: CorrectionStage[];
  /** The review calls the caller may make now, each named by its op's last word. */
  actions?: string[];
  /** For each review call not offered, one reason code. */
  action_reasons?: Record<string, string>;
}

export interface CorrectionList {
  items?: CorrectionRow[];
  /** "" on the last page. */
  next_cursor?: string;
}

/** The filters of `knowledge.corrections.list` the dashboard sends. */
export interface CorrectionAsk {
  states?: string[];
  plan_states?: string[];
  interrupted?: boolean;
  /** Only the corrections opened on this report. */
  report_id?: string;
}

/** POST /v1/knowledge.corrections.list (writer): the namespace's corrections for an
 *  administrator, the caller's own for anyone else, the latest change first. The server
 *  decides whose corrections the caller reads: no opener is named here. */
export async function listCorrections(
  id: Scope,
  opts: { ask: CorrectionAsk; limit: number; cursor?: string } & RequestOpts,
): Promise<CorrectionList> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    ...opts.ask,
    limit: opts.limit,
    ...(opts.cursor ? { cursor: opts.cursor } : {}),
  };
  return post<CorrectionList>("/v1/knowledge.corrections.list", body, opts.signal);
}

/** POST /v1/knowledge.corrections.get (writer): one correction. `found` is false, with no
 *  refusal, for a correction that does not exist and for one the caller may not read. */
export async function getCorrection(
  id: Scope,
  correctionId: string,
  opts: RequestOpts = {},
): Promise<{ found: boolean; correction?: CorrectionDetail | null }> {
  return post(
    "/v1/knowledge.corrections.get",
    { org: id.org, namespace: id.namespace, correction_id: correctionId },
    opts.signal,
  );
}

/** POST /v1/knowledge.corrections.cancel (writer): end an open correction with a reason,
 *  or reject the plan of a closed one. */
export async function cancelCorrection(
  id: Scope,
  correctionId: string,
  reason: string,
): Promise<{ correction: CorrectionDetail }> {
  return post("/v1/knowledge.corrections.cancel", {
    org: id.org,
    namespace: id.namespace,
    correction_id: correctionId,
    reason,
  });
}

/** POST /v1/knowledge.corrections.apply (admin; the server admits only an independent one):
 *  accept the plan whose hash is `approvedSha256` and publish its items. */
export async function applyCorrection(
  id: Scope,
  correctionId: string,
  approvedSha256: string,
): Promise<{ correction: CorrectionDetail; outcomes?: CorrectionOutcome[]; reports?: CorrectionReportLine[] }> {
  return post("/v1/knowledge.corrections.apply", {
    org: id.org,
    namespace: id.namespace,
    correction_id: correctionId,
    approved_sha256: approvedSha256,
  });
}
