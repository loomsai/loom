// The read the sidebar's Review queue dot and the Review queue's Upstream changes tab share:
// `memory.health` with `events_only`, of which they keep the upstream counts. Apart from
// `api/upstream.ts`: the sidebar reads only this probe.
import { post } from "../api";

/** Mirrors the upstream fields of `server/memory/api/models_admin.py::MemoryHealthStaleness`. */
export interface UpstreamProbe {
  /** The memories whose upstream changed after they were written or last confirmed, one
   *  per memory and edge; null when the count could not be read. */
  flagged: number | null;
  /** `flagged` is a floor: the count stopped at its time or its cap. */
  lowerBound: boolean;
  /** Whether the namespace may hold an edge that raises upstream notes: false means none
   *  does; null when that could not be read, or a server a release behind sent nothing. */
  edges: boolean | null;
}

interface Staleness {
  upstream_flagged?: number | null;
  upstream_flagged_lower_bound?: boolean;
  upstream_edges?: boolean | null;
}

export async function readUpstreamProbe(scope: { org: string; namespace: string }): Promise<UpstreamProbe> {
  const r = await post<{ staleness?: Staleness }>("/v1/memory.health", {
    org: scope.org,
    namespace: scope.namespace,
    events_only: true,
  });
  const s = r.staleness ?? {};
  return {
    // A server a release behind counts no upstream note and sends no field: nothing to list.
    flagged: "upstream_flagged" in s ? (s.upstream_flagged ?? null) : 0,
    lowerBound: s.upstream_flagged_lower_bound === true,
    edges: s.upstream_edges ?? null,
  };
}
