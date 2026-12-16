// The `memory.definitions.*` client, imported from here rather than through the `api.ts`
// barrel: only the Review queue's Definitions tab calls it.
import { post } from "../api";
import type { Coverage, Identity, RequestOpts } from "../api";
import { getMemory, rowFields } from "./memory";

/** A name a governed definition loses to another governed definition that holds it. */
export interface LostName {
  /** The name as its definition writes it. */
  name: string;
  /** The key of the definition that serves the name. */
  winner: string;
}

export interface DefinitionEntry {
  memory_key: string;
  promoted_at: string;
  /** Past the ceiling: its source is not read, so it carries no term, verdict or names. */
  capped: boolean;
  term: string | null;
  aliases: string[];
  verdict: "governed" | "lapsed" | null;
  /** Why a lapsed one lapsed. A string, so a reason a newer server adds still renders. */
  lapse_reason: string | null;
  lost: LostName[];
}

export interface DefinitionList {
  /** The namespace's live shared definitions, those past the ceiling included. */
  count: number;
  /** How many of the most recently shared are checked. */
  ceiling: number;
  /** At most twice the ceiling, the most recently shared first. */
  definitions: DefinitionEntry[];
  /** Set when a record time was sent: what the answer covers. An answer to such a read
   *  without it is today's list. */
  coverage?: Coverage | null;
}

/** POST /v1/memory.definitions.list (admin): the namespace's shared definitions, each with
 *  whether it is governed. With `known_as_of`, a record time, those shared then; the field
 *  is sent only when set. */
export async function listDefinitions(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts & { known_as_of?: string | null } = {},
): Promise<DefinitionList> {
  return post<DefinitionList>(
    "/v1/memory.definitions.list",
    { org: id.org, namespace: id.namespace, ...(opts.known_as_of ? { known_as_of: opts.known_as_of } : {}) },
    opts.signal,
  );
}

/** What a definition says it applies to; a key it does not declare is absent. */
export interface AppliesTo {
  team?: string;
  product?: string;
  /** The first and the last day of the period it applies in, each `YYYY-MM-DD`, both inclusive. */
  effective_from?: string;
  effective_to?: string;
  /** The reviewer's reason. It tells no two definitions apart. */
  note?: string;
}

/** An open problem report on a claim's current text, as the server serves it to this
 *  caller: no words and no reporter. */
export interface DefinitionClaimReport {
  report_id: string;
  /** The report's kind and state. Strings, so a value a newer server adds still renders. */
  kind: string;
  state: string;
  updated_at: string;
}

/** One live namespace-wide definition that holds a disputed name. */
export interface DefinitionClaim {
  memory_key: string;
  memory_id: string;
  version: number;
  content_sha256: string;
  /** As the definition writes them. */
  term: string;
  aliases: string[];
  /** The definition's `body`; null when it has none, and it is then compared by its whole value. */
  body: string | null;
  /** What the definition declares it applies to. Absent from a server that reads none. */
  applies_to?: AppliesTo;
  /** The scope stored on the definition is one the server does not accept: it declares
   *  nothing. Absent from a server one release behind. */
  applies_to_invalid?: boolean;
  // A server one release behind sends none of the five below.
  /** Who wrote the current version: `human:<subject>` or `process:<subject>`. */
  actor?: string;
  /** How the current version's content entered memory. */
  source_class?: string;
  /** The resource the current version was lifted from; "" when none. */
  source_resource_id?: string;
  /** The open problem reports on this text that the caller may read, the latest change
   *  first: every one for an administrator, the caller's own for anyone else. */
  reports?: DefinitionClaimReport[];
  /** The caller may read more reports on this text than `reports` lists. */
  reports_incomplete?: boolean;
}

/** A recorded decision that two of a dispute's definitions both apply. */
export interface DefinitionException {
  memory_key_a: string;
  memory_key_b: string;
  allowed_at: string;
  /** Who recorded it, as the server names the caller. */
  allowed_by: string;
  reason: string;
  /** False once either definition's text changed: the decision no longer holds. */
  current: boolean;
}

/** A recorded confirmation that two of a dispute's definitions disagree. */
export interface DefinitionConfirmation {
  memory_key_a: string;
  memory_key_b: string;
  confirmed_at: string;
  /** Who recorded it, as the server names the caller. */
  confirmed_by: string;
  reason: string;
  /** False once either definition's text changed: the confirmation no longer counts. */
  current: boolean;
}

export interface DefinitionDispute {
  /** Every name (case and spacing folded, sorted) exactly these definitions hold. */
  names: string[];
  /** Two or more, by key. */
  claims: DefinitionClaim[];
  /** `alternatives` when the definitions that differ each declare another team, product or period;
   *  `allowed` when an admin recorded that those which declare none both apply; `confirmed`
   *  when an admin recorded that they disagree; `suspected` otherwise. Absent from a server
   *  that tells none apart, and a state this build does not hold reads as `suspected`. */
  state?: string;
  /** The decisions recorded for pairs of the claims. Absent from a server that reads none. */
  exceptions?: DefinitionException[];
  /** The confirmations recorded for pairs of the claims. Absent from a server that reads none. */
  confirmations?: DefinitionConfirmation[];
}

