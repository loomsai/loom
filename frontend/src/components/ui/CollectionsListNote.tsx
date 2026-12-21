import type { CollectionsListState } from "../../lib/collections";

const SAID: Record<NonNullable<CollectionsListState>, string> = {
  loading: "Reading the collections…",
  failed: "The collections could not be read, so they are not listed here.",
  truncated: "Not every collection is listed: there are more than the Documents page reads.",
};

/** Under a select of the Library's collections: why it may lack some. Nothing for a whole list. */
export function CollectionsListNote({ state }: { state: CollectionsListState }) {
  return state && <p className="text-sm text-text-muted">{SAID[state]}</p>;
}
