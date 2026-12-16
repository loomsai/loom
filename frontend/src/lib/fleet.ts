// The namespaces a person's views read together, such as the questions bell and tile. One
// rule, held by tests/fixtures/fleet_namespaces.json, the cases every surface that applies it
// tests itself against. Shell code: the header bell computes it at boot.
import type { MyNamespaceEntry } from "../api";
import { rememberedKinds } from "./boot";
import { COLLECTION_PREFIX, isMemoryNamespace, isReferenceKind, NAMESPACE_NAME } from "./namespace";

/** The most namespaces one read names (`question_namespaces`, `run.active`). */
export const FLEET_LIMIT = 20;

export interface Fleet {
  namespaces: string[];
  /** How many namespaces the rule kept, before the limit. */
  total: number;
}

// Kinds that hold no runs or questions: reference data and collections.
const LEFT_OUT_KINDS: ReadonlySet<string> = new Set(["code", "tracker", "qa", "collection", "personal"]);

type FleetRow = Pick<MyNamespaceEntry, "namespace" | "status" | "kind">;

const kept = (r: FleetRow) =>
  NAMESPACE_NAME.test(r.namespace) &&
  !r.namespace.startsWith(COLLECTION_PREFIX) &&
  (r.status === undefined || r.status === "active") &&
  !LEFT_OUT_KINDS.has(r.kind ?? "memory");

/** The namespaces every person surface reads: each active row of `namespace.list_mine` that
 *  can hold runs, the selected one first, then by name in code-point order, at most `limit`
 *  (FLEET_LIMIT; a namespace filter lists them all). */
export function fleetNamespaces(rows: readonly FleetRow[], selected: string, limit = FLEET_LIMIT): Fleet {
  const names = [...new Set(rows.filter(kept).map((r) => r.namespace))];
  // Code-point order, never the locale's: the CLI and the plugins sort the same way.
  const rest = names.filter((n) => n !== selected).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const ordered = names.includes(selected) ? [selected, ...rest] : rest;
  return { namespaces: ordered.slice(0, limit), total: names.length };
}

/** What a surface that reads the fleet may do now. `pending`: the boot's membership read has
 *  not settled, so it sends nothing (a list shows its skeleton, a badge no count). `empty`:
 *  nothing survives the rule (a role-less user), so it sends nothing and shows its empty
 *  state. `ready`: the fleet, with `fallback` when the membership read failed and the
 *  selected memory namespace stands alone, so a failed read never blanks a page. */
export type FleetView = { kind: "pending" } | { kind: "empty" } | { kind: "ready"; fleet: Fleet; fallback: boolean };

export function fleetView(
  myNamespaces: readonly MyNamespaceEntry[] | null,
  membershipSettled: boolean,
  selected: string,
): FleetView {
  if (myNamespaces === null) {
    if (!membershipSettled) return { kind: "pending" };
    // The kind the last good membership read gave, when this browser kept it.
    return isMemoryNamespace(selected, null) && !isReferenceKind(rememberedKinds()[selected])
      ? { kind: "ready", fleet: { namespaces: [selected], total: 1 }, fallback: true }
      : { kind: "empty" };
  }
  const fleet = fleetNamespaces(myNamespaces, selected);
  return fleet.namespaces.length > 0 ? { kind: "ready", fleet, fallback: false } : { kind: "empty" };
}
