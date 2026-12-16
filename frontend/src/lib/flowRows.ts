// The Flow page's "Tool activity" table shows the namespace the page is scoped to, not
// every namespace the caller can read.
//
// The sharing summary is computed over every namespace the caller holds a
// grant on (that is what "what you're sharing" needs). Summed per agent under a header
// naming the selected namespace, it would credit one namespace with another's reads.
// These helpers pick the rows for one namespace and say when that namespace is outside
// the summary's scope.
import type { SharingAgentNamespaceRow, SharingAgentRow, SharingSummary } from "../api";

export type ToolActivityScope =
  | { kind: "namespace"; namespace: string; rows: SharingAgentNamespaceRow[]; otherPlaces: string[] }
  | { kind: "all"; rows: SharingAgentNamespaceRow[]; places: string[] }
  | { kind: "outside"; namespace: string; rows: SharingAgentNamespaceRow[]; places: string[] };

function byActivity<T extends SharingAgentRow>(rows: T[]): T[] {
  return [...rows].sort((a, b) => b.writes + b.recalls - (a.writes + a.recalls));
}

/**
 * Rows for the Tool activity table.
 * - `showAll` → every agent × namespace row, with the namespace column.
 * - the selected namespace is in the summary's scope → its rows only (the summary
 *   groups by agent and namespace, so they are one for each agent and keep their pack
 *   figures), plus the other places that carry activity.
 * - the selected namespace is outside the scope (no grant) → say so and fall
 *   back to the full table rather than an empty one.
 */
export function toolActivityRows(
  data: SharingSummary,
  namespace: string | undefined,
  showAll: boolean,
): ToolActivityScope {
  const per = data.agent_namespaces;
  // The places with activity (namespaces, repositories, collections), each once.
  const places = [...new Set(per.map((r) => r.namespace))];
  if (showAll || !namespace) return { kind: "all", rows: byActivity(per), places };
  const inScope = data.namespaces.some((n) => n.namespace === namespace);
  if (!inScope) return { kind: "outside", namespace, rows: byActivity(per), places };
  const mine = per.filter((r) => r.namespace === namespace);
  const otherPlaces = places.filter((n) => n !== namespace);
  return { kind: "namespace", namespace, rows: byActivity(mine), otherPlaces };
}
