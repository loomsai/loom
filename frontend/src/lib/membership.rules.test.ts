import { describe, expect, it } from "vitest";

// The boot says how every recorded request was decided: a join that skips lib/membership
// files a request never announced if it is decided before the next visit, and a withdraw or a
// leave that skips it leaves its entry, so a grant made later reads as that request's approval.

const SOURCES = import.meta.glob<string>(["../**/*.{ts,tsx}", "!../**/*.test.{ts,tsx}"], {
  query: "?raw",
  import: "default",
  eager: true,
});

describe("a request is filed or ends", () => {
  it("only through lib/membership", () => {
    const calls = Object.entries(SOURCES)
      .filter(([path]) => path !== "./membership.ts" && !path.endsWith("/api/namespaces.ts"))
      .flatMap(([path, text]) =>
        [
          ...text.matchAll(
            /\b(joinNamespace|cancelNamespaceRequest|leaveNamespace)\b|\/v1\/namespace\.(join|cancel_request|leave)\b/g,
          ),
        ].map((m) => `${path}:${text.slice(0, m.index).split("\n").length}`),
      );
    expect(Object.keys(SOURCES).length).toBeGreaterThan(50);
    expect(calls).toEqual([]);
  });
});
