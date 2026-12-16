// The read behind the time control of a page, behind the `api.ts` barrel. Its own module
// so it loads with the pages that show the control: a module rides in one chunk, and the
// shell imports namespaces.ts.
import { post } from "../api";
import type { HistoryCoverage, RequestOpts } from "../api";

/** What a read of `namespace` at the times given can answer for: where its memory
 *  history starts, the retention window, whether the time is settled, and the level of
 *  each kind of content. It reads no content. With no time it answers for now. */
export async function namespaceHistoryCoverage(
  org: string,
  namespace: string,
  opts: { known_as_of?: string; as_of?: string } & RequestOpts = {},
): Promise<HistoryCoverage> {
  const body: Record<string, unknown> = { org, namespace };
  if (opts.known_as_of) body["known_as_of"] = opts.known_as_of;
  if (opts.as_of) body["as_of"] = opts.as_of;
  return post<HistoryCoverage>("/v1/namespace.history_coverage", body, opts.signal);
}
