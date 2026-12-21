// The kinds of development knowledge a memory row can be: requirement, hypothesis,
// experiment or decision, with the state its reads serve. The types mirror
// `server/memory/api/models_kinds.py`.
import { post } from "../api";
import type { RowRef, SettledNote } from "./upstream";

type Scope = { org: string; namespace: string };

export type Kind = "requirement" | "hypothesis" | "experiment" | "decision";
export type SetAsideReason = "priority" | "constraint" | "scope" | "premise" | "other";

/** Why and when a row was set aside: not pursued, which is not shown wrong. */
export interface SetAside {
  reason: SetAsideReason;
  /** One line of at most 300 characters; "" for none. */
  note: string;
  /** The UTC day, `YYYY-MM-DD`. */
  on: string;
}

/** A row's kind and state, served on every read of a row of a kind; absent for a row of no
 *  kind and for a decision that is not set aside (its stage is `stage`). */
export interface KindState {
  kind: Kind;
  /** hypothesis open, supported or refuted; experiment planned or done; decision proposed
   *  or decided; "" for a requirement. */
  status: string;
  /** What set a hypothesis's status: an experiment's key, or `writer`; "" otherwise. */
  status_by: string;
  /** The UTC day of the assessment that set the status, `YYYY-MM-DD`; "" when none did. */
  status_on: string;
  set_aside?: SetAside | null;
}

/** One attributed claim about a hypothesis's status: an experiment's evidence edge, or its
 *  writer's stated status. */
export interface KindAssessment {
  source: "experiment" | "writer";
  memory_key: string;
  relation: string;
  outcome: "supported" | "refuted" | "open" | "none";
  by: string;
  at: string;
}

/** What `memory.set_aside` answers: every row at the key it wrote or found already as asked,
 *  the state it left, and the upstream notes it settled. */
export interface SetAsideResult {
  memory_key: string;
  rows: { memory_id: string; agent: string; user_id: string; session_id: string; changed: boolean }[];
  kind_state: KindState;
  notes_settled: SettledNote[];
}

// The row's writer identity is the identity the call acts as: the server sets aside the
// key's team rows and that user's own.
const asRow = (scope: Scope, ref: RowRef) => ({
  org: scope.org,
  namespace: scope.namespace,
  agent: ref.agent,
  user_id: ref.user_id,
  session_id: ref.session_id,
  memory_key: ref.key,
});

/** POST /v1/memory.set_aside: set the row aside for `reason`, with `note`. */
export async function setAside(
  scope: Scope,
  ref: RowRef,
  reason: SetAsideReason = "premise",
  note = "",
): Promise<SetAsideResult> {
  return post<SetAsideResult>("/v1/memory.set_aside", { ...asRow(scope, ref), reason, note });
}

/** POST /v1/memory.set_aside with `restore`: take the row back; its status stays. */
export async function restoreRow(scope: Scope, ref: RowRef): Promise<SetAsideResult> {
  return post<SetAsideResult>("/v1/memory.set_aside", { ...asRow(scope, ref), restore: true });
}
