// The `curator.status` client, imported from here rather than through the `api.ts` barrel:
// only the Review queue's Curator, Proposals and Learnings tabs and the namespace settings
// dialog call it.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** The most findings `curator.status` lists a section: the upper bound of its `limit`. */
export const CURATOR_FINDINGS_MAX = 50;

/** The proposal queue in counts. */
export interface CuratorProposals {
  pending: number;
  /** Days the oldest pending proposal has waited; 0 when none is pending. */
  oldest_days: number;
  filed_7d: number;
  decided_7d: number;
  /** Why the section was not computed, or "". */
  unavailable?: string;
  /** Proposals accepted, and rejected, in the last 7 days and in the last 30. A server on
   *  an earlier build sends none of the four. */
  accepted_7d?: number;
  rejected_7d?: number;
  accepted_30d?: number;
  rejected_30d?: number;
  /** Decisions a person made against the model's stored opinion, in the last 30 days or
   *  since `overridden_since` when that is later. */
  overridden_30d?: number;
  /** How far back the stored opinions behind the count reach; null when none was read. */
  overridden_since?: string | null;
  /** Why `overridden_30d` was not computed, or "". */
  overridden_unavailable?: string;
  /** True when more proposals are pending than one listing of the Proposals tab reads. A
   *  server on an earlier build sends none. */
  over_scan_cap?: boolean;
  /** Pending proposals whose stored opinion is not served, because the proposal or its
   *  evidence changed since. A server on an earlier build sends none. */
  opinion_withheld?: number;
}

/** The tokens the guide and the pinned facts spend of their startup budgets. */
export interface CuratorPrimer {
  guide_tokens: number;
  guide_budget_tokens: number;
  pinned: number;
  pinned_tokens: number;
  pinned_budget_tokens: number;
  over: boolean;
  /** Why the pinned facts were not measured, or "". */
  unavailable?: string;
}

/** The newest correction that names a reported fact's report: its id and where it stands,
 *  each code as stored and "" when unset. `by_curator` is whether the curator's pass
 *  opened it. */
export interface CuratorCorrectionLink {
  correction_id: string;
  state: string;
  result: string;
  plan_state: string;
  by_curator: boolean;
}

/** One fact a section lists. `title` is the server's words for `code`. */
export interface CuratorFinding {
  memory_id: string;
  memory_key: string;
  code: string;
  title: string;
  /** What the code counts for the fact; 0 for a code that counts nothing. For a pin
   *  candidate, the days of the last 7 it was served on. */
  count: number;
  /** A pin candidate's distinct readers in those days and their sessions; null when they
   *  were not counted, and absent from a server one release behind. */
  readers?: number | null;
  sessions?: number | null;
  /** What the finding points at: a stale link's file and definition, the id of a reported
   *  fact's newest open report, or "". */
  ref?: string;
  /** For a reported fact, the newest correction on the report in `ref`; null when none
   *  names it or the corrections were not read, and absent from a server one release
   *  behind. */
  correction?: CuratorCorrectionLink | null;
}

export interface CuratorFindings {
  items: CuratorFinding[];
  /** Why the section lists nothing, or "". */
  unavailable?: string;
  /** What a listed section leaves out, with the server's words for it; null or absent when
   *  it leaves nothing out. */
  partial?: CuratorCode | null;
  /** On the stale section, why no fact is listed for its cited document: `too_large`,
   *  `unavailable`, or "" when those facts were judged. */
  citing_unavailable?: string;
}

/** A document of the namespace with an open incorrect or outdated report: how many, and
 *  the id of the newest. */
export interface CuratorReportedDocument {
  source_uri: string;
  count: number;
  ref: string;
}

/** The namespace's open problem reports in counts, and the documents they are about. */
export interface CuratorReports {
  missing: number;
  incorrect: number;
  outdated: number;
  /** Open removal requests; absent from a server one release behind. */
  remove?: number;
  /** When the oldest open report was filed, in UTC; null when none is open. */
  oldest_at?: string | null;
  documents: CuratorReportedDocument[];
  /** Reported facts and documents the answer cannot list. */
  not_listed: number;
  /** `too_large` when nothing is listed and the counts are served, `unreadable` when the
   *  reports were not read and no figure is computed, or "". */
  unavailable: string;
}

