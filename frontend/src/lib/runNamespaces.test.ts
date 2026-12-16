import { describe, expect, it } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { MAX_RUN_NAMESPACES, runNamespaces } from "./runNamespaces";

const row = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  ...over,
});

describe("runNamespaces", () => {
  it("puts the person's own namespace first and cuts at the cap", () => {
    const teams = Array.from({ length: 102 }, (_, i) => row(`team-${String(i).padStart(3, "0")}`));
    const { names, leftOut } = runNamespaces([...teams, row("personal-ada"), row("col-me-ada")], "team-000");
    expect(names).toHaveLength(MAX_RUN_NAMESPACES);
    expect(names.slice(0, 3)).toEqual(["col-me-ada", "personal-ada", "team-001"]);
    expect(names[99]).toBe("team-098");
    // 101 teams other than the run's, and two own places: 103, three past the bound.
    expect(leftOut).toBe(3);
  });

  it("names each readable namespace once, never the run's, a repository, a tracker or a pending grant", () => {
    const { names, leftOut } = runNamespaces(
      [
        row("team"),
        row("platform"),
        row("platform", { role: "admin" }),
        row("repo", { kind: "code" }),
        row("issues", { kind: "tracker" }),
        row("tickets", { kind: "qa" }),
        row("asked", { status: "pending" }),
        row("*", { role: "jwt" }),
        row("col-handbook", { kind: "collection" }),
      ],
      "team",
    );
    expect(names).toEqual(["col-handbook", "platform"]);
    expect(leftOut).toBe(0);
  });

  it("names none before the rows load", () => {
    expect(runNamespaces(null, "team")).toEqual({ names: [], leftOut: 0 });
  });

  it("the same rows in another order send the same names", () => {
    const a = runNamespaces([row("b"), row("a"), row("personal-x")], "team").names;
    const b = runNamespaces([row("personal-x"), row("a"), row("b")], "team").names;
    expect(a).toEqual(["personal-x", "a", "b"]);
    expect(b).toEqual(a);
  });
});
