// The Agent use tab's and the session timeline's arithmetic and words: sums of the report's
// rows, rates as their two counts, the badges that word a decision and a follow-up, and a
// step's time after the session's start. Pure; only the tab's lazy chunk imports it.
import type { BadgeState } from "@clickhouse/click-ui/Badge";
import type { CodeRepoSummary } from "../api/code";
import type { AgentUseRow, McpUse, Outcomes, Ratio, ReasonCount } from "../api/agentUse";
import {
  CLIENT_ORDER,
  DECISION_STATE,
  DECISION_WORDS,
  FOLLOW_TIPS,
  FOLLOW_WORDS,
  REASON_WORDS,
  isClientId,
} from "./agentUseWords";
import { parseChTime } from "./chTime";
import { ApiError } from "./errors";
import { fmtInt } from "./format";

/** Rows summed: every count and both counts of every rate, so each rate stays exact. */
export interface AgentUseSum {
  checked: number;
  eligible: number;
  answered: number;
  ran_locally: number;
  no_full_answer: number;
  observed: number;
  /** Merged by reason, count descending. */
  ran_locally_reasons: ReasonCount[];
  no_full_answer_reasons: ReasonCount[];
  outcomes: Outcomes;
  answered_of_eligible: Ratio;
  answered_of_checked: Ratio;
  re_ran_or_worked_around: Ratio;
  /** null when every summed row is null (not measured). */
  tokens_saved_net: number | null;
  /** The clients a null tokens figure left out of the sum (with calls checked), in CLIENT_ORDER. */
  unmeasured: string[];
  sessions: number;
  mcp: McpUse;
  new_ops: Record<string, number>;
}

const COUNTS = ["checked", "eligible", "answered", "ran_locally", "no_full_answer", "observed", "sessions"] as const;
const RATIOS = ["answered_of_eligible", "answered_of_checked", "re_ran_or_worked_around"] as const;
const OUTCOMES: readonly (keyof Outcomes)[] = ["followed", "re_ran", "worked_around", "none"];
const MCP: readonly (keyof McpUse)[] = [
  "calls",
  "sessions",
  "abstained",
  "followed",
  "fell_back",
  "unattributed_calls",
];

function mergeReasons(into: Map<string, ReasonCount>, reasons: readonly ReasonCount[]): void {
  for (const r of reasons) {
    const had = into.get(r.reason);
    into.set(r.reason, had ? { ...had, count: had.count + r.count, tokens: had.tokens + r.tokens } : { ...r });
  }
}

const byCount = (a: ReasonCount, b: ReasonCount) => b.count - a.count || a.reason.localeCompare(b.reason);
const clientRank = (c: string) => (isClientId(c) ? CLIENT_ORDER.indexOf(c) : CLIENT_ORDER.length);

/** The rows summed in O(rows + reasons). A session has one client, so sessions add up. */
export function sumRows(rows: readonly AgentUseRow[]): AgentUseSum {
  const sum: AgentUseSum = {
    checked: 0,
    eligible: 0,
    answered: 0,
    ran_locally: 0,
    no_full_answer: 0,
    observed: 0,
    ran_locally_reasons: [],
    no_full_answer_reasons: [],
    outcomes: { followed: 0, re_ran: 0, worked_around: 0, none: 0 },
    answered_of_eligible: { num: 0, den: 0 },
    answered_of_checked: { num: 0, den: 0 },
    re_ran_or_worked_around: { num: 0, den: 0 },
    tokens_saved_net: null,
    unmeasured: [],
    sessions: 0,
    mcp: { calls: 0, sessions: 0, abstained: 0, followed: 0, fell_back: 0, unattributed_calls: 0 },
    new_ops: {},
  };
  const ranLocally = new Map<string, ReasonCount>();
  const noFullAnswer = new Map<string, ReasonCount>();
  const unmeasured = new Set<string>();
  for (const r of rows) {
    for (const k of COUNTS) sum[k] += r[k];
    for (const k of RATIOS) {
      sum[k].num += r[k].num;
      sum[k].den += r[k].den;
    }
    for (const k of OUTCOMES) sum.outcomes[k] += r.outcomes[k];
    for (const k of MCP) sum.mcp[k] += r.mcp[k];
    for (const [op, n] of Object.entries(r.new_ops)) sum.new_ops[op] = (sum.new_ops[op] ?? 0) + n;
    mergeReasons(ranLocally, r.ran_locally_reasons);
    mergeReasons(noFullAnswer, r.no_full_answer_reasons);
    if (r.tokens_saved_net !== null) sum.tokens_saved_net = (sum.tokens_saved_net ?? 0) + r.tokens_saved_net;
    else if (r.checked > 0) unmeasured.add(r.client);
  }
  sum.ran_locally_reasons = [...ranLocally.values()].sort(byCount);
  sum.no_full_answer_reasons = [...noFullAnswer.values()].sort(byCount);
  sum.unmeasured = [...unmeasured].sort((a, b) => clientRank(a) - clientRank(b));
  return sum;
}

