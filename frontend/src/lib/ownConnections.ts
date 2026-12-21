// Apart from lib/canCall: only lazy views gate on it, so the boot chunk does not carry it.
import { isAuthDisabled, type WhoAmI } from "../api";
import { RANK } from "./canCall";
import { CLAIM_RANK } from "./namespaceUpdate";

/** Own-only connection ops use the signed-in person's org, independent of namespace grants.
 *  The server checks canonical ownership and standing, and consent requires a primary session.
 *  With auth off no call carries a token (boot signs a stored one out), and the server refuses
 *  a connection without one: a connection needs a person who signed in. */
export function canCallOwnConnections(whoami: WhoAmI | null): boolean {
  return !!(isOwnPerson(whoami) && whoami?.roles?.some((r) => CLAIM_RANK[r.toLowerCase()] >= RANK.viewer));
}

/** A person signed in with their own token in one org, whatever role it claims: who reads
 *  and confirms their own email aliases. The server answers an empty list to any other. */
export function isOwnPerson(whoami: WhoAmI | null): boolean {
  return !!(
    !isAuthDisabled() &&
    whoami?.authenticated &&
    whoami.subject &&
    whoami.org &&
    whoami.org !== "*" &&
    !whoami.is_service_account
  );
}
