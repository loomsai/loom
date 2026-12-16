/** A namespace's review rule, as the dashboard reads it. The server decides every case:
 *  what is here only keeps a call the server would refuse from being offered. */
import type { WhoAmI } from "../api";

/** The server's words for a guide save by a writer who is not a person, under the rule
 *  (server/memory/domain/review_policy.py). */
export const GUIDE_NEEDS_A_PERSON = "This namespace requires independent review: a person saves the guide.";

/** Whether a stored rule is on: every word but `off`. A row that serves none reads as off. */
export function reviewOn(stored: string | null | undefined): boolean {
  return !!stored && stored !== "off";
}

/** Whether the caller is known not to be a person: a token with no subject, or one the
 *  server does not name a person's. False while whoami is unread. */
export function notAPerson(whoami: WhoAmI | null): boolean {
  return !!whoami && (!whoami.subject || whoami.is_service_account !== false);
}
