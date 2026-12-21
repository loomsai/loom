import {
  isAuthDisabled,
  isProxyMode,
  storedToken,
  type CodeRepoSummary,
  type MyNamespaceEntry,
  type NamespaceInfo,
  type WhoAmI,
} from "../api";
import { OP_MIN_ROLE, RANK, type GatedOp } from "./canCall";
import {
  adminEverywhere,
  canAdministerOrgs,
  claimIn,
  hasAdminClaim,
  hasOrgAdminClaim,
  hasPlatformAdminClaim,
  isNamespaceAdmin,
  rolePerRow,
  wieldedRoles,
} from "./role";
import { loadingLine, rolesUnseen, unreadLine } from "./callReason";
import { serverDecides, type NamespaceRole } from "./namespaceRole";
import { andList } from "./format";
import { WILDCARD_NAMESPACE, isPersonalCollection, roleWord } from "./namespace";
import { isServiceSubject } from "./grantSubject";

// Apart from role.ts and canCall.ts, which the boot chunk holds: only lazy pages ask (the
// settings dialog, Spending, Users, a repository's Access tab, its card's verbs and Refresh
// now), so these gates stay out of it.

/** How the caller's token stands to a grant row on `ns` (`authz.claim_cap`). `claimed`: the
 *  token names `ns`, and a row there caps all it reaches. `uncapped`: it may reach what no row
 *  of its own caps, which the dashboard cannot see: platform authority (a platform admin reads
 *  a restricted repository), a `*` claim that does not name `ns` (none reads a restricted
 *  namespace), or a service account's (an `sa:` subject), which reads through its creator's
 *  live grant: a delegated token always (`authz._check_delegated`; every one a client holds
 *  has such a subject), and an account that inherits its creator's grants wherever its own
 *  row grants nothing live (`authz._grant_role`), which no token shows. The server reads a
 *  creator for no other subject, so a person's token is capped whatever its `sa` claim says
 *  (`loom mint-token` sets it unless told otherwise). */
export function claimStanding(whoami: WhoAmI | null, ns: string): { claimed: boolean; uncapped: boolean } {
  const unseen = hasPlatformAdminClaim(whoami) || isServiceSubject(whoami?.subject);
  const named = whoami?.namespaces ?? [];
  const names = named.includes(ns);
  return { claimed: !unseen && names, uncapped: unseen || (!names && named.includes(WILDCARD_NAMESPACE)) };
}

/** What withdrawing a request leaves: a member keeps the role they hold, and anyone else had
 *  only the request. A token that names the namespace stays capped by the withdrawn row, which
 *  goes unsaid on a repository: one readable by its org admits the token before any row caps
 *  it. A repository's admins are its maintainers. */
export const withdrawWords = ({ held, claimed = false, kind }: { held: boolean; claimed?: boolean; kind?: string }) => {
  const admin = roleWord(kind, "admin");
  return held
    ? `Keeps your current access; the request just leaves the ${admin} queue.`
    : `The ${admin}s stop seeing it.${claimed && kind !== "code" ? " Your token's access here does not come back: the withdrawn request still caps it." : ""} You can ask again any time.`;
};

const WRITER_CLAIMS = new Set(["writer", "admin", "org_admin", "platform_admin"]);

/** The flat claim reaches WRITER: what an op authorized for the org (`skip_namespace_authz`)
 *  at WRITER checks before its handler reads any grant. */
export function hasWriterClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, WRITER_CLAIMS);
}

/** The caller administers a namespace whose own grant list (`grants.list`) the screen read,
 *  rather than `namespace.list_mine`: an admin claim that reaches every namespace, or an
 *  active admin grant row. That list does not carry a scoped or delegated token's own role,
 *  which the gate checks: for such a token (`rolePerRow`) only `held`, its role there from
 *  list_mine (`roleOnNamespace`), counts. */
export function holdsAdminGrant(
  whoami: WhoAmI | null,
  grant: { role: string; status?: "active" | "pending" } | undefined,
  held: NamespaceRole | null,
): boolean {
  if (adminEverywhere(whoami)) return true;
  if (whoami && rolePerRow(whoami)) return held === "admin";
  return grant?.role === "admin" && grant.status !== "pending";
}

/** A platform admin, or an org admin of `org`, on a server with auth on. */
export function canChangeOrgAdmins(whoami: WhoAmI | null, org: string): boolean {
  return canAdministerOrgs(whoami) || (!!whoami?.authenticated && whoami.org === org && hasOrgAdminClaim(whoami));
}

