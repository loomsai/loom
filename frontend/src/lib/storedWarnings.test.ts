import { describe, expect, it } from "vitest";
import { storedWarnings } from "./storedWarnings";

describe("storedWarnings", () => {
  it("joins the decision warnings into one line, after the link warnings' line", () => {
    const lines = storedWarnings({
      link_warnings: [
        {
          code: "replaces_unknown",
          key: "replaces",
          declared: "old.md",
          message: "Stored; replaces: old.md is unknown.",
        },
      ],
      decision_warnings: [
        { key: "decision:3f9a0c2e7b1d4a55", code: "unknown", message: "Stored; decisions: one is not linked." },
        { key: "x", code: "not_a_key", message: "Stored; decisions: x is not a key." },
      ],
      properties_skipped: ["owner: a list"],
    });
    expect(lines).toEqual([
      "Stored; replaces: old.md is unknown.",
      "Stored; decisions: one is not linked. Stored; decisions: x is not a key.",
      "Stored; not served as properties: owner: a list.",
    ]);
  });

  it("adds no line without decision warnings, as from a server that serves none", () => {
    expect(storedWarnings({ decision_warnings: [] })).toEqual([]);
    expect(storedWarnings({})).toEqual([]);
  });
});
