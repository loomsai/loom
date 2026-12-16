import { describe, expect, it } from "vitest";
import { repositoryText } from "../test/opNames";
import { ApiError } from "./errors";
import {
  REFERENCE_UNSTORED,
  REPORT_REASON_WORDS,
  resolveFailureWords,
  SERVER_WORDED_REASONS,
  TARGET_ROW_UNSERVED,
  TARGET_UNREADABLE,
} from "./reportReasons";

const refused = (reason?: string) =>
  new ApiError({
    status: 422,
    code: "VALIDATION_FAILED",
    message: "the server's own words",
    detail: reason === undefined ? {} : { reason },
  });

/** The codes one tuple of the server's rules declares, in its order. */
function declared(source: string, name: string): string[] {
  const tuple = new RegExp(`^${name}: tuple\\[str, \\.\\.\\.\\] = \\(([^)]*)\\)`, "m").exec(source);
  return [...(tuple?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
}

describe("the words of a refused resolve", () => {
  // Fails when the server refuses a resolve with a code the dashboard has neither words nor
  // a listed reason to show the server's message for, when the dashboard keeps words for a
  // code the server no longer sends, or when a tuple was renamed and the pattern finds none.
  it("has words for every reason the server sends", async () => {
    const rules = await repositoryText("server", "knowledge/domain/reports.py");
    if (rules === null) return; // a frontend-only checkout has no server tree
    const resolve = declared(rules, "RESOLVE_REASONS");
    const reference = declared(rules, "REFERENCE_REASONS");
    expect(resolve.length).toBeGreaterThan(0);
    expect(reference.length).toBeGreaterThan(0);
    const worded = Object.keys(REPORT_REASON_WORDS);
    expect(worded.filter((code) => SERVER_WORDED_REASONS.has(code))).toEqual([]);
    expect([...worded, ...SERVER_WORDED_REASONS].sort()).toEqual([...resolve, ...reference].sort());
  });

  // Fails when a reference refused by a server that does not know references reads as a
  // revision the person forgot, or when a report about an item reads as an upgrade.
  it("says an older build cannot store a reference", () => {
    expect(resolveFailureWords(refused("revision_missing"), "reference")).toBe(REFERENCE_UNSTORED);
    expect(resolveFailureWords(refused("revision_missing"), "item")).toBe(REPORT_REASON_WORDS.revision_missing);
    expect(REFERENCE_UNSTORED).not.toBe(REPORT_REASON_WORDS.revision_missing);
  });

  // Fails when a code the map does not hold, a code listed as the server's to word, a
  // refusal with no code, a code that is no string or a name every object carries shows
  // another reason's words or nothing.
  it.each<[string, unknown]>([
    ["a reason it does not know", refused("held_for_audit")],
    ["a reason left to the server", refused("reference_misplaced")],
    ["no reason", refused()],
    [
      "a reason that is no text",
      new ApiError({ status: 422, message: "the server's own words", detail: { reason: 7 } }),
    ],
    ["a reason named as an object's own member", refused("constructor")],
  ])("shows the server's message for %s", (_case, error) => {
    for (const form of ["item", "reference"] as const)
      expect(resolveFailureWords(error, form)).toContain("the server's own words");
  });

  // Fails when a failure that is no refusal of the server's shows nothing.
  it("words a failure that carries no answer", () => {
    expect(resolveFailureWords(new TypeError("Failed to fetch"), "item")).not.toBe("");
  });

  // Fails when a sentence shown to a person names an operation or a wire field.
  it("names no operation and no field in its words", () => {
    const sentences = [
      ...Object.values(REPORT_REASON_WORDS),
      TARGET_UNREADABLE,
      TARGET_ROW_UNSERVED,
      REFERENCE_UNSTORED,
    ];
    expect(sentences.length).toBeGreaterThan(3);
    for (const sentence of sentences) {
      expect(sentence).not.toMatch(/_/);
      // An operation is words joined by dots, with no space after the dot.
      expect(sentence).not.toMatch(/[a-z]\.[a-z]/);
      expect(sentence).toMatch(/^[A-Z].*\.$/);
    }
  });
});
