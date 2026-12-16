// How the Memories page words a memory's instruction-file refs: the badge on its card and
// the warning in the inspector's edit form.
import type { InstructionRef } from "../api";

/** The longest file path a badge shows; a longer one keeps its end, after "…". */
const PATH_CHARS = 40;

/** The ref's file, relative to the repository, cut to 40 characters with a leading "…". */
export function refPath(ref: InstructionRef): string {
  const path = ref.path || "an instruction file";
  return path.length > PATH_CHARS ? `…${path.slice(-(PATH_CHARS - 1))}` : path;
}

/** The ref's repository by name, or "a repository" when the server has none. */
export function refRepo(ref: InstructionRef): string {
  return ref.repo_name || "a repository";
}

/** Whether the ref's file carries the memory: a line on the default branch, or one a
 *  reviewer kept when Loom proposed removing it. */
export function inFile(ref: InstructionRef): boolean {
  return ref.state === "present" || ref.state === "kept";
}

/** A card badge: its text, its tooltip ("" for none) and its colour. */
export interface RefBadge {
  text: string;
  tip: string;
  state: "info" | "warning" | "neutral";
}

/** The badge of one ref. A line at an older wording says Loom still serves the memory in
 *  that repository; a commit is named in the tooltip only when the ref has one. */
export function refBadge(ref: InstructionRef): RefBadge {
  const repo = refRepo(ref);
  const commit = ref.commit ? `commit ${ref.commit.slice(0, 12)}` : "";
  const tip = (...parts: string[]) => parts.filter(Boolean).join(" · ");
  if (!inFile(ref)) return { text: `Declined in review · ${repo}`, tip: tip(commit), state: "neutral" };
  if (ref.current) return { text: `In ${refPath(ref)} · ${repo}`, tip: tip(commit), state: "info" };
  const why = `Loom serves this memory there until the line is updated${
    ref.rewrite_declined ? "; a rewrite was declined in review" : ""
  }`;
  return { text: `${refPath(ref)} has an older wording · ${repo}`, tip: tip(why, commit), state: "warning" };
}
