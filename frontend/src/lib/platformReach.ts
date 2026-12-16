import { ApiError, getNamespace, type MyNamespaceEntry } from "../api";
import { hasPlatformAdminClaim } from "./role";
import { useStore } from "./state";

/** namespace.get's answer for `namespace` as a token row (`reachedNamespaces` in the store);
 *  null when not found, deleted or refused (403/404); any other failure rejects. */
async function platformReachRow(org: string, namespace: string): Promise<MyNamespaceEntry | null> {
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

/** A platform admin's boot: `linked`, a link no claim or active grant opens (a pending
 *  request's too), reads namespace.get first, and so does `saved`, a saved pick the landing
 *  rule would pass over, while the link stays denied. Answers whether the link opens. */
export async function reachAtBoot(org: string, linked: string | null, saved: string | null): Promise<boolean> {
  let readable = false;
  // The role can go while namespace.get is out (another tab's sign-in): then nothing opens.
  const stillAdmin = () => hasPlatformAdminClaim(useStore.getState().whoami);
  const opens = async (ns: string) => {
    const row = await platformReachRow(org, ns);
    if (row) useStore.getState().addReachedNamespace(row);
    return row !== null && stillAdmin();
  };
  if (linked !== null) {
    // fail-quiet: the server answers each read of the link
    readable = await opens(linked).catch(stillAdmin);
    if (!readable) useStore.getState().setReachRefused(linked);
  }
  if (!readable && saved && saved !== linked && stillAdmin()) {
    await opens(saved).catch(() => undefined); // a saved pick without a row is passed over
  }
  return readable;
}
