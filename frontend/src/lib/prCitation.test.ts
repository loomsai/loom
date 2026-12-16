import { describe, expect, it } from "vitest";
import { prCitationUrl } from "./prCitation";

describe("prCitationUrl", () => {
  it("prCitationUrl", () => {
    expect(prCitationUrl("pr:github.com/acme/shop#7")).toBe("https://github.com/acme/shop/pull/7");
    expect(prCitationUrl("pr:git.example.com/acme/shop#12")).toBe("https://git.example.com/acme/shop/pulls/12");
    // Two path parts, a pull request zero, and another kind of citation name no pull request.
    expect(prCitationUrl("pr:a/b#7")).toBeNull();
    expect(prCitationUrl("pr:github.com/a/b#0")).toBeNull();
    expect(prCitationUrl("knowledge:x/y#z")).toBeNull();
  });
});