/** Rows by calls checked, most first, then in CLIENT_ORDER. */
export function byChecked<T extends { checked: number; client: string }>(rows: readonly T[]): T[] {
  return [...rows].sort((a, b) => b.checked - a.checked || clientRank(a.client) - clientRank(b.client));
}

/** The rows of each week summed across clients, newest week first. */
export function byWeek(rows: readonly AgentUseRow[]): { week: string; sum: AgentUseSum }[] {
  const weeks = new Map<string, AgentUseRow[]>();
  for (const r of rows) {
    const list = weeks.get(r.week);
    if (list) list.push(r);
    else weeks.set(r.week, [r]);
  }
  return [...weeks.entries()]
    .sort(([a], [b]) => b.localeCompare(a))
    .map(([week, list]) => ({ week, sum: sumRows(list) }));
}

/** A rate as its counts: "11 of 12 eligible". */
export function ofText(r: Ratio, noun: string): string {
  return `${fmtInt(r.num)} of ${fmtInt(r.den)} ${noun}`;
}

/** A rate as a share from 0 to 1; 0 when there is no rate. */
export function share(r: Ratio): number {
  return r.den > 0 ? Math.min(1, Math.max(0, r.num / r.den)) : 0;
}

/** A net tokens figure; null is "not measured", never 0, and a loss stays negative. */
export function tokensText(t: { tokens_saved_net: number | null }): string {
  return t.tokens_saved_net === null ? "not measured" : fmtInt(t.tokens_saved_net);
}

/** A decision and its reason as a badge: the words, the code in the tip. Without `prefix` the
 *  reason's words stand alone, where a heading already says the decision. A reason this
 *  build has no words for shows its code. */
export function decisionBadge(
  decision: string,
  reason: string,
  prefix = true,
): { text: string; tip: string; state: BadgeState } {
  const known = Object.hasOwn(DECISION_WORDS, decision) ? (decision as keyof typeof DECISION_WORDS) : null;
  const decided = known ? DECISION_WORDS[known] : decision;
  const state = known ? DECISION_STATE[known] : "neutral";
  if (!reason) return { text: decided, tip: `Code: ${decision}.`, state };
  const [words, hint] = REASON_WORDS[reason] ?? [reason, ""];
  return {
    text: prefix ? `${decided}: ${words}` : words,
    tip: hint ? `${hint} Code: ${reason}.` : `Code: ${reason}.`,
    state,
  };
}

const FOLLOW_STATE: Partial<Record<keyof typeof FOLLOW_WORDS, BadgeState>> = {
  followed: "success",
  re_ran: "warning",
  worked_around: "warning",
};

/** What the agent did after an answer, as a badge: re-ran and worked around are warnings, the
 *  answers to improve. Null for nothing related or none recorded; a follow-up this build has no
 *  words for shows its code. */
export function followBadge(follow: string): { text: string; tip: string; state: BadgeState } | null {
  if (!follow || follow === "none") return null;
  if (!Object.hasOwn(FOLLOW_WORDS, follow)) return { text: follow, tip: `Code: ${follow}.`, state: "neutral" };
  const f = follow as keyof typeof FOLLOW_WORDS;
  return { text: FOLLOW_WORDS[f], tip: `${FOLLOW_TIPS[f]} Code: ${f}.`, state: FOLLOW_STATE[f] ?? "neutral" };
}

/** The whole hours, minutes and seconds from `fromIso` to `toIso`; 0 for a time before it. */
function elapsed(fromIso: string, toIso: string): [number, number, number] {
  const from = parseChTime(fromIso)?.getTime() ?? 0;
  const to = parseChTime(toIso)?.getTime() ?? from;
  const s = Math.max(0, Math.floor((to - from) / 1000));
  return [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60];
}

const pad = (n: number) => String(n).padStart(2, "0");

/** A step's time after the session started: "+0:42", "+12:04", "+1:02:03". */
export function elapsedText(fromIso: string, toIso: string): string {
  const [h, m, s] = elapsed(fromIso, toIso);
  return h > 0 ? `+${h}:${pad(m)}:${pad(s)}` : `+${m}:${pad(s)}`;
}

/** What `elapsedText` says, for a screen reader: "12 min 4 s after the session started". */
export function elapsedLabel(fromIso: string, toIso: string): string {
  const [h, m, s] = elapsed(fromIso, toIso);
  const parts = [h > 0 && `${h} h`, m > 0 && `${m} min`, (s > 0 || h + m === 0) && `${s} s`];
  return `${parts.filter(Boolean).join(" ")} after the session started`;
}

/** The report's 422 when its statements outran the op's budget: the scope is too busy for
 *  the window asked, and a shorter window, one branch or one client fits. */
export function isReportTooBig(e: unknown): boolean {
  return e instanceof ApiError && e.code === "SCOPE_TOO_LARGE";
}

/** A branch namespace as its branch's name, from the repository's branches; else the namespace. */
export function branchLabel(namespace: string, siblings: readonly CodeRepoSummary[]): string {
  return siblings.find((s) => s.namespace === namespace)?.branch ?? namespace;
}
