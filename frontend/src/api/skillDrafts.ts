// The count of the skill drafts that wait in a namespace: the sidebar's Review queue badge
// reads it. Apart from `api/skills.ts`, which re-exports it: a module rides in one chunk,
// and the badge loads at boot, so the badge importing the Skills page's client would put
// all of it in the boot chunk.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** What a read of the drafts that wait in one namespace asks `skill.list` for: that
 *  namespace's own skills, in every state, whose latest revision is a draft. The Review
 *  queue's Skills tab lists with it and the badge counts with it, so both show one number. */
export const WAITING_DRAFTS = {
  namespace_scope: "this",
  kind: "team",
  state: "all",
  open_draft_only: true,
} as const;

/** How many skills of `id.namespace` hold a draft that waits for review, from the server's
 *  `total` with no rows. Null when the answer carries no count, which is not zero. The
 *  server answers drafts to a writer of the namespace alone. */
export async function countSkillDrafts(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts = {},
): Promise<number | null> {
  const answer = await post<{ total?: number | null }>(
    "/v1/skill.list",
    { org: id.org, namespace: id.namespace, ...WAITING_DRAFTS, count_only: true },
    opts.signal,
  );
  return typeof answer.total === "number" ? answer.total : null;
}
