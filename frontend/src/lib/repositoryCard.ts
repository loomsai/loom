import type { CodeRepoSummary } from "../api";
import { creatorJoins, joinState, joinsThroughCreator, type JoinState } from "./joinActions";
import {
  feedUnfilled,
  freshnessOf,
  heldRole,
  namespaceState,
  type TrackerFreshness,
  type TrackerNamespaceState,
  type TrackerSource,
  type TrackerSourceNamespace,
} from "./trackerSources";

/**
 * A repository is one card with two facets: its code and its record, so a person looking
 * for "Acme/widgets" meets the repository once, in one vocabulary. This module
 * is the pure part: it joins `code.repos` rows and `tracker.source.list` namespaces on
 * the repository name — a tracker namespace's `repos[]` names the repositories its record
 * covers — into one card per repository, and picks the card's one primary verb. Nothing
 * here reads or renders.
 *
 * Five words, both facets: Open · Join · Request access · Withdraw
 * request · Leave. A chip or a button never says a namespace slug.
 */

export type Verb = "Open" | "Join" | "Request access" | "Withdraw request" | "Leave";

/** The facet's contents, as a person names them. */
// One noun for the linked database — a tracker (issues, PRs, incidents). "issues & PRs"
// says what one holds, never what it is called.
export const RECORD_NOUN = "tracker";

/** ONE verb per state, the same five words on both facets. `closed` and `registering`
 *  have no verb: nothing can be done from here. */
export function verbForState(st: TrackerNamespaceState): Verb | null {
  switch (st) {
    case "member":
      return "Open";
    case "open":
      return "Join";
    case "approval":
      return "Request access";
    case "pending":
      return "Withdraw request";
    default:
      return null;
  }
}

/** Where the caller stands on a branch — the one rule tracker namespaces share
 * (`lib/joinActions.ts`). The role its gate admits makes a member (`my_role`): an
 * inheriting service account's creator's role too, which a join leaves as it is and a
 * leave cannot end (`leavable`). A branch read with no role (an org-readable repository)
 * where the caller holds a grant of its own is a member too, with that grant to leave.
 * Beside that role, a request of its own may wait (`waiting`). A grant of its own on a
 * branch it does not read is `held` (a delegated token's own its gate ignores), which a
 * leave ends. A restricted branch the token does not name (`token_scope`) reads as closed:
 * no join or request admits the token there; so does any other a delegated token
 * (`delegated`) does not read, where the account that created it joins
 * (`joinsThroughCreator`). */
export function branchState(
  r: Pick<
    CodeRepoSummary,
    "my_status" | "my_role" | "join_policy" | "unreadable_reason" | "readable" | "classification"
  >,
  delegated = false,
): JoinState {
  const closed =
    r.unreadable_reason === "token_scope" || (r.readable === false && joinsThroughCreator(delegated, r.classification));
  return joinState({
    member: !!r.my_role || (leavable(r) && r.readable !== false),
    pending: r.my_status === "pending",
    held: leavable(r),
    join_policy: closed ? "closed" : r.join_policy,
  });
}

const TOKEN_SCOPE_HINT = "Restricted, and this token does not name it";
export const CREATOR_HINT = "Not joinable with this token — the account that created it joins";

/** A branch closed to a delegated token where its creator's join admits it; a branch's chip,
 *  its card's summary and a repository group's member ask this. */
export function branchCreatorJoins(b: CodeRepoSummary, delegated: boolean): boolean {
  return (
    branchState(b, delegated) === "closed" &&
    b.unreadable_reason !== "token_scope" &&
    creatorJoins(b.join_policy, b.classification, delegated)
  );
}

/** Why a closed branch takes no join, where its row says more than its rule. */
export function closedHint(b: CodeRepoSummary, delegated: boolean): string | undefined {
  if (b.unreadable_reason === "token_scope") return TOKEN_SCOPE_HINT;
  return branchCreatorJoins(b, delegated) ? CREATOR_HINT : undefined;
}

/** Whether a request of the caller's own waits on a branch where it holds no grant of its
 *  own (`my_status` pending), which Withdraw ends; an inheriting account may read the
 *  branch through its creator meanwhile. */
