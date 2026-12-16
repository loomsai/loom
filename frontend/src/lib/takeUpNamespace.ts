import { markNamespaceSeen } from "../api";
import { invalidateShared } from "./sharedReads";
import { useStore } from "./state";

/** Takes `namespace` up with the caller's visit (`namespace.mark_seen`). The stored
 *  `namespace.list_mine` row says so at once, read from the store after the visit so a list
 *  read that landed since is kept, and the next list read confirms it. */
export async function takeUpNamespace(org: string, namespace: string): Promise<void> {
  await markNamespaceSeen(org, namespace);
  const { myNamespaces, setMyNamespaces } = useStore.getState();
  if (myNamespaces) {
    setMyNamespaces(
      myNamespaces.map((r) => (r.namespace === namespace ? { ...r, in_sessions: true, is_new: false } : r)),
    );
  }
  invalidateShared("mine:");
}
