/**
 * The org directory (`org.*`, a platform admin's, on a server with auth on): the
 * deployment's orgs, each created, changed at its row's version (its display name edited, a
 * new owner claim, a suspension or a reactivation) and deleted once suspended, with a
 * router or without one (docs/architecture/cells.md, "The org directory").
 */
import { post } from "../api";

export type OrgState = "active" | "suspended" | "deleting" | "deleted";
export type OrgOrigin = "admin" | "self_service" | "backfill" | "config";

/** One org's directory row (`server/identity/api/models_org.py`). */
export interface Org {
  name: string;
  /** An `OrgState`, or a state a later build writes. */
  state: string;
  display_name: string;
  legacy_name: boolean;
  origin: string;
  /** Empty with no router. */
  cell: string;
  version: number;
  created_at: string;
  updated_at: string;
  owner_claim_version: number;
  /** When the last owner claim issued expires: the time stays once it has passed. Null
   *  once that claim is redeemed, for a deleted org, and when none was issued. */
  owner_claim_expires_at: string | null;
  claimed_at: string | null;
  suspended_at?: string | null;
  deleting_at?: string | null;
  deleted_at?: string | null;
}

/** A row with the one-time owner claim a create or a reissue answered. */
export interface OrgClaimed extends Org {
  owner_claim: string;
  claim_url: string;
}

export interface OrgPage {
  orgs: Org[];
  next_cursor: string;
}

export interface OrgFilters {
  state?: OrgState;
  origin?: OrgOrigin;
}

/** One change an update makes, at the row's version. */
export type OrgChange = { display_name: string } | { state: "active" | "suspended" } | { reissue_owner_claim: true };

export function listOrgs(filters: OrgFilters, cursor = "", signal?: AbortSignal): Promise<OrgPage> {
  return post<OrgPage>("/v1/org.list", { ...filters, cursor }, signal);
}

export function getOrg(name: string): Promise<Org> {
  return post<Org>("/v1/org.get", { name });
}

export function createOrg(name: string, displayName: string): Promise<OrgClaimed> {
  return post<OrgClaimed>("/v1/org.create", { name, display_name: displayName });
}

export function updateOrg(org: Org, change: OrgChange): Promise<OrgClaimed> {
  return post<OrgClaimed>("/v1/org.update", { name: org.name, version: org.version, ...change });
}

/** Start the deletion of a suspended org; `immediate` skips the grace after its suspension
 *  and needs a reason. */
export function deleteOrg(name: string, immediate: boolean, reason: string): Promise<Org> {
  return post<Org>("/v1/org.delete", { name, immediate, reason });
}

/** The row alone: the page keeps no owner claim. */
export function withoutClaim(org: Org | OrgClaimed): Org {
  const { owner_claim: _claim, claim_url: _url, ...row } = org as OrgClaimed;
  return row;
}

/** The server's name rule for a new org (`OrgCreateInput.name`): a DNS label of 1 to 63
 *  of a-z, 0-9 and '-', starting and ending with a letter or digit, not starting with
 *  'xn--'. */
export function orgNameRefusal(name: string): string | null {
  if (!/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(name)) {
    return "Use 1 to 63 lowercase letters, digits and hyphens, starting and ending with a letter or digit.";
  }
  if (name.startsWith("xn--")) return "A name can't start with xn--.";
  return null;
}
