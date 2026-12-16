// A day and the instant it starts: `dayAt` reads back the day `dayBound` was given, in the
// zone the tests run in, whichever that is.
import { describe, expect, it } from "vitest";
import { dayAt, dayBound } from "./DateRange";

describe("dayAt", () => {
  // Fails when the day is read in UTC where the local day differs, or when the last day
  // of a month or a leap day reads as its neighbour.
  it("dayAt is the day dayBound starts", () => {
    for (const day of ["2026-03-01", "2024-02-29", "2026-12-31"]) expect(dayAt(dayBound(day))).toBe(day);
  });

  // Fails when a text that is no time reads as some day: a field filled from it would send
  // a date the document never had.
  it("is empty for no text and for text that is no time", () => {
    expect(dayAt("")).toBe("");
    expect(dayAt("not a time")).toBe("");
  });
});
