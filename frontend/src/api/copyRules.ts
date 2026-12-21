// The copy rules client: a namespace's rules, the save that stores a rule or replaces the
// caller's own, the delete, a rule's preview and run, and the records its previews and
// runs left. Imported by path, so it loads with the page and not at boot.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";
import { listAuditLog, type AuditEntry } from "./auditLog";

type Scope = Pick<Identity, "org" | "namespace">;

/** What a rule selects: every condition given must hold. One of the first six is given;
 *  `updated_within_days` and `agent` only narrow a rule. A type, not an interface, so it is
 *  also the open record a stored rule's conditions are read as. */
export type CopyRuleConditions = {
  memory_type?: string;
  key_prefix?: string;
  tags_all?: string[];
  tags_any?: string[];
  pinned?: true;
  verified?: true;
  updated_within_days?: number;
  agent?: string;
  /** At least `readers` readers other than the writer were served the memory's current
   *  content within `within_days` days; needs read receipts on. */
  served_to?: { readers: number; within_days: number };
};

/** The schedule a rule's owner consented to. */
export interface CopyRuleSchedule {
  /** Hours between unattended runs, 1 to 720. */
  every_hours: number;
  /** The revision the owner previewed and consented to. */
  revision: number;
  consented_at: string;
  /** True while the rule is enabled and at `revision`: a paused rule keeps its schedule,
   *  not live. */
  live: boolean;
}

/** A rule's newest run of any kind. */
export interface CopyRuleLastRun {
  revision: number;
  /** What started it: `schedule`, `request` for a run a service account asked for, or
   *  `manual` for the owner's own run. */
  trigger: string;
  started_at: string;
  finished_at: string;
  /** `ran`, `waiting`, `refused` or `failed`, and the code that says why: `runWords` in
   *  `lib/copyRules.ts` words the two. The reason is null for a caller who neither owns
   *  the rule nor reads its source. */
  outcome: string;
  reason: string | null;
  /** Proposals the run wrote, and memories whose write failed. */
  applied: number;
  failed: number;
  /** The rule's undecided proposals when the run ended. */
  pending: number;
}

export interface CopyRule {
  rule_id: string;
  /** The namespace the rule reads; fixed for the rule's life. Blank when the caller does
   *  not read it: the server names a source only to a reader of it. */
  from_namespace: string;
  /** The conditions as stored. A rule the server cannot read may hold keys that
   *  `CopyRuleConditions` does not name. */
  conditions: Record<string, unknown>;
  /** False while the rule is paused. */
  enabled: boolean;
  /** Rises by one each time the conditions change. */
  revision: number;
  /** The subject of the person who saved the rule. */
  owner: string;
  created_at: string;
  updated_at: string;
  /** False when the server cannot read the stored conditions: the rule selects nothing. */
  readable: boolean;
  /** Null, or left out by a server that stores no schedule, for a rule with none. */
  schedule?: CopyRuleSchedule | null;
  /** The trace every proposal of the rule at this revision carries. */
  executed_as?: string;
  /** Null for a rule that never ran. The list answers it and the due time; a
   *  save's answer leaves both null. */
  last_run?: CopyRuleLastRun | null;
  /** When the rule is next due, a time in the past meaning it is due; null unless its
   *  schedule is live. */
  next_due?: string | null;
}

export interface CopyRuleList {
  rules: CopyRule[];
  /** False while the deployment makes no scheduled or requested run; a consent is stored
   *  either way. A server that leaves it out makes them. */
  unattended_runs_enabled?: boolean;
}

/** POST /v1/memory.copy_rule.list: the namespace's live rules, ordered by id, or the one
 *  `ruleId` names, an empty list when the namespace does not hold it. */
export async function listCopyRules(id: Scope, opts: { ruleId?: string } & RequestOpts = {}): Promise<CopyRuleList> {
  return post<CopyRuleList>(
    "/v1/memory.copy_rule.list",
    { org: id.org, namespace: id.namespace, ...(opts.ruleId && { rule_id: opts.ruleId }) },
    opts.signal,
  );
}

/** The whole of what a save sends for a rule. */
export interface CopyRuleBody {
  rule_id: string;
  from_namespace: string;
  conditions: Record<string, unknown>;
  enabled: boolean;
  /** Hours between unattended runs, sent with `schedule_revision`; 0 turns the schedule
   *  off. Left out, the save keeps the stored schedule. */
  schedule_hours?: number;
  /** The revision the caller previewed and consents to run unattended. */
  schedule_revision?: number;
}

export interface CopyRuleSaved {
  /** The rule as stored after the call. */
  rule: CopyRule;
  /** True when the call stored a new revision: a new rule, or changed conditions. */
  revised: boolean;
  /** The fields of the body the answering server does not know: a replica of the build
   *  before schedules names `schedule_hours` here and stores none. */
  ignored_args?: string[];
}

