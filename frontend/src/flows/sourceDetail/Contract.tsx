/** What the Contract section says until the server describes how the source is read. */
export const CONTRACT_EMPTY = "No contract details for this source yet.";

/** A source's contract: how it is read and what it proves. Empty until the server
 *  describes it. */
export function Contract() {
  return <p className="text-sm text-text-muted">{CONTRACT_EMPTY}</p>;
}
