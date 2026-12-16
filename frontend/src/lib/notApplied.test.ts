import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import { notApplied, notSupportedLine, refusedField } from "./notApplied";

// FR-81: a field a server a release behind ignored or refused is reported, never served.

describe("notApplied", () => {
  it("names the sent fields the answer ignored, in the order sent", () => {
    expect(notApplied({ ignored_args: ["mine", "namespaces", "stale"] }, ["stale", "mine", "repo"])).toEqual([
      "stale",
      "mine",
    ]);
    expect(notApplied({}, ["stale"])).toEqual([]);
  });
});

describe("refusedField", () => {
  it("names the field a validation 422 refuses", () => {
    const e = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      detail: { code: "VALIDATION_FAILED", errors: [{ loc: ["order"], msg: "Input should be 'ingested'" }] },
    });
    expect(refusedField(e, ["order"])).toBe("order");
    expect(refusedField(e, ["stale"])).toBeNull();
    expect(refusedField(new ApiError({ status: 403 }), ["order"])).toBeNull();
    expect(refusedField(new Error("x"), ["order"])).toBeNull();
  });
});

describe("notSupportedLine", () => {
  it("says nothing was listed", () => {
    expect(notSupportedLine("stale")).toBe("This server does not support stale; nothing was listed.");
  });
});
