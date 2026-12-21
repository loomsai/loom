import { ApiError, getNamespace, listOrgNamespaces, type MyNamespaceEntry, type OrgNamespace } from "../api";
import { readsOrg } from "./role";
import { shared } from "./sharedReads";
import { useStore } from "./state";

/** namespace.get's answer for `namespace` as a token row (`reachedNamespaces` in the store);
 *  null when not found, deleted or refused (403/404); any other failure rejects. */
async function reachRow(org: string, namespace: string): Promise<MyNamespaceEntry | null> {
  try {
    const info = await getNamespace({ org, namespace });
    if (!info?.active) return null;
    return {
      namespace,
      role: "jwt",
      kind: info.kind,
      visibility: info.visibility ?? "private",
      description: info.description,
      joined_at: null,
      is_new: false,
    };
  } catch (e) {
    if (e instanceof ApiError && (e.status === 403 || e.status === 404)) return null;
    throw e;
  }
}

/** The boot of a token the server admits past its claim and grants (`readsOrg`): `linked`, a
 *  link no claim or active grant opens (a pending request's too), reads namespace.get first,
 *  and so does `saved`, a saved pick the landing rule would pass over, while the link stays
 *  denied. Answers whether the link opens. */
export async function reachAtBoot(org: string, linked: string | null, saved: string | null): Promise<boolean> {
  let readable = false;
  // The reach can go while namespace.get is out (another tab's sign-in): then nothing opens.
  const stillReaches = () => readsOrg(useStore.getState().whoami);
  const opens = async (ns: string) => {
    const row = await reachRow(org, ns);
    if (row) useStore.getState().addReachedNamespace(row);
    return row !== null && stillReaches();
  };
  if (linked !== null) {
    // fail-quiet: the server answers each read of the link
    readable = await opens(linked).catch(stillReaches);
    if (!readable) useStore.getState().setReachRefused(linked);
  }
  if (!readable && saved && saved !== linked && stillReaches()) {
    await opens(saved).catch(() => undefined); // a saved pick without a row is passed over
  }
  return readable;
}

/** The org's memory namespaces an org or platform admin manages (`namespace.list`, one
 *  page), shared by the boot's picker rows and Namespaces in your org for 30 s. A repository
 *  is its maintainers' (an org admin's reach covers none), a collection opens in the
 *  Library, and the other kinds are reference data or someone's own: none is listed. */
export function sharedOrgNamespaces(org: string): Promise<{ rows: OrgNamespace[]; truncated: boolean }> {
  // ponytail: namespace.list filters by tag, not kind, so the other kinds spend the
  // 2,000-row page too; a kind filter on the op lifts that ceiling.
  return shared(`org-namespaces:${org}`, 30_000, () =>
    listOrgNamespaces(org).then((r) => ({
      // A restricted namespace is read through a grant, never the reach: list_mine lists it.
      rows: r.rows.filter((n) => (n.kind || "memory") === "memory" && n.classification !== "restricted"),
      truncated: r.truncated,
    })),
  );
}

/** An org or platform admin's org namespaces as token rows in the store's `orgNamespaces`,
 *  which the picker lists. Fail-quiet: without the list, links still open through
 *  `reachAtBoot`. */
export async function reachOrg(org: string): Promise<void> {
  const listed = await sharedOrgNamespaces(org).catch(() => null);
  if (!listed) return;
  useStore.getState().setOrgNamespaces(
    listed.rows.map((n) => ({
      namespace: n.namespace,
      role: "jwt",
      kind: "memory",
      visibility: n.visibility,
      description: n.description,
      joined_at: null,
      is_new: false,
    })),
  );
}
