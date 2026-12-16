import { describe, expect, it } from "vitest";
import { repositoryText } from "../test/opNames";
import { INVISIBLE_RANGES } from "./invisibleRanges";
import { countAdded, revealInvisible } from "./invisibleChars";

// The frontend's port of the one rule of characters that render as nothing
// (server/core/invisible_chars.py), checked against the fixture the Python port
// (sdk/python/loom/_invisible.py) is checked against.

type Fixture = { ranges: { first: number; last: number; class: string }[] };
// null in a frontend-only checkout, which has no tests tree.
const text = await repositoryText("tests/fixtures", "invisible_chars.json");
const fixture = text === null ? null : (JSON.parse(text) as Fixture);

const ch = (cp: number) => String.fromCodePoint(cp);

describe("invisibleChars", () => {
  // Fails if the generated table drifted from the fixture.
  it("holds the fixture's ranges", () => {
    if (fixture === null) return;
    expect(INVISIBLE_RANGES.map(([a, b]) => [a, b])).toEqual(fixture.ranges.map((r) => [r.first, r.last]));
  });

  // Fails if a code point at the edge of a range is not escaped, or one just past a range
  // that no other range holds is.
  it("escapes every range's edges and nothing beside them", () => {
    const inside = (cp: number) => INVISIBLE_RANGES.some(([a, b]) => cp >= a && cp <= b);
    for (const [first, last] of INVISIBLE_RANGES) {
      for (const cp of [first, last]) {
        const codepoint = `U+${cp.toString(16).toUpperCase().padStart(4, "0")}`;
        expect(revealInvisible(`a${ch(cp)}b`)).toEqual(["a", { codepoint }, "b"]);
      }
      for (const cp of [first - 1, last + 1]) {
        if (cp < 0x20 || inside(cp) || (cp >= 0xd800 && cp <= 0xdfff)) continue;
        expect(revealInvisible(ch(cp))).toEqual([ch(cp)]);
      }
    }
  });

  it("splits text into plain runs and escapes", () => {
    expect(revealInvisible("run\u{E0041}it​")).toEqual(["run", { codepoint: "U+E0041" }, "it", { codepoint: "U+200B" }]);
    expect(revealInvisible("plain")).toEqual(["plain"]);
  });

  // Fails if the banner counts characters the published text already held.
  it("counts only what the draft adds", () => {
    expect(countAdded("a​b", "a​b​\u{E0041}")).toBe(2);
    expect(countAdded("a​b", "ab")).toBe(0);
  });
});
