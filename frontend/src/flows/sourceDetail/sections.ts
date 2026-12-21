import type { SourceCaller } from "../../lib/knowledgeSources";

/** The fixed sections of a source's details, by role. */
export type SourceSection = "overview" | "coverage" | "contract" | "access" | "content" | "jobs";

/** The sections in the order they show; a section another change fills keeps its place. */
export const SECTION_ORDER: readonly SourceSection[] = [
  "overview",
  "coverage",
  "contract",
  "access",
  "content",
  "jobs",
];

/** Each section's heading. */
export const SECTION_TITLE: Record<SourceSection, string> = {
  overview: "Overview",
  coverage: "Coverage",
  contract: "Contract",
  access: "Access",
  content: "Content",
  jobs: "Jobs",
};

/** Whether `caller` sees section `s`: Overview and Coverage every reader of the place, the
 *  rest its administrator. Access, which holds the exclusion list, also shows to a caller
 *  who may change that list (`changesExclusions`): for an assigned source, the subject that
 *  assigned it and a platform administrator. A section a caller does not see is not drawn. */
export function sectionShown(s: SourceSection, caller: SourceCaller, changesExclusions = false): boolean {
  return s === "overview" || s === "coverage" || caller.admin || (s === "access" && changesExclusions);
}

/** Whether Coverage carries its controls beside the progress line: for the place's
 *  administrator alone, so a reader sees no control there. */
export const coverageControlsShown = (caller: SourceCaller): boolean => caller.admin;
