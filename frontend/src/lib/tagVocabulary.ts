// Apart from lib/sharedReads.ts, which the boot chunk holds: only the memory editors ask.
import { getTaxonomy, type Identity } from "../api";
import { shared } from "./sharedReads";

/** The namespace's tag vocabulary for autocomplete, once per namespace per five minutes: the
 *  taxonomy's tag list, which the server remembers per namespace version — not a memory.list
 *  of 500 rows (previews and all, ~1 MB) read to collect their tags. */
export function sharedTagVocabulary(id: Identity): Promise<string[]> {
  return shared(`tags:${id.org}/${id.namespace}`, 300_000, async () => {
    const t = await getTaxonomy(id, { top_n_tags: 500, top_n_entities: 1, top_n_communities: 0 });
    return (t.tags || []).map((e) => e.value).sort();
  });
}
