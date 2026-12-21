import type { CodeRepoSummary, WhoAmI } from "../api";
import { GROUP_NAME_PATTERN, MAX_GROUP_MEMBERS, MIN_GROUP_MEMBERS, type RepositoryGroup } from "../api/repoGroups";
import { needsMaintainer } from "./callReason";
import { serverDecides } from "./namespaceRole";
import { rolePerRow } from "./role";
import { andList } from "./format";
import type { JoinState } from "./joinActions";
import { branchOrder, branchState } from "./repositoryCard";

/**
 * Repository groups on the Repositories page, joined with the page's `code.repos` rows: a
 * member's standing (readable, maintained, how it is joined) is the row the caller already
 * sees, so a group carries no per-member fields. The server names only the members the
 * caller may read or request, and counts the rest. Pure: nothing here reads or renders.
 */

const NAME_RE = new RegExp(GROUP_NAME_PATTERN);
// One collator for every sort (`localeCompare` builds one per call).
const BY_NAME = new Intl.Collator();

/** A group member as the caller sees it. */
export interface MemberView {
  namespace: string;
  /** "acme/app @ main", else the namespace. */
  label: string;
  /** The caller's `code.repos` row, when the page lists one. */
  row: CodeRepoSummary | null;
  readable: boolean;
  maintainer: boolean;
  /** Where the caller stands on the branch (`branchState`), or "unlisted" without a row. */
  state: JoinState | "unlisted";
}

export type ReposByNamespace = ReadonlyMap<string, CodeRepoSummary>;

function memberView(namespace: string, byNs: ReposByNamespace, delegated: boolean, requestOnly = false): MemberView {
  const row = byNs.get(namespace) ?? null;
  return {
    namespace,
    label: row ? `${row.repo} @ ${row.branch}` : namespace,
    row,
    readable: !requestOnly && row !== null && row.readable !== false,
    maintainer: row?.my_role === "admin",
    state: row ? branchState(row, delegated) : "unlisted",
  };
}

/** The members the server names, in stored order. One the server lists as request-only
 *  (`unreadable`) is never readable here, whatever an older page row says. */
export function memberViews(g: RepositoryGroup, byNs: ReposByNamespace, delegated = false): MemberView[] {
  const requestOnly = new Set(g.unreadable);
  return g.members.map((ns) => memberView(ns, byNs, delegated, requestOnly.has(ns)));
}

/** The labels of the `members` the caller does not maintain, in their order. */
function notMaintained(members: readonly string[], byNs: ReposByNamespace): string[] {
  return members
    .map((ns) => memberView(ns, byNs, false))
    .filter((v) => !v.maintainer)
    .map((v) => v.label);
}

/** "1 repository", "3 repositories". */
export const repositories = (n: number) => `${n} repositor${n === 1 ? "y" : "ies"}`;

/** Why the caller cannot edit or delete `g`, or null when the server says it maintains
 *  every member. A token whose role is its own on each repository (`rolePerRow`) is told the
 *  server decides, as `needsRole` tells it where its role there is not read. */
export function changeReason(g: RepositoryGroup, byNs: ReposByNamespace, whoami: WhoAmI | null): string | null {
  if (g.maintainer) return null;
  if (g.hidden_members > 0)
    return `This group holds ${repositories(g.hidden_members)} you cannot see; only someone who maintains every member can change it.`;
  const labels = notMaintained(g.members, byNs);
  if (labels.length === 1) return needsMaintainer(labels[0], whoami);
  if (labels.length > 1)
    return whoami && rolePerRow(whoami)
      ? serverDecides(andList(labels))
      : `Needs maintainer on ${andList(labels)}. A maintainer of each can grant that.`;
  // The page's rows say every named member is maintained; the server counts one no longer
  // indexed, or read a newer grant.
  return "Only someone who maintains every member of this group can change it.";
}

/** What is wrong with a new group's name, or null. `taken` holds the names of the groups
 *  the caller sees; one it cannot see answers 409 on create. */
export function groupNameProblem(name: string, taken: ReadonlySet<string>): string | null {
  if (!NAME_RE.test(name))
    return "Use lowercase letters, digits and hyphens, starting with a letter or digit, up to 63 characters.";
  if (taken.has(name)) return `A group named ${name} exists. Open it from the list to change it.`;
  return null;
}

/** What is wrong with the chosen members, or null: the count, then each one the caller does
 *  not maintain, since the server needs maintainer on every member. */
export function membersProblem(chosen: readonly string[], byNs: ReposByNamespace): string | null {
  if (chosen.length < MIN_GROUP_MEMBERS) return "Choose at least two branches.";
  if (chosen.length > MAX_GROUP_MEMBERS)
    return `A group holds at most ${MAX_GROUP_MEMBERS} branches; ${chosen.length} are chosen.`;
  const labels = notMaintained(chosen, byNs);
  if (labels.length === 1)
    return `You do not maintain ${labels[0]}. A maintainer of it can add it to a group, or you can ask to maintain it.`;
  return labels.length
    ? `You do not maintain ${andList(labels)}. A maintainer of each can add it to a group, or you can ask to maintain it.`
    : null;
}

/** The dialog's checklist: every branch the caller reads, plus the group's current
 *  `members`, by repository and then branch (`branchOrder`); a member the page lists no row
 *  for comes last, by namespace. */
export function choices(repos: readonly CodeRepoSummary[], members: readonly string[]): MemberView[] {
  const byNs = new Map(repos.map((r) => [r.namespace, r]));
  const listed = repos
    .filter((r) => r.readable !== false || members.includes(r.namespace))
    .sort((a, b) => BY_NAME.compare(a.repo, b.repo) || branchOrder(a, b))
    .map((r) => memberView(r.namespace, byNs, false));
  const unlisted = members
    .filter((ns) => !byNs.has(ns))
    .sort(BY_NAME.compare)
    .map((ns) => memberView(ns, byNs, false));
  return [...listed, ...unlisted];
}