/** POST /v1/memory.copy_rule.set: store `rule`, or replace the caller's own rule of that
 *  id. The revision stays when only `enabled` or the schedule differs from the stored rule. */
export async function setCopyRule(id: Scope, rule: CopyRuleBody): Promise<CopyRuleSaved> {
  return post<CopyRuleSaved>("/v1/memory.copy_rule.set", { org: id.org, namespace: id.namespace, ...rule });
}

/** POST /v1/memory.copy_rule.delete: delete the rule. `deleted` is false when it was
 *  deleted already. No memory is deleted. */
export async function deleteCopyRule(id: Scope, ruleId: string): Promise<{ rule_id: string; deleted: boolean }> {
  return post<{ rule_id: string; deleted: boolean }>("/v1/memory.copy_rule.delete", {
    org: id.org,
    namespace: id.namespace,
    rule_id: ruleId,
  });
}

/** One source memory a rule evaluated, or a copy whose source the rule no longer selects.
 *  It holds no memory text. */
export interface CopyRuleRunRow {
  /** The source memory's key. */
  memory_key: string;
  /** The agent the source memory is filed under; blank for a copy whose source the rule no
   *  longer selects. */
  agent: string;
  session_id: string;
  memory_id: string;
  /** The source's content hash; blank for a memory graded high and for a copy whose source
   *  the rule no longer selects. */
  content_sha256: string;
  /** What a run does with the memory, and the code that says why: `outcomeWords` in
   *  `lib/copyRules.ts` words the two. */
  status: string;
  reason: string;
  target_memory_id: string;
}

export interface CopyRuleRun {
  rule_id: string;
  /** The revision of the conditions that were evaluated: a run names it. */
  revision: number;
  from_namespace: string;
  conditions_sha256: string;
  /** `withheld` in the answer of a service account's run when the account does not read
   *  the rule's source: the seven counts below are then null, and `rows` holds the
   *  proposals written alone. A server that never withholds leaves it out. */
  source_counts?: "served" | "withheld";
  /** Source memories the conditions select, at most 1,000. */
  matched: number | null;
  /** Memories a run would propose; 0 in the answer of a run that wrote. */
  would_apply: number | null;
  /** Memories a run leaves as they are. */
  noop: number | null;
  /** Memories a run does not copy. */
  refused: number | null;
  /** Memories whose unchanged copy the namespace holds; counted, never listed. */
  already_copied: number | null;
  /** More than 1,000 memories matched and the first 1,000 were evaluated. */
  truncated: boolean | null;
  /** How many memories each reason code names. */
  reasons: Record<string, number> | null;
  rows: CopyRuleRunRow[];
  /** False only in the answer of a call that wrote. A server that only previews leaves it,
   *  and the three counts below, out. */
  dry_run?: boolean;
  /** Proposals the call wrote. */
  applied?: number;
  /** Memories whose write failed; the next run tries them again. */
  failed?: number;
  /** The rule's undecided proposals before the call wrote. */
  pending?: number;
  /** What a service account's run was recorded as (`ran`, `waiting`, `refused`,
   *  `failed`) and the code that says why; null for a preview and for the owner's run,
   *  and the reason also where `source_counts` is `withheld`. */
  outcome?: string | null;
  reason?: string | null;
}

/** POST /v1/memory.copy_rule.run: what the rule would propose, memory by memory, with
 *  nothing written. With `revision`, the revision a preview answered, the call is a run:
 *  each new match is written as a proposal, and the answer says `dry_run: false`. */
export async function runCopyRule(
  id: Scope,
  run: { ruleId: string; limit: number; revision?: number },
  opts: RequestOpts = {},
): Promise<CopyRuleRun> {
  return post<CopyRuleRun>(
    "/v1/memory.copy_rule.run",
    {
      org: id.org,
      namespace: id.namespace,
      rule_id: run.ruleId,
      limit: run.limit,
      // A preview says it is one: it never rests on the default.
      ...(run.revision === undefined ? { dry_run: true } : { dry_run: false, revision: run.revision }),
    },
    opts.signal,
  );
}

/** The audit event a preview or a run of a rule leaves. */
const RUN_EVENT = "memory.copy_rule.run";

/** One page of the namespace's preview and run records since `since`, newest first. The
 *  answer's `next_cursor` is the `cursor` of the next, older page. */
export async function listCopyRuleRuns(
  id: Scope,
  opts: { since: string; limit: number; cursor?: string } & RequestOpts,
): Promise<{ rows: AuditEntry[]; next_cursor?: string | null }> {
  return listAuditLog(
    { org: id.org, namespace: id.namespace },
    { ...opts, event_type: RUN_EVENT, fields: ["ts", "actor", "subject", "request_id"] },
  );
}
