// The count of the agents' document drafts that wait in a namespace: the sidebar's Review
// queue badge reads it. Apart from `api/knowledge.ts`: a module rides in one chunk, and the
// badge loads at boot, so the badge importing the Library's client would put all of it in
// the boot chunk.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** How many agents' document drafts wait in the namespace (the worklist's
 *  `document_draft` total, a writer's count), read alone through `count_only`; null when
 *  the server does not know the kind, so the badge counts no document draft from it. */
export async function countDocumentDrafts(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts = {},
): Promise<number | null> {
  const r = await post<{ kinds?: { kind: string; total: number }[] }>(
    "/v1/namespace.worklist",
    { org: id.org, namespace: id.namespace, kinds: ["document_draft"], limit: 1, count_only: true },
    opts.signal,
  );
  return r.kinds?.find((k) => k.kind === "document_draft")?.total ?? null;
}
