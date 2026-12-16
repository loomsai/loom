// What the dashboard says of a built index beside its state: the parts of the line under
// a ready document vector index in a namespace's settings, and the sentence that ends the
// lexical index line of the assistant's document inspection. Pure text from the figures
// the server answers. Rollup may merge a module this small into the boot chunk, where no
// view module may run, so it is not under views/.
import { fmtInt } from "./format";

/** The embedding model and the vector width an index is built of. */
export const modelPart = (model: string, dimensions: number) => `${model}, ${fmtInt(dimensions)} dimensions`;

/** The words a time follows: when the build was first ready, and when it was last verified. */
export const BUILT = "built";
export const LAST_VERIFIED = "last verified";

/** The parts the index is stored in. */
export const partsPart = (parts: number) => (parts === 1 ? "1 part" : `${fmtInt(parts)} parts`);

/** The share, 0 to 1, of the index's rows whose chunk is no longer live, to one decimal. */
export const deadRowsPart = (share: number) => `${(share * 100).toFixed(1)}% of rows are dead`;

/** What the last check of a namespace's postings did, from its two counts; "" when it
 *  wrote none and found none. */
export function lastCheckSentence(filled: number, orphans: number): string {
  const found = `found ${fmtInt(orphans)} ${orphans === 1 ? "orphan" : "orphans"}`;
  if (filled > 0 && orphans > 0) return `The last check filled ${fmtInt(filled)} and ${found}.`;
  if (filled > 0) return `The last check filled ${fmtInt(filled)}.`;
  if (orphans > 0) return `The last check ${found}.`;
  return "";
}
