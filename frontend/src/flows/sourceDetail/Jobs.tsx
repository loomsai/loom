/** What the Jobs section says while the source has no import or retry to show. */
export const JOBS_EMPTY = "No imports or retries for this source yet.";

/** A source's imports and retries. Empty until the server lists one. */
export function Jobs() {
  return <p className="text-sm text-text-muted">{JOBS_EMPTY}</p>;
}
