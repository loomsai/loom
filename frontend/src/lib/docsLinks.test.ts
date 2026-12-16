import { describe, expect, it } from "vitest";
import { docsUrl, helpAddressDocs } from "./docsLinks";

describe("docsUrl", () => {
  it("routes a docs page the way the docs site does", () => {
    expect(docsUrl("index.md")).toBe("https://loom.clickhouse.com/docs");
    expect(docsUrl("guides/index.md")).toBe("https://loom.clickhouse.com/docs/guides");
    expect(docsUrl("guides/tokens-and-grants.md", "mint-a-token")).toBe(
      "https://loom.clickhouse.com/docs/guides/tokens-and-grants#mint-a-token",
    );
    // Only a trailing index.md is a folder.
    expect(docsUrl("features/reindex.md")).toBe("https://loom.clickhouse.com/docs/features/reindex");
  });
});

describe("helpAddressDocs", () => {
  const at = (href: string) => helpAddressDocs(new URL(href, "https://loom.example"));

  it("sends a bookmarked docs address to its page and section on the docs site", () => {
    expect(at("/help?page=guides/tokens-and-grants.md#revoke-and-rotate")).toBe(
      "https://loom.clickhouse.com/docs/guides/tokens-and-grants#revoke-and-rotate",
    );
    expect(at("/help")).toBe("https://loom.clickhouse.com/docs");
    expect(at("/?view=help&page=features/reindex.md")).toBe("https://loom.clickhouse.com/docs/features/reindex");
  });

  it("leaves every other address alone", () => {
    expect(at("/memories")).toBeNull();
    expect(at("/helpers")).toBeNull();
    expect(at("/?view=memories&page=x.md")).toBeNull();
    expect(at("/memories?view=help")).toBeNull();
  });
});