export function waiting(r: Pick<CodeRepoSummary, "my_status">): boolean {
  return r.my_status === "pending";
}

/** Whether the caller holds a grant of their own on a branch, which Leave ends. */
export function leavable(r: Pick<CodeRepoSummary, "my_status">): boolean {
  return r.my_status === "member";
}

/** master first, then release branches newest first, then the rest. */
// One collator per order — `localeCompare` with options builds an Intl.Collator on every
// comparison (26 ms at 4x sorting 23 repositories' branches).
const NUMERIC = new Intl.Collator(undefined, { numeric: true });
const PLAIN = new Intl.Collator();
export function branchOrder(a: Pick<CodeRepoSummary, "branch">, b: Pick<CodeRepoSummary, "branch">): number {
  const rank = (x: string) => (x === "master" || x === "main" ? 0 : /^\d/.test(x) ? 1 : 2);
  const ra = rank(a.branch),
    rb = rank(b.branch);
  if (ra !== rb) return ra - rb;
  if (ra === 1) return NUMERIC.compare(b.branch, a.branch);
  return PLAIN.compare(a.branch, b.branch);
}

/** The Code facet: one repository's branches (the `RepoGroup`, kept field-for-field so
 *  the Choose-branches and Add-branch dialogs read it). */
export interface CodeFacet {
  repo: string;
  branches: CodeRepoSummary[];
  /** The branch a first join lands on: master, else the newest. */
  primary: CodeRepoSummary;
  /** Where counts and freshness are read: the first branch you read, else primary. */
  head: CodeRepoSummary;
  restricted: boolean;
  joined: CodeRepoSummary[];
  pending: CodeRepoSummary[];
  /** open + approval: what a join or a request could still add. */
  joinable: CodeRepoSummary[];
  joinedCount: number;
  pendingCount: number;
  /** The caller maintains at least one branch, so may add one. */
  maintained: boolean;
  /** The caller is a delegated token: the facet's states are `branchState(b, delegated)`. */
  delegated: boolean;
}

export function buildCodeFacet(repo: string, list: readonly CodeRepoSummary[], delegated = false): CodeFacet {
  const branches = [...list].sort(branchOrder);
  const joined = branches.filter((b) => branchState(b) === "member");
  const pending = branches.filter((b) => branchState(b) === "pending");
  return {
    repo,
    branches,
    primary: branches[0],
    head: joined[0] ?? branches[0],
    // The class, when the server states it: a member of a restricted repository still sees
    // it as restricted, whatever their own standing.
    restricted: branches.every((b) =>
      b.classification ? b.classification === "restricted" : branchState(b) === "approval" || b.readable === false,
    ),
    joined,
    pending,
    joinable: branches.filter((b) => ["open", "approval"].includes(branchState(b, delegated))),
    joinedCount: joined.length,
    pendingCount: pending.length,
    maintained: branches.some((b) => b.my_role === "admin"),
    delegated,
  };
}

/** A record namespace is named by its scope, not its slug. */
type RecordScope = "public" | "private";

export interface RecordNamespace {
  ns: TrackerSourceNamespace;
  source: TrackerSource;
  state: TrackerNamespaceState;
  scope: RecordScope;
  /** "Public" or "Private"; the namespace name when two share a scope. */
  label: string;
  /** Closed to a delegated token where its creator's join admits it (`creatorJoins`), inside
   *  the token's claim: outside it no grant reaches a tracker namespace (`authz.delegated_role`). */
  creator: boolean;
}

/** The Tracker facet: the tracker namespace(s) whose `repos` name the repository. */
export interface RecordFacet {
  namespaces: RecordNamespace[];
  /** Distinct sources behind the namespaces, in first-seen order. */
  sources: TrackerSource[];
  /** The first source that carries counts, else null. */
  freshness: TrackerFreshness | null;
  /** That source holds nothing and no feed run was reported (`feedUnfilled`). */
  unfilled: boolean;
  /** Every source lacks a credential: nothing can be read yet. */
  unconfigured: boolean;
  restricted: boolean;
  joined: RecordNamespace[];
  pending: RecordNamespace[];
  /** Admin held (`heldRole`) on one of the namespaces. */
  maintained: boolean;
}

