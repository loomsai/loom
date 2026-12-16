import { ApiError } from "./errors";

/** Why a `read_only` lock leaves "Restore this version" unavailable. */
export const RESTORE_LOCKED = "Locked read only: unlock it to restore a version.";

/** How the memory drawer words a refusal of the revision that brings a version back
 *  (`memory.update_by_id`). `stale`: the row is no longer what the drawer shows, so the
 *  drawer reads it again; otherwise the confirmation stays open with the line. Null for a
 *  failure that says enough in the server's own words (a cap, a privacy filter, a busy
 *  server). */
export function restoreRefusal(err: unknown): { line: string; stale: boolean } | null {
  if (!(err instanceof ApiError)) return null;
  // Only a read_only lock refuses a value.
  if (err.status === 423) return { line: "Locked read only: nothing was restored.", stale: true };
  if (err.status !== 409) return null;
  if (err.code === "PRECONDITION_FAILED")
    return {
      line: "This memory changed since it was opened. Check the current content, then try again.",
      stale: true,
    };
  if (err.code === "EXPIRED") return { line: "This memory expired: nothing was restored.", stale: true };
  if (err.code === "PINNED_CONFLICT")
    return {
      line: "This text contradicts a pinned memory, so nothing was restored. Unpin that memory or correct it first.",
      stale: false,
    };
  return null;
}
