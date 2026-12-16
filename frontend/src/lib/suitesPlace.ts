// Where the Regression suites page reads its suites: the namespace the header picked, or
// the shared collection its address names (`?suites_of=<col-…>`). A collection is never
// the header's namespace, so the address names it under a key of its own. Under lib/, as
// the notice of a hold and the Library's menu build the page's address without the page.
import { isCollectionName, isPersonalCollection } from "./namespace";
import { useIdentity } from "./state";
import { useOpReason } from "./useOpReason";
import { useUrlParam } from "./useUrlParam";

/** The key of the address that names the shared collection whose suites the page reads. */
export const SUITES_OF = "suites_of";

/** `namespace` when it is a shared collection's name, else null: a personal collection
 *  holds no suite, and any other value names no collection. */
export function suitesCollection(namespace: string | null | undefined): string | null {
  return isCollectionName(namespace) && !isPersonalCollection(namespace) ? namespace : null;
}

/** The page's query for `rest`, with the collection first when the page reads one. */
export function suitesQuery(collection: string | null, rest: Record<string, string> = {}): Record<string, string> {
  return collection === null ? rest : { [SUITES_OF]: collection, ...rest };
}

/** The scope every call of the page sends, and the collection when it is one. */
export interface SuitesScope {
  org: string;
  namespace: string;
  collection: string | null;
}

/** The page's scope: the shared collection its address names, else the picked namespace. */
export function useSuitesScope(): SuitesScope {
  const identity = useIdentity();
  const collection = suitesCollection(useUrlParam(SUITES_OF));
  return { org: identity.org, namespace: collection ?? identity.namespace, collection };
}

/** Why the caller cannot call `op` on the page's scope, or null. On a collection the page
 *  holds no reason of its own: the dashboard's role read holds no role reached through a
 *  parent, a group or everyone, so the page sends the read and the server decides. */
export function useSuitesReason(
  op: "knowledge.suites.list" | "knowledge.suites.get",
  scope: SuitesScope,
): string | null {
  const reason = useOpReason(op, scope.namespace);
  return scope.collection === null ? reason : null;
}