export interface DefinitionDisputes {
  disputes: DefinitionDispute[];
  /** Live namespace-wide definitions whose names were compared. */
  compared: number;
  /** Live rows under a definition key that were not compared. */
  skipped: number;
  /** More definitions exist than were compared. */
  capped: boolean;
  /** Names two or more definitions hold whose text was not read. */
  unread_names: string[];
  /** The request fields the server did not apply: `term` from one that filters by no name. */
  ignored_args?: string[];
  /** The problem reports could not be read: every claim's `reports` is empty whatever is filed. */
  reports_unread?: boolean;
}

/** POST /v1/memory.definitions.disputes (viewer): the names whose current definitions in the
 *  namespace differ, each with the definitions that disagree. `term` keeps the one dispute
 *  that holds that name; the field is sent only when set. */
export async function listDefinitionDisputes(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts & { term?: string | null } = {},
): Promise<DefinitionDisputes> {
  return post<DefinitionDisputes>(
    "/v1/memory.definitions.disputes",
    { org: id.org, namespace: id.namespace, ...(opts.term ? { term: opts.term } : {}) },
    opts.signal,
  );
}

type Decided = Pick<DefinitionClaim, "memory_id" | "content_sha256">;

/** POST /v1/conflicts.resolve (admin) with `decision` about two definitions, under the hash
 *  each claim was read with. */
async function decide(
  id: Pick<Identity, "org" | "namespace">,
  decision: "allow" | "confirm",
  [first, second]: [Decided, Decided],
  reason: string,
): Promise<boolean> {
  const answer = await post<{ resolved: boolean }>("/v1/conflicts.resolve", {
    org: id.org,
    namespace: id.namespace,
    memory_id: first.memory_id,
    peer_id: second.memory_id,
    decision,
    reason,
    approved_sha256: first.content_sha256,
    peer_approved_sha256: second.content_sha256,
  });
  return answer.resolved;
}

/**
 * POST /v1/conflicts.resolve (admin): records that two definitions of one name both apply,
 * under the hash each claim was read with, so a definition edited since is refused with 409
 * PRECONDITION_FAILED. False when nothing was recorded: a definition is gone, the server
 * records the decision for conflicting memories only, or a conflict once joined the two
 * (`first` lists `second` in `conflict_with`): the server then answers for that conflict,
 * and a declared scope, an edit or a delete settles the name.
 */
export const allowBoth = (id: Pick<Identity, "org" | "namespace">, first: Decided, second: Decided, reason: string) =>
  decide(id, "allow", [first, second], reason);

/**
 * POST /v1/conflicts.resolve (admin): records that two definitions of one name disagree as
 * they read now, under the hash each claim was read with, so a definition edited since is
 * refused with 409 PRECONDITION_FAILED. It prefers neither and settles nothing. False when
 * nothing was recorded, as for `allowBoth`.
 */
export const confirmDisagreement = (
  id: Pick<Identity, "org" | "namespace">,
  first: Decided,
  second: Decided,
  reason: string,
) => decide(id, "confirm", [first, second], reason);

/** The definition's stored value is no longer an object to declare a scope in: nothing is written. */
export class NotADefinition extends Error {}

/**
 * Declares what a definition applies to: reads its stored value, replaces `applies_to` in it
 * (removes it when every entry is empty) and writes the value back under the claim's hash,
 * so a definition edited since the claim was read is refused with 409 PRECONDITION_FAILED.
 * The row's other fields go back with it (`rowFields`): only the scope changes.
 */
export async function declareAppliesTo(
  id: Pick<Identity, "org" | "namespace">,
  claim: Pick<DefinitionClaim, "memory_key" | "content_sha256">,
  scope: AppliesTo,
): Promise<void> {
  // A compared definition is saved for the whole namespace: agent, user and session `-`.
  const row = { org: id.org, namespace: id.namespace, agent: "-" };
  const stored = await getMemory(row, claim.memory_key);
  const value = stored.value;
  if (!stored.found || typeof value !== "object" || value === null || Array.isArray(value)) throw new NotADefinition();
  const next: Record<string, unknown> = { ...value };
  const declared = Object.fromEntries(Object.entries(scope).filter(([, name]) => name));
  if (Object.keys(declared).length > 0) next.applies_to = declared;
  else delete next.applies_to;
  await post("/v1/memory.set", {
    ...row,
    memory_key: claim.memory_key,
    value: next,
    // Less a copy rule's mark: `rowFields` leaves out a trace memory.set refuses.
    ...rowFields(stored),
    if_match_sha256: claim.content_sha256,
  });
}
