import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import { restoreRefusal } from "./restoreVersion";

const refused = (status: number, code: string) => restoreRefusal(new ApiError({ status, code }));

describe("restoreRefusal", () => {
  it("words the refusals that mean the drawer shows a row that moved, and has it read again", () => {
    // Each fails when the drawer would keep showing the row the server no longer holds.
    expect(refused(409, "PRECONDITION_FAILED")).toEqual({
      line: "This memory changed since it was opened. Check the current content, then try again.",
      stale: true,
    });
    expect(refused(423, "LOCKED")).toEqual({ line: "Locked read only: nothing was restored.", stale: true });
    expect(refused(409, "EXPIRED")).toEqual({ line: "This memory expired: nothing was restored.", stale: true });
  });

  it("keeps a contradiction of a pinned memory in the confirmation", () => {
    expect(refused(409, "PINNED_CONFLICT")).toMatchObject({ stale: false });
  });

  it("leaves every other failure to the server's own words", () => {
    // A cap, a privacy filter and a busy server say enough as the error line words them.
    expect(refused(422, "CHAR_LIMIT_EXCEEDED")).toBeNull();
    expect(refused(403, "BLACKLISTED")).toBeNull();
    expect(refused(503, "ADMISSION_CONTENDED")).toBeNull();
    expect(restoreRefusal(new Error("Failed to fetch"))).toBeNull();
  });
});