/** Whether the caller may write the namespace's guide: a known writer or admin, never a
 *  personal collection; an unknown role reads. */
export function canEditGuide(role: NamespaceRole | null, namespace: string): boolean {
  return (role === "writer" || role === "admin") && !isPersonalCollection(namespace);
}

/** What a restricted namespace's gate (`server/auth/authz.py::_check_restricted`) finds
 *  missing for the caller at `role` (admin unless said): a token of the namespace's own org
 *  (`*` is no org), a token that names the namespace (`*` does not), a flat claim reaching
 *  `role`, and a direct, active grant reaching it (not one inherited through a creator).
 *  Empty when the gate admits; auth off admits all. whoami lists a token's `ns_roles` but
 *  not its `ns_write` or its creator's grant: a token with no flat roles (one scoped per
 *  namespace) has a role here the client cannot fully see, so it is `unseen`, never `claim`,
 *  and the gate stays shut on the client. */
export type RestrictedMiss = "org" | "name" | "claim" | "unseen" | "grant";

export function restrictedMisses(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  { org, namespace }: { org: string; namespace: string },
  role: "writer" | "admin" = "admin",
): RestrictedMiss[] {
  if (whoami && !whoami.authenticated) return [];
  const grant = mine?.find((m) => m.namespace === namespace);
  const misses: RestrictedMiss[] = [];
  if (whoami?.org !== org) misses.push("org");
  if (!whoami?.namespaces?.includes(namespace)) misses.push("name");
  if (rolesUnseen(whoami)) misses.push("unseen");
  else if (!(role === "admin" ? hasAdminClaim(whoami) : hasWriterClaim(whoami))) misses.push("claim");
  const reaches = !!grant && grant.role in RANK && RANK[grant.role as keyof typeof RANK] >= RANK[role];
  if (!(reaches && grant.status !== "pending" && !grant.inherited)) misses.push("grant");
  return misses;
}

// Matches server.identity.app.namespace_autoregister.AUTO_REGISTER_TAG.
export const AUTO_REGISTER_TAG = "auto-registered";

export function canUpdateNamespace(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  scope: { org: string; namespace: string },
  row: Pick<NamespaceInfo, "classification" | "completes_registration"> | null,
): boolean {
  const { namespace } = scope;
  if (row?.classification === "restricted") return restrictedMisses(whoami, mine, scope).length === 0;
  // The server's answer for the owner a first write named, which ends once someone joins.
  return isNamespaceAdmin(whoami, mine, namespace) || !!row?.completes_registration;
}

/** What the owner a first write named may do there, for its settings and its row. */
export const ownerSetupLine = (namespace: string): string =>
  `You created ${namespace} by saving to it. You can change its settings until someone else joins.`;

/** Who owns the namespace, for its settings: the caller as the owner a first write named,
 *  who changes them without an admin grant until someone joins; the owner named; or none. */
export function ownerLine(
  row: Pick<NamespaceInfo, "owner_email" | "tags" | "completes_registration">,
  namespace: string,
): string {
  if (row.completes_registration) return ownerSetupLine(namespace);
  if (row.owner_email) return `Owner: ${row.owner_email}`;
  const anyAdmin = "An admin of this namespace or of the org can change its settings and choose who manages it.";
  return row.tags.includes(AUTO_REGISTER_TAG)
    ? `No owner: the first write that created it named no person. ${anyAdmin}`
    : `No owner. ${anyAdmin}`;
}

/**
 * Why a restricted namespace's gate refuses the caller, from what `restrictedMisses` finds
 * missing: the token's parts, the direct grant, or both; with neither, the token is scoped
 * per namespace and the server decides. `what` names the thing changed ("its settings");
 * `claimRole` is the flat claim the gate asked for (admin unless said).
 */
function restrictedLine(
  misses: RestrictedMiss[],
  {
    org,
    namespace,
    name,
    adminWord,
    what,
    claimRole = "admin",
  }: { org: string; namespace: string; name: string; adminWord: string; what: string; claimRole?: "writer" | "admin" },
): string {
  const tokenMisses = [
    misses.includes("org") ? `be of ${org}` : null,
    misses.includes("name") ? `name ${namespace}` : null,
    misses.includes("claim") ? `carry ${claimRole === "admin" ? "an admin" : "a writer"} claim` : null,
  ].filter((p): p is string => p !== null);
  if (misses.includes("grant"))
    return tokenMisses.length
      ? `To change ${what}, your token must ${andList(tokenMisses)}, and you need a direct ${adminWord} grant on ${name}.`
      : `Changing ${what} needs a direct ${adminWord} grant on ${name}.`;
  return tokenMisses.length ? `To change ${what}, your token must ${andList(tokenMisses)}.` : serverDecides(name);
}

