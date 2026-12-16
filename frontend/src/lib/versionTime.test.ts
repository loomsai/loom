import { describe, expect, it } from "vitest";
import { versionTime } from "./versionTime";

describe("versionTime", () => {
  it("reads a memory version as the time its stored row was written", () => {
    // Nanoseconds above 2^53: read as a BigInt, so the milliseconds are exact.
    expect(versionTime("1796308329123456789")).toBe("2026-12-03T14:32:09.123Z");
  });

  it("is null for a number outside the range a write time falls in", () => {
    expect(versionTime("3")).toBeNull();
    expect(versionTime("999999999999999999")).toBeNull();
    expect(versionTime("4000000000000000000")).toBeNull();
    expect(versionTime("1000000000000000000")).toBe("2001-09-09T01:46:40.000Z");
  });

  it("is null for text that is not digits", () => {
    expect(versionTime("")).toBeNull();
    expect(versionTime("v2")).toBeNull();
    expect(versionTime("-1796308329123456789")).toBeNull();
    expect(versionTime("1.7e18")).toBeNull();
  });
});
