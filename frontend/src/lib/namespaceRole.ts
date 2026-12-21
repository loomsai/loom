import { useEffect, useState } from "react";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { invalidateShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";
import { adminEverywhere, rolePerRow, rowRole, wieldedRoles } from "./role";
import { repoRoleWord } from "./namespace";

/**
 * The caller's role on one namespace — what the role chip next to ScopeBadge shows and
 * what gates the write CTAs.
 *
 * Sources, in order:
 * - auth off (`authenticated: false` for the server's single user, `authOffWhoami`):
 *   the operator is the user — admin everywhere;
 * - an ADMIN / ORG_ADMIN / PLATFORM_ADMIN claim the token wields (`wieldedRoles`):
 *   admin everywhere (the server honours the claim before any grant row), except on a
 *   delegated token, whose claim the gate caps at its creator's grants (`adminEverywhere`);
 * - the role the server's gate gives the token on the row's namespace (list_mine's
 *   `token_role`): answered on a claim-only row, and on every active row of a token scoped
 *   per namespace (`ns_roles`) or delegated, whose own role can be below the grant's. Such a
 *   token's row without one is a namespace the gate admits it at no role (`rowRole`);
 * - an active grant row from `namespace.list_mine`: its role;
 * - a claim-only row (`role: "jwt"`, no grant to join through) the gate was not asked
 *   about: the token's flat VIEWER / WRITER claim, which the server honours there
 *   (`server/auth/authz.py::check_authorized`). list_mine answers a `jwt` row for each
 *   namespace the token names whose claim still reaches it (`live_claims`), never for `*`;
 * - anything else (list_mine not loaded yet, failed, a pending request, or no row):
 *   `null`, so no gated request is sent and no write is locked. A pending row is unknown
 *   on purpose, whatever the token claims. No row on a named namespace means a revoked
 *   grant caps its claim; no row under a `*` claim is the server's to decide (`ns_write`,
 *   a delegated token's creator grant), which the client cannot see.
 */
export type NamespaceRole = "admin" | "writer" | "viewer";

export const serverDecides = (namespace: string) =>
  `The server decides this token's access to ${namespace}; it does not show here.`;

/** Why a control is unavailable to the caller's role on `name`: the role it needs (`role`),
 *  and what limits it. Every in-page control a role cannot use shows this as its reason
 *  (`ui/Unavailable`) rather than disappearing, and every role gap is put in words here.
 *  - A flat token's role there is its grant's, which an admin can raise.
 *  - A token whose role is its own on each namespace (`rolePerRow`) acts as `held` there,
 *    which its own role and any grant it acts within there (its subject's, or a delegated
 *    token's creator's) limit; the server's refusal says which binds when the call is made.
 *    With `held` unknown (a list that does not carry `token_role`), the server decides.
 *  On a repository (`isCode`) the roles are its words: what a writer op needs is maintainer. */
export function needsRole(
  role: NamespaceRole,
  name: string,
  whoami: WhoAmI | null,
  held: NamespaceRole | null = null,
  isCode = false,
): string {
  const needs = isCode ? "maintainer" : role;
  if (whoami && rolePerRow(whoami)) {
    if (!held) return serverDecides(name);
    const acts = isCode ? repoRoleWord(held) : held;
    const limits = "its own role, and any grant it acts within there, limit it";
    return `Needs ${needs} on ${name}. This token acts as ${acts} there: ${limits}.`;
  }
  return `Needs ${needs} on ${name}. ${isCode ? "A maintainer" : "An admin"} of it can grant that.`;
}

/** Why a control or a tab that reads or writes the picked namespace is unavailable with none
 *  picked: its ops require one. */
export const NO_NAMESPACE_PICKED = "No namespace selected. Pick one from the namespace picker in the header.";

/** The token's flat VIEWER / WRITER claim, as the server counts it (`wieldedRoles`); admin
 * claims go through `adminEverywhere` so both gates read the same list. */
function flatClaim(whoami: WhoAmI): NamespaceRole | null {
  const roles = wieldedRoles(whoami).map((r) => r.toLowerCase());
  if (roles.includes("writer")) return "writer";
  if (roles.includes("viewer")) return "viewer";
  return null;
}

export function roleOnNamespace(
  whoami: WhoAmI | null,
  mine: MyNamespaceEntry[] | null,
  namespace: string,
): NamespaceRole | null {
  if (!whoami || !namespace) return null;
  if (adminEverywhere(whoami)) return "admin";
  if (mine === null) return null;
  const row = mine.find((m) => m.namespace === namespace);
  const role = row ? rowRole(whoami, row) : null;
  return role === "jwt" ? flatClaim(whoami) : role;
}

/** True unless the role is known to be viewer: an unknown role never locks a button. */
export function canWrite(role: NamespaceRole | null): boolean {
  return role !== "viewer";
}

// App.tsx stores the bootstrap list_mine in `myNamespaces`; the hook reads that first.
// When it is absent (bootstrap still running, a test, or the read failed) one list_mine
// per org per 30 s is shared by every chip and CTA on the page rather than a request per
// ScopeBadge: one cache, not three. App's boot read, this hook's fallback and the shared
// read would otherwise each issue namespace.list_mine with its own memo, so the hook
// joins the shared read.
function fetchMine(org: string): Promise<MyNamespaceEntry[] | null> {
  return sharedMine(org).catch(() => null);
}

/** Tests and the picker's join/leave flows: forget cached rows. */
export function resetNamespaceRoleCache(): void {
  invalidateShared("mine:");
}

export function useNamespaceRole(namespace: string | undefined): NamespaceRole | null {
  return useNamespaceRoleRead(namespace).role;
}

/** The role, whether list_mine is still being read for it (a null role while `loading` is
 *  not known yet, rather than known to be missing), and the rows it was read from: null
 *  while unread or when the read failed. A caller that says why a role is null reads them
 *  (`views/assistant/cards/cardStore.ts::useCardGate`). */
export interface NamespaceRoleRead {
  role: NamespaceRole | null;
  loading: boolean;
  rows: MyNamespaceEntry[] | null;
}

export function useNamespaceRoleRead(namespace: string | undefined): NamespaceRoleRead {
  const whoami = useStore((s) => s.whoami);
  const org = useStore((s) => s.identity?.org);
  const stored = useStore((s) => s.myNamespaces);
  // The rows list_mine answered for `org`; null rows when the read failed.
  const [fetched, setFetched] = useState<{ org: string; rows: MyNamespaceEntry[] | null } | null>(null);
  // list_mine is only needed when the claim alone doesn't settle the role
  // and the store doesn't already hold the rows.
  const needsFetch = !!whoami && !adminEverywhere(whoami) && stored === null;
  useEffect(() => {
    if (!org || !needsFetch) return;
    let cancelled = false;
    fetchMine(org).then((rows) => {
      if (!cancelled) setFetched({ org, rows });
    });
    return () => {
      cancelled = true;
    };
  }, [org, needsFetch, namespace]);
  const answered = fetched !== null && fetched.org === org;
  const rows = stored ?? (answered ? fetched.rows : null);
  return {
    role: roleOnNamespace(whoami, rows, namespace ?? ""),
    loading: needsFetch && !!org && !answered,
    rows,
  };
}
