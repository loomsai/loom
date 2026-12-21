// A person's email aliases: the caller's own list and proof, and an org admin's entries.
import { getJson, post, type RequestOpts } from "../api";

export type AliasState = "pending" | "verified" | "removed";
export type AliasOrigin = "admin" | "directory";

/** One email alias of a person, as `/v1/me/aliases` and `admin.users` answer it. */
export interface PersonAlias {
  alias_id: string;
  address: string;
  state: AliasState;
  origin: AliasOrigin;
  proved_at: string | null;
}

/** The caller's own pending and verified aliases; empty for a token that is no person's own
 *  sign-in. */
export function listMyAliases(opts: RequestOpts = {}): Promise<{ aliases: PersonAlias[] }> {
  return getJson("/v1/me/aliases", opts);
}

/** The ticket that starts the proof of one of the caller's own pending aliases. */
export function aliasConfirmTicket(
  org: string,
  aliasId: string,
  opts: RequestOpts = {},
): Promise<{ ticket: string; expires_in_s: number }> {
  return post("/v1/person.alias_confirm", { org, alias_id: aliasId }, opts.signal);
}

/** Enter `address` as a pending alias of `person` (an org admin's call). */
export function addAlias(
  org: string,
  person: string,
  address: string,
  opts: RequestOpts = {},
): Promise<{ person: string; alias: PersonAlias; changed: boolean }> {
  return post("/v1/person.alias_add", { org, person, address }, opts.signal);
}

/** Remove the alias `address` of `person` (an org admin's call). */
export function removeAlias(
  org: string,
  person: string,
  address: string,
  opts: RequestOpts = {},
): Promise<{ removed: boolean }> {
  return post("/v1/person.alias_remove", { org, person, address }, opts.signal);
}
