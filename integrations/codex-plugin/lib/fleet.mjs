// The namespaces a person's view of runs and questions reads: every namespace the
// person can read that can hold them, at most FLEET_LIMIT, the configured one first,
// then by name. The rule is docs/features/runs.md's ("Which namespaces a person's view
// reads"); tests/fixtures/fleet_namespaces.json holds the cases every copy of it is
// tested against (frontend/src/lib/fleet.ts, sdk/python/loom/fleet.py and this one).
// Pure: the caller reads `namespace.list_mine`.

/** The most namespaces one read names (`question_namespaces`, `run.active`). */
export const FLEET_LIMIT = 20;
// A namespace name as the server takes one (server/core/naming.py); "*" and "" fail it.
export const NAMESPACE_NAME = /^[a-z0-9][a-z0-9-]{0,127}$/;
// Kinds that hold no runs or questions: reference data, collections and personal
// namespaces. A row with no kind reads as a memory namespace.
export const RUNLESS_KINDS = new Set(["code", "tracker", "qa", "collection", "personal"]);
const COLLECTION_PREFIX = "col-";

/** Orders two strings by code point (`a < b`), never by a locale's order, so every
 *  surface sorts names alike. */
export const byCodePoint = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

const kept = (row) =>
  NAMESPACE_NAME.test(row.namespace) &&
  !row.namespace.startsWith(COLLECTION_PREFIX) &&
  (row.status === undefined || row.status === "active") &&
  !RUNLESS_KINDS.has(row.kind ?? "memory");

/** The fleet of `namespace.list_mine` rows: each active row of a valid name, not a
 *  collection, whose kind can hold runs, each name once; `configured` first when it is
 *  kept, the rest by code point (`byCodePoint`), cut to `limit`.
 *  `total` is how many the rule kept before the cut. */
export function fleetNamespaces(rows, configured, { limit = FLEET_LIMIT } = {}) {
  const names = [
    ...new Set(rows.filter((row) => row && typeof row.namespace === "string" && kept(row)).map((r) => r.namespace)),
  ];
  const rest = names.filter((name) => name !== configured).sort(byCodePoint);
  const ordered = names.includes(configured) ? [configured, ...rest] : rest;
  return { namespaces: ordered.slice(0, limit), total: names.length };
}

/** What a cut fleet says ("Showing 20 of 34 namespaces."); "" when the limit left none out. */
export const fleetNote = (fleet) =>
  fleet.total > fleet.namespaces.length ? `Showing ${fleet.namespaces.length} of ${fleet.total} namespaces.` : "";