function scopeOf(ns: Pick<TrackerSourceNamespace, "classification">): RecordScope {
  return ns.classification === "restricted" ? "private" : "public";
}

const SCOPE_LABEL: Record<RecordScope, string> = { public: "Public", private: "Private" };

export function buildRecordFacet(
  entries: ReadonlyArray<{ ns: TrackerSourceNamespace; source: TrackerSource }>,
  delegated = false,
  claim?: readonly string[],
): RecordFacet {
  const byScope = new Map<RecordScope, number>();
  for (const e of entries) byScope.set(scopeOf(e.ns), (byScope.get(scopeOf(e.ns)) ?? 0) + 1);
  const namespaces: RecordNamespace[] = entries
    .map(({ ns, source }) => {
      const scope = scopeOf(ns);
      const state = namespaceState(ns, delegated);
      const claimed = !claim || claim.includes("*") || claim.includes(ns.namespace);
      return {
        ns,
        source,
        state,
        scope,
        label: (byScope.get(scope) ?? 0) > 1 ? ns.namespace : SCOPE_LABEL[scope],
        creator: state === "closed" && claimed && creatorJoins(ns.join_policy, ns.classification, delegated),
      };
    })
    // Public before private; then by name so the order is stable.
    .sort((a, b) =>
      a.scope === b.scope ? a.ns.namespace.localeCompare(b.ns.namespace) : a.scope === "public" ? -1 : 1,
    );
  const sources: TrackerSource[] = [];
  for (const e of entries) if (!sources.includes(e.source)) sources.push(e.source);
  const configured = sources.filter((s) => s.configured && s.breaker.state !== "unconfigured");
  const counted = sources.find((s) => freshnessOf(s) !== null);
  return {
    namespaces,
    sources,
    freshness: counted ? freshnessOf(counted) : null,
    unfilled: counted !== undefined && feedUnfilled(counted),
    unconfigured: sources.length > 0 && configured.length === 0,
    restricted: namespaces.length > 0 && namespaces.every((n) => n.scope === "private"),
    joined: namespaces.filter((n) => n.state === "member"),
    pending: namespaces.filter((n) => n.state === "pending"),
    maintained: namespaces.some((n) => heldRole(n.ns) === "admin"),
  };
}

export interface RepositoryCard {
  /** The header: `Org/repo` as configured, or as the record declares it. */
  repo: string;
  code: CodeFacet | null;
  record: RecordFacet | null;
  /** Every facet namespace needs a maintainer's approval (or is closed). */
  restricted: boolean;
  /** The caller maintains a facet namespace: the Settings disclosure renders. */
  maintained: boolean;
  joinedCount: number;
  pendingCount: number;
}

const norm = (repo: string) => repo.trim().toLowerCase();

/**
 * One card per repository. Code rows group by `repo`; a tracker namespace joins
 * every card whose repository its `repos[]` names; a namespace naming no
 * configured repository gets a record-only card headed by the name it
 * declares (or by its source's name when it declares none).
 */
