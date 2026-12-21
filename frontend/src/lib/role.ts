import type { MyNamespaceEntry, WhoAmI } from "../api";

/**
 * Who may see admin surfaces.
 *
 * Different questions, because the server answers them differently. Each
 * admin surface uses the one its op is gated on, not a local copy:
 *
 * - `hasAdminClaim`: the flat roles the server counts reach ADMIN, the flat role a
 *   registry op's gate counts (`server/auth/authz.py::check_authorized`). It opens
 *   no `/v1/admin/*` route: those want ORG_ADMIN or PLATFORM_ADMIN.
 * - `hasOrgAdminClaim`: the flat roles the server counts reach ORG_ADMIN. The org-wide ops gate
 *   here: `admin.users`, `ops.health` and `claim_release` require ORG_ADMIN
 *   (hierarchical, so PLATFORM_ADMIN too), as does `org_admin_router` in
 *   `server/insights/app/admin_routes.py`, and `resolve_org_scope` widens
 *   `audit.list` / `cost.summary` to the whole org only at ORG_ADMIN. An ADMIN
 *   claim does not reach it.
 * - `hasPlatformAdminClaim`: the flat roles the server counts hold PLATFORM_ADMIN, the gate on the
 *   deployment-wide `/v1/admin/*` routes (`admin_routes.py::require_admin`:
 *   `workers.status`, `settings.*`; `/v1/admin/models`).
 * - `readsOrg`: the server admits the token past its claim and grants in its own org
 *   (whoami's `reads_org`); links and the picker reach those namespaces (`lib/ownReach.ts`).
 * - `canAdministerOrgs`: that, on a server with auth on, the gate on the org ops.
 * - `adminRoleLabel`: the role the account menu names, "Platform admin" or "Org admin".
 * - `adminEverywhere`: an admin claim read as admin on every namespace the dashboard shows —
 *   `hasAdminClaim`, but not on a delegated token, whose claim the gate caps at its creator's
 *   live grants.
 * - `isNamespaceAdmin`: the caller is admin on the current namespace — an
 *   admin claim that reaches every namespace, or an active row from `namespace.list_mine`
 *   whose role there is `admin` (`rowRole`).
 *   Registry ops gate on the grant, so a password-login user whose token
 *   carries WRITER but who owns the namespace is still its admin.
 * - Gates only lazy pages read live in `lib/namespaceUpdate.ts`, out of the boot chunk:
 *   `hasWriterClaim`, `holdsAdminGrant` (the rule for a screen that read the namespace's own
 *   grant list, `grants.list`), `canEditGuide`, `canUpdateNamespace`, the restricted
 *   gate's misses, `canCallOn` (an op on one repository row's namespace) and
 *   `canChangeOrgAdmins` (who makes and removes an org's org admins: a platform admin, or an
 *   org admin of that org, `server/identity/app/org_admin_changes.py`).
 *
 * An `org_admin` claim administers every standard namespace of its org
 * (`server/auth/authz.py::org_reach`); a restricted namespace keeps its own gate
 * (`restrictedMisses` in `lib/namespaceUpdate.ts`), and a repository its maintainers.
 *
 * Each claim check reads the roles the server counts (`wieldedRoles`), not the roles as
 * minted: a `platform_admin` the token does not wield (a scoped or delegated token, or
 * one from a third-party client's sign-in) counts as `writer`, so it opens no surface
 * above that.
 *
 * `LOOM_AUTH_REQUIRED=false` (whoami says `authenticated: false` for the
 * server's single user, `authOffWhoami`) means the operator is the user: admin.
 * `mine === null` means the grants read failed or hasn't happened; that is
 * "unknown", not "no access", so the drawer stays as it was rather than
 * vanishing on a transient failure.
 */

const ADMIN_CLAIMS = new Set(["admin", "org_admin", "platform_admin"]);
const ORG_ADMIN_CLAIMS = new Set(["org_admin", "platform_admin"]);
const PLATFORM_ADMIN_CLAIMS = new Set(["platform_admin"]);

/** The roles every server check counts: whoami's `wielded_roles`, the minted `roles` with a
 *  `platform_admin` the token does not wield counted as `writer`
 *  (`AuthorizationClaims.wielded_roles`). An older replica answers without the field, and
 *  then the minted `roles` decide, as that replica's own dashboard reads them: the server
 *  still checks every call, so this only chooses what is offered. */
export function wieldedRoles(whoami: Pick<WhoAmI, "roles" | "wielded_roles">): string[] {
  return whoami.wielded_roles ?? whoami.roles ?? [];
}

