// A person's review of a decision (decision.review): confirm it as written, edit and
// confirm it, mark it wrong, or withdraw their own confirmation or mark. Mirrors
// DecisionReviewInput and DecisionReviewOutput in server/memory/api/models_decision.py;
// imported by path, so it rides in the memory drawer's chunk alone.
import { post, type DecisionConfirmation } from "../api";

/** What a person does to a decision with decision.review. */
export type ReviewAction = "confirm" | "correct" | "reject" | "withdraw";

/** The fields a correction changes: only those sent change. */
export interface CorrectedFields {
  outcome?: string;
  reasoning?: string;
  alternatives?: string[];
}

export interface ReviewResult {
  /** False for a repeat, which wrote no record. */
  changed: boolean;
  memory_id: string;
  namespace: string;
  version: number;
  content_sha256: string;
  status: string;
  confirmation: DecisionConfirmation;
  review_id: string;
  /** Who the record names: `human:<subject>`, or `process:<subject>` for a service account. */
  actor?: string;
  check_flags_reviewed: number;
  sha256_before: string;
  participant: boolean;
  /** True when this withdraw reopened a decision marked wrong. */
  reopened?: boolean;
  /** True when a namespace admin's withdraw undid another person's mark. */
  as_admin?: boolean;
  degraded?: string[];
}

/** Review the decision `memoryId`: confirm it as written, correct it (`fields`, then
 *  confirmed) or mark it wrong (`reason`), at the content hash `ifMatch` the caller read;
 *  or withdraw the caller's own confirmation or mark (a namespace admin's withdraw also
 *  reopens another person's). A review of other content than `ifMatch` is refused with 409. */
export async function reviewDecision(
  id: { org: string; namespace: string },
  memoryId: string,
  action: ReviewAction,
  opts: { ifMatch?: string; note?: string; fields?: CorrectedFields; reason?: string } = {},
): Promise<ReviewResult> {
  return post<ReviewResult>("/v1/decision.review", {
    org: id.org,
    namespace: id.namespace,
    memory_id: memoryId,
    action,
    ...(opts.ifMatch ? { if_match_sha256: opts.ifMatch } : {}),
    ...(opts.fields ? { fields: opts.fields } : {}),
    ...(opts.reason ? { reason: opts.reason } : {}),
    ...(opts.note ? { note: opts.note } : {}),
  });
}
