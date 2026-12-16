import { describe, expect, it } from "vitest";
import { lineDiff } from "./lineDiff";

// The line diff the Library's draft review and a skill's Changes tab draw: the fewest
// changes, in order, and no diff past the cap. Each golden is the diff a person reads.

const marks = (a: string, b: string, cap?: number) =>
  lineDiff(a, b, cap)?.map((l) => `${l.kind === "same" ? " " : l.kind === "add" ? "+" : "-"}${l.text}`) ?? null;

describe("lineDiff", () => {
  it("keeps equal texts whole", () => {
    expect(marks("a\nb", "a\nb")).toEqual([" a", " b"]);
  });

  // Fails if a changed line is not one removal then one addition in its place.
  it("replaces a changed line in place", () => {
    expect(marks("a\nb\nc", "a\nB\nc")).toEqual([" a", "-b", "+B", " c"]);
  });

  it("adds and removes lines at either end", () => {
    expect(marks("a\nb", "z\na\nb\nc")).toEqual(["+z", " a", " b", "+c"]);
    expect(marks("z\na\nb\nc", "a\nb")).toEqual(["-z", " a", " b", "-c"]);
    expect(marks("", "a")).toEqual(["-", "+a"]);
  });

  // Fails if the diff is not the shortest one: a moved line costs one removal and one
  // addition, never the lines between.
  it("makes the fewest changes", () => {
    const diff = lineDiff("a\nb\nc\nd\ne", "b\nc\nd\ne\na") ?? [];
    expect(diff.filter((l) => l.kind !== "same")).toHaveLength(2);
    expect(diff.filter((l) => l.kind === "same").map((l) => l.text)).toEqual(["b", "c", "d", "e"]);
  });

  // Fails if two long texts with a few changed lines are not diffed (the old table was
  // quadratic in the lines).
  it("diffs long texts that differ in a few lines", () => {
    const lines = Array.from({ length: 20_000 }, (_, i) => `line ${i}`);
    const changed = [...lines];
    changed[10_000] = "changed";
    const diff = lineDiff(lines.join("\n"), changed.join("\n")) ?? [];
    expect(diff.filter((l) => l.kind !== "same")).toEqual([
      { kind: "del", text: "line 10000" },
      { kind: "add", text: "changed" },
    ]);
  });

  // Fails if a diff past the cap is drawn rather than refused.
  it("gives up past the cap", () => {
    expect(lineDiff("a\nb\nc", "x\ny\nz", 3)).toBeNull();
    expect(lineDiff("a\nb\nc", "x\nb\nc", 2)).not.toBeNull();
  });
});
