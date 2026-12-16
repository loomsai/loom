import { describe, expect, it } from "vitest";
import { CITATION_REASON_WORDS, citationReason, citationsMissed } from "./citationReasons";

describe("The words for a citation reason", () => {
  // Fails if a reason a later server sends is drawn as nothing or as another reason's
  // words, or a name every object inherits is drawn as a function's source.
  it("answers the code for a reason it does not know", () => {
    expect(citationReason("revision_withdrawn")).toBe("revision_withdrawn");
    expect(citationReason("constructor")).toBe("constructor");
    expect(citationReason("superseded")).toBe(CITATION_REASON_WORDS.superseded);
  });
});

describe("The sentence for citations not found", () => {
  const check = (found: number, missed: number, unchecked = 0) => ({
    checked: true,
    verdict_counts: { found, not_in_cited_revision: missed, unchecked },
  });

  // Fails if a citation that was not checked is left out of the total, if one missing
  // citation "were" not found, or if a fact's only citation is counted "1 of its 1".
  it("missing citations are counted of all the fact cites", () => {
    expect(citationsMissed(check(2, 2, 1))).toBe("2 of its 5 citations were not found.");
    expect(citationsMissed(check(2, 1))).toBe("1 of its 3 citations was not found.");
    expect(citationsMissed(check(0, 1))).toBe("Its citation was not found.");
  });

  // Fails if a check that found every citation, or one that never ran, claims a citation
  // is missing.
  it("a check with nothing missing, one that did not run and none say nothing", () => {
    expect(citationsMissed(check(3, 0))).toBe("");
    expect(citationsMissed({ checked: true })).toBe("");
    expect(citationsMissed({ checked: false, reason: "over_budget" })).toBe("");
    expect(
      citationsMissed({ checked: false, reason: "unavailable", verdict_counts: { not_in_cited_revision: 2 } }),
    ).toBe("");
    expect(citationsMissed(null)).toBe("");
    expect(citationsMissed(undefined)).toBe("");
  });
});
