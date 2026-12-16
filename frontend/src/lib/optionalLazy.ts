import { type ComponentType, lazy } from "react";

/** A component in its own chunk that the page can do without: it renders nothing when the
 *  chunk cannot load, or when the stale-chunk reload (lib/staleChunk.ts) takes the failure
 *  and the import resolves to nothing. */
export function optionalLazy<M, P extends object>(
  load: () => Promise<M | undefined>,
  pick: (m: M) => ComponentType<P>,
) {
  return lazy<ComponentType<P>>(() =>
    load().then(
      (m) => ({ default: m ? pick(m) : () => null }),
      () => ({ default: () => null }),
    ),
  );
}
