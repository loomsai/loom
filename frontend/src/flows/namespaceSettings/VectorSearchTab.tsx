import { NamespaceVectorSearchControl } from "../NamespaceVectorSearchControl";
import { NOTHING_TO_SET } from "./tabs";

const NOTHING = <p className="m-0 text-sm text-text-muted">{NOTHING_TO_SET}</p>;

/** A namespace's document vector search method: the control builds and removes the index
 *  with its own calls, and shows a caller who may not change it the state alone. Where
 *  there is nothing to choose (a namespace with no documents, a server without the method,
 *  a repository, whose code index is not set here) the tab says so. */
export function VectorSearchTab({
  org,
  namespace,
  repository,
}: {
  org: string;
  namespace: string;
  repository: boolean;
}) {
  if (repository) return NOTHING;
  return <NamespaceVectorSearchControl org={org} namespace={namespace} empty={NOTHING} />;
}