/**
 * Why a restricted namespace's gate refuses the caller at `role`, or null when it admits: the
 * loading or unread line while its grant rows are out (`useGrantRows`), else `restrictedLine`
 * from what `restrictedMisses` finds missing. `name` is what the lines call the place.
 */
export function restrictedReason(
  grants: { rows: MyNamespaceEntry[] | null; loading: boolean },
  whoami: WhoAmI | null,
  scope: { org: string; namespace: string },
  wording: { name: string; adminWord: string; what: string; role?: "writer" | "admin" },
): string | null {
  // Auth off admits all, with no grant rows to wait for.
  if (whoami?.authenticated === false) return null;
  if (grants.loading || !whoami) return loadingLine(wording.name, scope.namespace);
  if (grants.rows === null) return unreadLine(false, wording.name);
  const role = wording.role ?? "admin";
  const misses = restrictedMisses(whoami, grants.rows, scope, role);
  if (misses.length === 0) return null;
  return restrictedLine(misses, { ...scope, ...wording, claimRole: role });
}

// The flat claims, lowercased: org and platform admin reach no more than admin here.
export const CLAIM_RANK: Record<string, number> = { ...RANK, org_admin: RANK.admin, platform_admin: RANK.admin };

/** The ops `canCallOn` answers: the card's namespace-gated verbs and its Check documents. */
export type RowOp = Extract<
  GatedOp,
  | "knowledge.inspect"
  | "knowledge.add"
  | "knowledge.delete"
  | "knowledge.source.add"
  | "knowledge.source.check"
  | "knowledge.source.rotate"
  | "knowledge.source.remove"
  | "knowledge.source.sync_now"
  | "knowledge.source.set_retention"
  | "knowledge.source.set_rules"
  | "code.repo.set_documents"
>;

/** The fields of a `code.repos` row that `canCallOn` reads. */
export type RepoRow = Pick<CodeRepoSummary, "org" | "namespace" | "my_role" | "my_status" | "classification">;

/**
 * Whether the caller may call `op` on the namespace of one `code.repos` row, by the rule
 * `server/auth/authz.py::check_authorized` applies, from the token's claims and the
 * row's `my_role` (the caller's grant there, else, on a row that is not restricted, an
 * inheriting service account's creator's; a delegated token's creator's within its claim)
 * and `my_status` (from the caller's own rows):
 * - auth off with no bearer: the server checks nothing. With a stored token or the
 *   proxy's header, or before whoami has loaded, the claims are unknown here, so only
 *   the grant counts and a restricted namespace offers nothing;
 * - a delegated token (whoami's `delegated`): `my_role` is already the role its gate
 *   admits, so that alone counts;
 * - a restricted namespace (`_check_restricted`): a token of its org naming it, a claim
 *   reaching the op's role, and a grant reaching it too. No claim widens it;
 * - otherwise a grant that reaches the role, or a claim that does on a token covering
 *   the namespace (named, or `*`); a token naming a namespace where its subject holds a
 *   grant or a request is held to that grant (`claim_cap`).
 * It cannot follow what whoami and the row do not carry: per-namespace token roles,
 * `ns_write`, a revoked grant row that still caps a claim, the restricted
 * kill switch and grants under other alias spellings. The server stays the authority.
 */
export function canCallOn(op: RowOp, row: RepoRow, whoami: WhoAmI | null): boolean {
  const bearer = isProxyMode() || !!storedToken();
  if (isAuthDisabled() && !bearer) return true;
  const min = RANK[OP_MIN_ROLE[op].min];
  const grant = row.my_role ? RANK[row.my_role] : 0;
  if (!whoami || isAuthDisabled()) return row.classification !== "restricted" && grant >= min;
  if (whoami.delegated) return grant >= min;
  const claim = Math.max(0, ...wieldedRoles(whoami).map((r) => CLAIM_RANK[r.toLowerCase()] ?? 0));
  const namespaces = whoami.namespaces ?? [];
  const inOrg = whoami.org === "*" || whoami.org === row.org;
  const named = inOrg && namespaces.includes(row.namespace);
  if (row.classification === "restricted") return whoami.org === row.org && named && claim >= min && grant >= min;
  const covered = inOrg && (named || namespaces.includes("*"));
  const capped = named && (row.my_status === "member" || row.my_status === "pending");
  return grant >= min || (covered && !capped && claim >= min);
}
