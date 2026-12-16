import type { MyNamespaceEntry } from "../api";
import { isOwnPlace, isReferenceKind } from "./namespace";

/** The most other namespaces one read of a run names: the server's bound. */
export const MAX_RUN_NAMESPACES = 100;

const byName = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);

/** The other namespaces a read of a run names, from the signed-in person's namespace rows:
 *  each one the person holds an active grant on, once, that is not the run's own and not a
 *  repository or a tracker. The person's own places lead, then the rest, each group by name,
 *  so the same rows always send the same names. `leftOut` counts the ones past the bound.
 *  With no rows loaded it names none. */
export function runNamespaces(
  mine: readonly MyNamespaceEntry[] | null,
  runNamespace: string,
): { names: string[]; leftOut: number } {
  const kept = new Set<string>();
  for (const row of mine ?? []) {
    const name = row.namespace;
    if ((row.status ?? "active") !== "active" || !name || name === "*") continue;
    if (name === runNamespace || isReferenceKind(row.kind)) continue;
    kept.add(name);
  }
  const all = [...kept];
  const ordered = [
    ...all.filter((name) => isOwnPlace(name)).sort(byName),
    ...all.filter((name) => !isOwnPlace(name)).sort(byName),
  ];
  return {
    names: ordered.slice(0, MAX_RUN_NAMESPACES),
    leftOut: Math.max(0, ordered.length - MAX_RUN_NAMESPACES),
  };
}
