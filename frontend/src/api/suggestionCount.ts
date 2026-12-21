// The Review queue's count of pending suggestions: a `count_only` namespace.worklist read
// of their kind alone. The page's other worklist read (`REVIEW_KINDS`) leaves them out: the
// sidebar's badge shares it, and would count everyone's suggestions. Apart from
// `api/reviewWork.ts`, which loads at boot with the badge, and from the Suggestions tab's
// client (`api/suggestions.ts`), so only the page loads it.
import { post } from "../api";

/** The pending suggestions' worklist kind, and the Review queue's name for their count. */
export const SUGGESTION_KIND = "link_suggestion";

/** The namespace's pending suggestions: 0 from a server a release behind, which names the
 *  kind in `unknown_kinds` and makes none, and null when the kind was not counted. `fresh`
 *  counts with sequential consistency, as the count after a decision asks. */
export async function countSuggestions(
  scope: { org: string; namespace: string },
  fresh = false,
): Promise<number | null> {
  const r = await post<{ kinds?: { kind: string; total: number }[]; unknown_kinds?: string[] }>(
    "/v1/namespace.worklist",
    {
      org: scope.org,
      namespace: scope.namespace,
      kinds: [SUGGESTION_KIND],
      count_only: true,
      ...(fresh ? { fresh: true } : {}),
    },
  );
  if (r.unknown_kinds?.includes(SUGGESTION_KIND)) return 0;
  return r.kinds?.find((k) => k.kind === SUGGESTION_KIND)?.total ?? null;
}