/** The flagged section. `reports` is absent from a server one release behind, which is not
 *  a namespace with no open report. */
export interface CuratorFlagged extends CuratorFindings {
  reports?: CuratorReports | null;
  /** True when the corrections on the listed reports could not be read: no finding then
   *  carries one, which is not a fact with no correction. */
  corrections_unavailable?: boolean;
}

/** The namespace's newest scheduled pass, from its row of the run ledger. */
export interface CuratorLastPass {
  run_id: string;
  started_at: string;
  /** The row's status: `active` while the pass runs, then `completed` or `failed`. */
  status: string;
  /** How the pass ended, as a code; "" while it runs. */
  outcome: string;
  duration_ms: number;
  mode: string;
  counts: Record<string, number>;
  /** How the model work of the pass ended, as a code; absent from an earlier build. */
  model?: string;
  llm_calls?: number;
  spend_usd?: number;
  /** How many questions the pass gave each code, repeated questions and open
   *  missing-knowledge reports alike; absent from an earlier build. */
  questions?: CuratorQuestionCount[];
  /** How many reported facts the correction step of the pass ended each way, with the
   *  server's words for each code; absent from an earlier build. */
  corrections?: { code: string; title: string; count: number }[];
}

/** How many of its questions a pass decided one way: the questions people keep asking
 *  and the open missing-knowledge reports. `older_misses` counts those that wait, in a
 *  namespace with a mirrored source, for searches recorded before the mirror rule to
 *  expire. */
export interface CuratorQuestionCount {
  code: string;
  title: string;
  count: number;
}

/** One thing the curator needs before it runs in the namespace. `title` is the server's
 *  words for what holds when it is met. */
export interface CuratorSetup {
  code: string;
  title: string;
  /** `pass`, `opinions` for what the model's opinions need as well, `drafts` for what a
   *  question needs to be counted as draftable, or `repeated_questions` for what only a
   *  repeated question needs. */
  needed_for: string;
  met: boolean;
  /** The role that can change it: `operator`, `org_admin` or `namespace_admin`. */
  changed_by: string;
}

/** The namespace's daily cost cap and the curator's share of it, in USD. */
export interface CuratorBudget {
  /** 0 for a namespace with no cap. */
  cap_usd: number;
  spent_24h_usd: number;
  curator_cap_usd: number;
  curator_spent_24h_usd: number;
  /** Why the figures were not computed, or "". */
  unavailable?: string;
}

/** A code of a closed set with the server's words for it. */
export interface CuratorCode {
  code: string;
  title: string;
}

/** What the deployment's model answered about one pending proposal. */
export interface CuratorOpinion {
  memory_id: string;
  verdict: CuratorCode;
  reason: CuratorCode;
  /** Sent only by a server one release behind, for an opinion given under an earlier
   *  revision of the guide: `opinionsByProposal` reads such an item as withheld. */
  earlier_guide?: boolean;
}

/** A pending proposal whose stored opinion is not served. `title` is the server's words
 *  for `reason`: `proposal_changed` or `evidence_changed`. */
export interface CuratorWithheldOpinion {
  memory_id: string;
  reason: string;
  title: string;
}

/** The namespace's newest request for the model's opinion on chosen proposals. */
export interface CuratorRequest {
  request_id: string;
  /** `queued` until the curator's worker takes it, then `running`; `done`, `expired`,
   *  `abandoned` or `mode_changed` once it ended. */
  state: string;
  /** When the request was filed. */
  filed_at: string;
  /** The proposals the request names, and the opinions it stored. */
  asked: number;
  answered: number;
  calls: number;
  /** What the calls cost; null when a call's model has no listed price. */
  usd: number | null;
  /** Why the model work stopped before the last proposal, and the server's words for it;
   *  "" when it did not. */
  model: string;
  model_title: string;
}

