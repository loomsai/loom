import { patchEntry } from "../lib/place";
import { SWITCH_CLEARS, addressPageNamespace, entryHere, setViewParam, useStore, withNamespace } from "../lib/state";

// The open thread in the address, which Conversations alone writes: apart from lib/state.ts,
// which the shell imports, so these load with the page.

/** The open thread joins the address (Conversations opened its replay), in the entry as it
 *  is. A thread read in another namespace than the page's (a search hit's) names that
 *  namespace with it, as `openConversationThread` makes its entry: a reload reads the thread
 *  there, and Back and Forward reopen it there. */
export function openEntryThread(threadId: string, namespace?: string): void {
  if (!namespace || namespace === useStore.getState().identity?.namespace) return setViewParam("thread", threadId);
  const params = new URLSearchParams(window.location.search);
  for (const key of SWITCH_CLEARS) params.delete(key);
  params.set("thread", threadId);
  const qs = withNamespace(params, namespace);
  patchEntry(
    { loomNamespace: namespace, loomThread: threadId },
    `${window.location.pathname}${qs ? `?${qs}` : ""}${window.location.hash}`,
  );
}

/** The open thread leaves the address (Conversations closed its replay). An entry made for a
 *  thread of another namespace names the page's again: the next thread opened on it is one
 *  of the page's, and a reload reads it there. */
export function closeEntryThread(): void {
  setViewParam("thread", null);
  if (!entryHere(useStore.getState().identity?.namespace ?? null)) addressPageNamespace();
}
