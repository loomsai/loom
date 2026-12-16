import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import { isOpAbsent, isOpAbsentNotMissing } from "./opAbsent";

describe("isOpAbsent: a server without an op is a stated result", () => {
  it("404 and 405 are absent; an unknown-op code is absent", () => {
    expect(isOpAbsent(new ApiError({ status: 404 }))).toBe(true);
    expect(isOpAbsent(new ApiError({ status: 405 }))).toBe(true);
    expect(isOpAbsent(new ApiError({ status: 400, code: "UNKNOWN_OP" }))).toBe(true);
  });
  it("a refusal, a server error or a network error is not", () => {
    expect(isOpAbsent(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }))).toBe(false);
    expect(isOpAbsent(new ApiError({ status: 500 }))).toBe(false);
    expect(isOpAbsent(new Error("Failed to fetch"))).toBe(false);
  });
});

describe("isOpAbsentNotMissing: an op's own 404 is not its absence", () => {
  it("a 404 without the server's code is absent; one naming a missing row is not", () => {
    expect(isOpAbsentNotMissing(new ApiError({ status: 404 }))).toBe(true);
    expect(isOpAbsentNotMissing(new ApiError({ status: 400, code: "UNKNOWN_OP" }))).toBe(true);
    expect(isOpAbsentNotMissing(new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND" }))).toBe(false);
    expect(isOpAbsentNotMissing(new ApiError({ status: 422, code: "VALIDATION_FAILED" }))).toBe(false);
  });
});
