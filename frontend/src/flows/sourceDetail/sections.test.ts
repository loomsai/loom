import { describe, expect, it } from "vitest";
import type { SourceCaller } from "../../lib/knowledgeSources";
import { coverageControlsShown, SECTION_ORDER, sectionShown } from "./sections";

const VIEWER: SourceCaller = { subject: "rae", admin: false, writer: false, platformAdmin: false, closed: false };
const WRITER: SourceCaller = { ...VIEWER, writer: true };
const ADMIN: SourceCaller = { ...VIEWER, admin: true, writer: true };

describe("a source's sections by role", () => {
  it("are in a fixed order", () => {
    expect(SECTION_ORDER).toEqual(["overview", "coverage", "contract", "access", "content", "jobs"]);
  });

  // Fails when a reader below admin is shown a section kept for the place's administrator,
  // or the administrator misses one.
  it.each([
    ["viewer", VIEWER, ["overview", "coverage"]],
    ["writer", WRITER, ["overview", "coverage"]],
    ["admin", ADMIN, ["overview", "coverage", "contract", "access", "content", "jobs"]],
  ] as const)("shows the %s its sections", (_name, caller, shown) => {
    expect(SECTION_ORDER.filter((s) => sectionShown(s, caller))).toEqual(shown);
  });

  // Fails when a caller who may change an assigned source's exclusion list (the subject
  // that assigned it, or a platform admin who only reads the place) loses the list.
  it("shows Access to a caller below admin who may change the exclusion list", () => {
    expect(SECTION_ORDER.filter((s) => sectionShown(s, VIEWER, true))).toEqual(["overview", "coverage", "access"]);
    expect(SECTION_ORDER.filter((s) => sectionShown(s, ADMIN, true))).toEqual(SECTION_ORDER);
  });

  it("gives Coverage its controls for the administrator alone", () => {
    expect(coverageControlsShown(VIEWER)).toBe(false);
    expect(coverageControlsShown(WRITER)).toBe(false);
    expect(coverageControlsShown(ADMIN)).toBe(true);
  });
});