/** Whether the flat roles the server counts hold one of `claims`; auth off holds them all. */
export function claimIn(whoami: WhoAmI | null, claims: ReadonlySet<string>): boolean {
  if (!whoami) return false;
  if (!whoami.authenticated) return true;
  return wieldedRoles(whoami).some((r) => claims.has(r.toLowerCase()));
}

export function hasAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, ADMIN_CLAIMS);
}

/** An admin claim the dashboard reads as admin on every namespace it shows (the token names
 *  the namespaces it reaches): `hasAdminClaim`, except on a delegated token, whose claim the
 *  gate caps at its creator's live grants (`authz._check_delegated`): its role is read per
 *  namespace, from list_mine's `token_role` (`rowRole`), as `canCallOn` reads a repository
 *  row's `my_role`. */
export function adminEverywhere(whoami: WhoAmI | null): boolean {
  return hasAdminClaim(whoami) && !(whoami?.authenticated && whoami.delegated);
}

/** A token whose role on each namespace is its own, which list_mine answers as `token_role` on
 *  every active row: one scoped per namespace (`ns_roles`) or delegated. A grant row names the
 *  person's role, not the token's; `needsRole` names the role such a token acts as. */
export function rolePerRow(whoami: WhoAmI): boolean {
  return !!whoami.authenticated && (!!whoami.ns_roles || !!whoami.delegated);
}

/** The role a list_mine row gives the caller on its namespace, before any flat claim: the
 *  gate's answer for the token there (`token_role`) where it is given; for a token whose role
 *  is its own on every row (`rolePerRow`), none without it (the gate admits it at no role there,
 *  or could not answer), since a grant row names the subject's role, which the token's can be
 *  below; else the row's role (`jwt` for a claim-only row). A pending row gives none. */
export function rowRole(whoami: WhoAmI, row: MyNamespaceEntry): MyNamespaceEntry["role"] | null {
  if (row.status === "pending") return null;
  if (row.token_role) return row.token_role;
  return rolePerRow(whoami) ? null : row.role;
}

export function hasOrgAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, ORG_ADMIN_CLAIMS);
}

export function hasPlatformAdminClaim(whoami: WhoAmI | null): boolean {
  return claimIn(whoami, PLATFORM_ADMIN_CLAIMS);
}

/** The server admits the token in its own org past what its claim names and its grants
 *  (whoami's `reads_org`): an org or platform admin's own reach, or a `*` claim. A link to a
 *  namespace no claim or grant names then asks `namespace.get` (`lib/ownReach.ts`) rather
 *  than opening the no-access page. An older replica answers without the field, and then
 *  the platform admin role decides, as that replica's own dashboard does. */
export function readsOrg(whoami: WhoAmI | null): boolean {
  if (!whoami?.authenticated) return false;
  return whoami.reads_org ?? hasPlatformAdminClaim(whoami);
}

/** An org admin of the token's own org, or a platform admin (`authz.org_admin_of`): a token
 *  of `*` that holds org_admin administers no org. */
export function administersOrg(whoami: WhoAmI | null): boolean {
  return hasPlatformAdminClaim(whoami) || (hasOrgAdminClaim(whoami) && whoami?.org !== "*");
}

/** An org or platform admin's own reach (`authz.own_reach`), not a `*` claim's: the org's
 *  namespaces are listed for it (`namespace.list`), and its reach decides no step of the
 *  server-side default (`savePick`). */
export function hasOwnReach(whoami: WhoAmI | null): boolean {
  return readsOrg(whoami) && hasOrgAdminClaim(whoami);
}

/** A platform admin on a server with auth on: the org ops (`org.*`) refuse every caller
 *  with auth off, where whoami answers for the server's single user. */
export function canAdministerOrgs(whoami: WhoAmI | null): boolean {
  return !!whoami?.authenticated && hasPlatformAdminClaim(whoami);
}

/** The admin role a signed-in token wields, as the account menu names it. */
export function adminRoleLabel(whoami: WhoAmI | null): "Platform admin" | "Org admin" | null {
  if (!whoami?.authenticated) return null;
  if (hasPlatformAdminClaim(whoami)) return "Platform admin";
  return hasOrgAdminClaim(whoami) ? "Org admin" : null;
}

export function isNamespaceAdmin(whoami: WhoAmI | null, mine: MyNamespaceEntry[] | null, namespace: string): boolean {
  if (adminEverywhere(whoami)) return true;
  if (!whoami) return false;
  if (mine === null) return true;
  const row = mine.find((m) => m.namespace === namespace);
  return !!row && rowRole(whoami, row) === "admin";
}