export function buildCards(
  repos: readonly CodeRepoSummary[],
  sources: readonly TrackerSource[],
  delegated = false,
  /** whoami's `namespaces`: the token's claim. */
  claim?: readonly string[],
): RepositoryCard[] {
  const codeBy = new Map<string, { repo: string; rows: CodeRepoSummary[] }>();
  for (const r of repos) {
    const k = norm(r.repo);
    const e = codeBy.get(k) ?? { repo: r.repo, rows: [] };
    e.rows.push(r);
    codeBy.set(k, e);
  }
  const recordBy = new Map<
    string,
    { repo: string; entries: Array<{ ns: TrackerSourceNamespace; source: TrackerSource }> }
  >();
  const attach = (repo: string, ns: TrackerSourceNamespace, source: TrackerSource) => {
    const k = norm(repo);
    const head = codeBy.get(k)?.repo ?? repo;
    const e = recordBy.get(k) ?? { repo: head, entries: [] };
    if (!e.entries.some((x) => x.ns.namespace === ns.namespace)) e.entries.push({ ns, source });
    recordBy.set(k, e);
  };
  for (const s of sources) {
    for (const ns of s.namespaces) {
      if (ns.repos.length === 0) attach(s.name, ns, s);
      for (const repo of ns.repos) attach(repo, ns, s);
    }
  }
  const keys = new Set([...codeBy.keys(), ...recordBy.keys()]);
  const cards: RepositoryCard[] = [];
  for (const k of keys) {
    const c = codeBy.get(k);
    const r = recordBy.get(k);
    const repo = c?.repo ?? r?.repo;
    if (repo === undefined) continue;
    const code = c ? buildCodeFacet(c.repo, c.rows, delegated) : null;
    const record = r ? buildRecordFacet(r.entries, delegated, claim) : null;
    const joinedCount = (code?.joinedCount ?? 0) + (record?.joined.length ?? 0);
    const pendingCount = (code?.pendingCount ?? 0) + (record?.pending.length ?? 0);
    const facets = [code ? code.restricted : null, record ? record.restricted : null].filter(
      (x): x is boolean => x !== null,
    );
    const card: RepositoryCard = {
      repo,
      code,
      record,
      restricted: facets.length > 0 && facets.every(Boolean),
      maintained: (code?.maintained ?? false) || (record?.maintained ?? false),
      joinedCount,
      pendingCount,
    };
    cards.push(card);
  }
  // Repositories you read first, then the ones you can join at once, then by name.
  return cards.sort(
    (a, b) =>
      (b.joinedCount > 0 ? 1 : 0) - (a.joinedCount > 0 ? 1 : 0) ||
      (a.restricted ? 1 : 0) - (b.restricted ? 1 : 0) ||
      a.repo.localeCompare(b.repo),
  );
}

/** The header's one primary button. */
interface PrimaryAction {
  verb: Exclude<Verb, "Leave">;
  branch?: CodeRepoSummary;
  record?: RecordNamespace;
}

function codeTarget(code: CodeFacet, st: JoinState): CodeRepoSummary | undefined {
  if (branchState(code.primary, code.delegated) === st) return code.primary;
  return code.branches.find((b) => branchState(b, code.delegated) === st);
}

/**
 * Open when they read something (code first, then the record); else the
 * first facet the person cannot yet read — Join beats Request access, code
 * beats record; else Withdraw request on a pending one; else nothing.
 */
export function primaryAction(card: Pick<RepositoryCard, "code" | "record">): PrimaryAction | null {
  const { code, record } = card;
  const rec = (st: TrackerNamespaceState) => record?.namespaces.find((n) => n.state === st);
  const readBranch = code?.joined[0];
  if (readBranch) return { verb: "Open", branch: readBranch };
  const readRecord = rec("member");
  if (readRecord) return { verb: "Open", record: readRecord };
  for (const [st, verb] of [
    ["open", "Join"],
    ["approval", "Request access"],
    ["pending", "Withdraw request"],
  ] as const) {
    const b = code ? codeTarget(code, st) : undefined;
    if (b) return { verb, branch: b };
    const r = rec(st);
    if (r) return { verb, record: r };
  }
  return null;
}

/** The caller maintains the repository but this token does not name it:
 *  say so (`unreadable_reason`). The UI never offers to adopt a repository: whoever adds
 * one is its maintainer, and an indexer-registered one
 *  gets its first maintainer from an operator. */
export function maintainsOutOfScope(b: { unreadable_reason?: string | null; my_role?: string }): boolean {
  return b.unreadable_reason === "token_scope" && b.my_role === "admin";
}

export const OUT_OF_SCOPE_MAINTAINER = "Sign in again — a fresh login names the repositories you maintain.";

/** What a retirement of an index the deployment's configuration lists adds: it stays
 *  retired, and the entry is the operator's to remove. */
export const CONFIGURED_NOTE =
  "The deployment config still lists this index: it stays retired, its mirror stays the operator's, and an operator should remove its entry there.";

