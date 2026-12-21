import { useId } from "react";

/** Why a place the Library shows has no document sources of its own, by what it is. */
export const NO_SOURCES = {
  all: "All documents is every place you read and has no document sources of its own. Pick a namespace or a collection to see its sources.",
  personal: "My files have no document sources. Add a source adds one to a collection.",
  repository: "A repository's documents come from its own files: it has no document sources.",
} as const;

/** The Sources panel of a place that has no document sources of its own, which the rail's
 *  Document sources opens as it opens any place's: one line says why. */
export function NoSourcesPanel({ line }: { line: string }) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId} className="mb-6">
      <h2 id={headingId} className="mb-2 text-sm font-semibold text-text">
        Sources
      </h2>
      <p className="m-0 text-sm text-text-muted">{line}</p>
    </section>
  );
}
