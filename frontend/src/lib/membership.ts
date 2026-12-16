// The calls that file or end a membership request, apart from lib/waitingRequests.ts: the shell
// reads the waiting list at boot, and these load with the pages that offer them.
import { cancelNamespaceRequest, joinNamespace, leaveNamespace } from "../api";
import { useStore } from "./state";
import { entry, namespaceOf, pendingKey } from "./waitingRequests";

/** Edits the signed-in person's waiting list in `org`. localStorage may be blocked; the list
 *  only feeds a toast. */
function editWaiting(org: string, edit: (entries: string[]) => string[]): void {
  try {
    const k = pendingKey(useStore.getState().whoami?.subject, org);
    localStorage.setItem(k, JSON.stringify(edit(JSON.parse(localStorage.getItem(k) || "[]"))));
  } catch {
    /* not load-bearing */
  }
}

const without = (entries: string[], ns: string) => entries.filter((e) => namespaceOf(e) !== ns);

// The boot says how every recorded request was decided and writes back those still waiting, so
// every call that files or ends one goes through here: a request not recorded and decided
// before the next visit is never announced, and an entry left behind reads a grant made later
// as that request's approval.

/** Joins `ns` (`namespace.join`), recording a request that waits for the role it asks. The
 *  server keeps one request per person and namespace, a second replacing the first, so the
 *  entry replaces any earlier one for `ns`. */
export async function joinMembership(
  org: string,
  ns: string,
  opts: Parameters<typeof joinNamespace>[2],
): ReturnType<typeof joinNamespace> {
  const out = await joinNamespace(org, ns, opts);
  if (out.status === "pending") {
    const asked = out.requested_role || out.role;
    editWaiting(org, (entries) => [...without(entries, ns), entry(ns, asked)]);
  }
  return out;
}

/** Withdraws the caller's own request on `ns` (`namespace.cancel_request`) and drops it from
 *  the waiting list when the server withdrew one. With none withdrawn the entry stays, so a
 *  request approved meanwhile is still announced. */
export async function withdrawRequest(org: string, ns: string): ReturnType<typeof cancelNamespaceRequest> {
  const out = await cancelNamespaceRequest(org, ns);
  if (out.cancelled) editWaiting(org, (entries) => without(entries, ns));
  return out;
}

/** Leaves `ns` (`namespace.leave`). A leave revokes the grant and the request for a higher
 *  role it carries, so the entry is dropped when the server says the caller left. */
export async function leaveMembership(org: string, ns: string): ReturnType<typeof leaveNamespace> {
  const out = await leaveNamespace(org, ns);
  if (out.left) editWaiting(org, (entries) => without(entries, ns));
  return out;
}
