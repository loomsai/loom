// The waiting list as the boot reads it. The calls that file or end a request are in
// lib/membership.ts and load with the pages that offer them.
import type { MyNamespaceEntry } from "../api";

/** localStorage key of the waiting list behind the "approved by …" toast, one per org and
 *  subject: one person may hold an account in more than one org, and a request in one is
 *  decided only by that org's membership list. A join that waits adds its request
 *  (`joinMembership` in lib/membership.ts); a withdraw or a leave that ended one drops it. The
 *  App bootstrap settles it against `namespace.list_mine` on the next visit (`settleWaiting`).
 *  The format lives in users' browsers: changing it orphans every recorded request. */
export function pendingKey(subject: string | undefined, org: string): string {
  return `loom_pending_v2_${encodeURIComponent(org)}/${encodeURIComponent(subject || "")}`;
}

/** One recorded request: `<namespace>::<role asked for>`. */
export const entry = (ns: string, role: string) => `${ns}::${role}`;
export const namespaceOf = (e: string) => e.split("::")[0];

/** The waiting list under `key`, or null where localStorage is blocked or the list unreadable. */
export function readWaiting(key: string): string[] | null {
  try {
    return JSON.parse(localStorage.getItem(key) || "[]");
  } catch {
    return null;
  }
}

/** What the boot's check leaves of the waiting list: `waiting`, the entries to write back (the
 *  requests the membership read lists as waiting, filed here or elsewhere), and `ended`, the
 *  recorded requests that no longer wait, whose decision it tells. `before` is the list as the
 *  membership read began (null when unread), `current` the list now and `mine` the read's answer.
 *  A namespace whose entries changed between the two keeps the list's: the answer may predate
 *  a join, withdraw or leave made meanwhile, here or in another tab. */
export function settleWaiting(
  before: string[] | null,
  current: string[],
  mine: MyNamespaceEntry[],
): { waiting: string[]; ended: { namespace: string; asked: string }[] } {
  const was = before ?? current;
  const changed = new Set([...was, ...current].filter((e) => was.includes(e) !== current.includes(e)).map(namespaceOf));
  const waiting = new Set([
    ...mine
      .filter((m) => (m.pending_role || m.status === "pending") && !changed.has(m.namespace))
      .map((m) => entry(m.namespace, m.pending_role || m.role)),
    ...current.filter((e) => changed.has(namespaceOf(e))),
  ]);
  const ended = current
    .filter((e) => !waiting.has(e))
    .map((e) => ({ namespace: namespaceOf(e), asked: e.split("::")[1] ?? "" }));
  return { waiting: Array.from(waiting), ended };
}