/** What the report says about one proposal's opinion: the verdict served, or why none is. */
export type OpinionOnProposal = { served: CuratorOpinion } | { withheld: CuratorWithheldOpinion };

/** The `opinions` section by proposal id: the served verdict or the withheld entry. A
 *  proposal with neither has no key. An item marked `earlier_guide` reads as withheld for
 *  `evidence_changed`, and an answer with no `withheld` list as one that withholds nothing
 *  else. */
export function opinionsByProposal(answer: CuratorStatus): Map<string, OpinionOnProposal> {
  const out = new Map<string, OpinionOnProposal>();
  for (const withheld of answer.opinions?.withheld ?? []) out.set(withheld.memory_id, { withheld });
  for (const o of answer.opinions?.items ?? []) {
    const withheld = { memory_id: o.memory_id, reason: "evidence_changed", title: "Guide changed since opinion" };
    out.set(o.memory_id, o.earlier_guide ? { withheld } : { served: o });
  }
  return out;
}

/** The newest weekly reminder posted to the namespace's reminder inbox. */
export interface CuratorLastReminder {
  task_id: string;
  /** The ISO week the reminder was posted for. */
  week: string;
  /** The task's status now: `blocked` while it waits, else what ended it. */
  status: string;
  created_at: string;
}

/** The namespace's items under stewardship in counts, and where its weekly reminder goes. */
export interface CuratorStewardship {
  /** Items per state; a state with no item is left out. */
  by_state?: Record<string, number>;
  nobody_to_act?: number;
  /** The inbox the namespace named for its reminder, or "". */
  reminder_inbox?: string;
  /** Whether the named inbox is still one the namespace owns; false when none is named. */
  inbox_ok?: boolean;
  last_reminder?: CuratorLastReminder | null;
  /** `too_large` when the counts were not computed and the reminder fields were;
   *  `unreadable` when no field was filled; "" when the section was computed. */
  unavailable?: string;
}

/** Whether the quotes a draft rests on stand in the document revision it cites, checked
 *  under the caller's token when the report was read. */
export interface CuratorDraftEvidence {
  /** `found`, `not_in_cited_revision` or `unchecked`. */
  verdict: string;
  /** Why, for a verdict other than `found`, as the server's code; "" with `found`. */
  reason?: string;
  /** With `found`: the document's text around the quotes, as plain text. */
  passage?: string;
  /** With `found`: each quote's [start, end] in code points of `passage`, in order and apart. */
  quote_spans?: number[][];
}

/** One drafted answer that waits for review, beside what a reviewer checks it against. */
export interface CuratorDraft {
  candidate_id: string;
  memory_key: string;
  /** The server's hash of the draft's text, the one `learnings.list` serves for it. */
  content_sha256: string;
  /** The question the draft answers; null once it is no longer kept. */
  question?: string | null;
  /** `current` or `expired`. */
  question_state?: string;
  /** The missing-knowledge report the draft answers; "" for one that answers a question. */
  report_id?: string;
  source_uri?: string;
  revision?: number;
  /** Who wrote the cited revision, and when; "" and null unless its text was compared. */
  source_actor?: string;
  source_class?: string;
  source_ingested_at?: string | null;
  run_id?: string;
  evidence: CuratorDraftEvidence;
}

/** The curator's drafted answers of the namespace that wait for review. */
export interface CuratorDrafts {
  open: number;
  /** The most that may wait. */
  cap: number;
  items: CuratorDraft[];
  /** Why the section lists nothing, or "". */
  unavailable?: string;
  /** The drafts decided in the last 30 days: accepted, rejected, and rewritten by their
   *  reviewer. A server on an earlier build sends none of the three. */
  accepted_30d?: number;
  rejected_30d?: number;
  rewritten_30d?: number;
}

/** Every section is optional: a server on an earlier build answers the ones it has. So is
 *  the state of the scheduled pass, which such a server does not send. */