/** The confirmation of a retirement; `again` names what adding back re-indexes. */
export function retireMessage(
  r: Pick<CodeRepoSummary, "namespace" | "source">,
  again: "branch" | "repository",
): string {
  const base = `The index ${r.namespace} is retired now: its readers are refused from this moment, the index and the memories and documents Loom stores in its namespace are erased in the background (Holds and erasures → Erasures)${r.source === "registry" ? ", and the mirror goes if no other branch uses it" : ""}. This cannot be undone; adding the ${again} again re-indexes from scratch.`;
  return r.source === "registry" ? base : `${base} ${CONFIGURED_NOTE}`;
}

type RetiredBranch = Pick<CodeRepoSummary, "namespace" | "branch" | "source">;

/** The confirmation of a repository's retirement: it names every branch's namespace. */
export function retireAllMessage(repo: string, branches: readonly RetiredBranch[]): string {
  const names = branches.map((b) => `${b.namespace} (${b.branch})`).join(", ");
  const base = `Every branch of ${repo} you maintain is retired now: ${names}. Their readers are refused from this moment, the index and the memories and documents Loom stores in their namespaces are erased in the background (Holds and erasures → Erasures), and a mirror Loom made goes once no branch uses it. This cannot be undone; adding the repository again re-indexes from scratch.`;
  const configured = branches.some((b) => b.source !== "registry");
  return configured
    ? `${base} The deployment config lists some of them: the server may refuse one whose namespace is not the index's own, the rest stay retired, and an operator should remove their entries there.`
    : base;
}

/** The branches **Remove repository…** retires: those the caller administers through this
 *  token and the page can retire, under the name the first of them is written with, which
 *  is the call's anchor. The server matches the repository's name exactly; a card groups
 *  names case-blind. */
export function retireAllTargets<T extends { repo: string; my_role?: string; unreadable_reason?: string | null }>(
  branches: readonly T[],
  selfService = true,
): T[] {
  // With `self_service` off `code.repos` lists only configured branches, which the server
  // refuses to retire (REPO_FROM_CONFIG). A branch this token does not name is refused too.
  const mine = selfService ? branches.filter((b) => b.my_role === "admin" && !maintainsOutOfScope(b)) : [];
  const anchor = mine[0];
  return anchor ? mine.filter((b) => b.repo === anchor.repo) : [];
}

/** The namespaces a repository's retirement took off the list: those it erases, and those
 *  it retired and could not erase. */
export function retiredBy(out: {
  removed: readonly { namespace: string }[];
  refused: readonly { namespace: string; retired?: boolean }[];
}): string[] {
  return [...out.removed, ...out.refused.filter((r) => r.retired)].map((r) => r.namespace);
}

/** The two steps a repository whose documents are in a collection takes before it can be
 *  removed (`DOCUMENTS_PLACED`): its removal erases its own namespace alone. */
export const DOCUMENTS_PLACED_STEPS =
  "Its documents are in a collection. First turn them off on its Documents panel; remove the repository once the panel no longer says they are leaving.";

/** Whether a removal was refused because the repository's documents are in a collection:
 *  the thrown error's code, or a `refused` entry's. */
export function documentsPlaced(e: unknown): boolean {
  return !!e && typeof e === "object" && (e as { code?: unknown }).code === "DOCUMENTS_PLACED";
}

/** The toast after a repository's retirement: what was retired, then each branch that was not wholly. */
export function retireAllSummary(out: {
  repo: string;
  removed: readonly { namespace: string }[];
  refused: readonly { namespace: string; message: string; retired?: boolean }[];
}): string {
  const n = retiredBy(out).length;
  const done = `Retired ${n} ${n === 1 ? "branch" : "branches"} of ${out.repo}`;
  if (out.refused.length === 0) return `${done} · ${n === 1 ? "its" : "their"} rows are purging in the background`;
  // The server's message says whether a branch was left listed or retired and not erased.
  return `${done} · ${out.refused.map((r) => `${r.namespace}: ${r.message}`).join("; ")}`;
}
