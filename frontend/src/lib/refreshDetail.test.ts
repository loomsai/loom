import { describe, expect, it } from "vitest";
import { refreshDetail } from "./refreshDetail";

describe("refreshDetail", () => {
  it("drops the fields a code.refresh caller left empty", () => {
    expect(refreshDetail("agent=catchup expected_head=")).toBe("agent=catchup");
    expect(refreshDetail("agent=ci expected_head=4645c25c46fc")).toBe("agent=ci expected_head=4645c25c46fc");
    expect(refreshDetail("")).toBe("");
  });
});