export interface CuratorStatus {
  /** The curator mode the namespace's registry row holds. */
  mode?: string;
  /** Whether the scheduled pass runs in the namespace: `off`, `deployment_off`, `waiting`,
   *  `overdue`, `failed` or `ok`. */
  state?: string | null;
  /** When the next pass is due; null where none will run. */
  next_due_at?: string | null;
  last_pass?: CuratorLastPass | null;
  /** What the curator needs, each with whether it is met. */
  setup?: CuratorSetup[];
  /** Whether the namespace has an active mirrored document source; absent from an earlier
   *  build. */
  mirrored_source?: boolean;
  /** The server's words for which searches count in such a namespace, else "". */
  mirrored_source_note?: string;
  proposals?: CuratorProposals | null;
  flagged?: CuratorFlagged | null;
  stale?: CuratorFindings | null;
  primer?: CuratorPrimer | null;
  pin?: CuratorFindings | null;
  unpin?: CuratorFindings | null;
  opinions?: {
    items: CuratorOpinion[];
    withheld?: CuratorWithheldOpinion[];
    unavailable?: string;
    /** Null for a namespace with no request; a server one release behind sends none. */
    request?: CuratorRequest | null;
  } | null;
  budget?: CuratorBudget | null;
  stewardship?: CuratorStewardship | null;
  drafts?: CuratorDrafts | null;
  /** What the answer could not read, such as "curator.status: prerequisite_unread (guide)"
   *  for a prerequisite whose read failed and which `setup` lists as not met. */
  degraded?: string[];
}

/** POST /v1/curator.status (admin): what in the namespace needs a person. Every section,
 *  or the ones `sections` names. `limit` is the most findings a section lists; the answer
 *  carries no total. `memoryIds` names the proposals whose opinions are asked for, and
 *  `candidateIds` the review candidates the `drafts` section lists. */
export async function curatorStatus(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit: number; sections?: string[]; memoryIds?: string[]; candidateIds?: string[] } & RequestOpts,
): Promise<CuratorStatus> {
  const body = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit,
    ...(opts.sections ? { sections: opts.sections } : {}),
    ...(opts.memoryIds ? { memory_ids: opts.memoryIds } : {}),
    ...(opts.candidateIds ? { candidate_ids: opts.candidateIds } : {}),
  };
  return post<CuratorStatus>("/v1/curator.status", body, opts.signal);
}

/** A proposal a request for opinions asks about. */
export interface CuratorAsked {
  memory_id: string;
  memory_key: string;
}

/** An id a request does not ask about. `title` is the server's words for `code`. */
export interface CuratorPassedOver {
  memory_id: string;
  /** The proposal's key; "" for an id that names no pending proposal of the namespace. */
  memory_key: string;
  code: string;
  title: string;
}

/** The plan of a request for opinions, and for a sent one the request that was filed. */
export interface CuratorOpinionsRequest {
  dry_run: boolean;
  asked: CuratorAsked[];
  passed_over: CuratorPassedOver[];
  /** `usd` is null when the deployment's model has no listed price. */
  estimate: { calls: number; usd: number | null; priced: boolean };
  /** The longest the request waits before the curator's worker reads it, in seconds. */
  starts_within_s: number;
  /** The request filed; "" for a plan and when nothing was asked. */
  request_id: string;
  /** `queued` once filed, `nothing_to_ask` when every id was passed over, "" for a plan. */
  state: string;
}

/** POST /v1/curator.opinions_request (admin): the plan of a request for the model's
 *  opinion on the proposals `memoryIds`, at most 20; with `dryRun` false the request is
 *  filed and cannot be withdrawn. */
export async function curatorOpinionsRequest(
  id: Pick<Identity, "org" | "namespace">,
  opts: { memoryIds: string[]; dryRun: boolean } & RequestOpts,
): Promise<CuratorOpinionsRequest> {
  const body = { org: id.org, namespace: id.namespace, memory_ids: opts.memoryIds, dry_run: opts.dryRun };
  return post<CuratorOpinionsRequest>("/v1/curator.opinions_request", body, opts.signal);
}
