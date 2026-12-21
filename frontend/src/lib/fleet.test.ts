import { afterEach, describe, expect, it } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { repositoryText } from "../test/opNames";
import { rememberKinds } from "./boot";
import { FLEET_LIMIT, fleetNamespaces, fleetView } from "./fleet";
import { useStore } from "./state";

// The fleet rule, case by case from the shared fixture every copy of the rule is tested
// against. null in a frontend-only checkout, which has no tests tree.
type Case = {
  name: string;
  selected: string;
  rows: Pick<MyNamespaceEntry, "namespace" | "status" | "kind">[];
  want: { namespaces: string[]; total: number };
};
const text = await repositoryText("tests/fixtures", "fleet_namespaces.json");
const fixture = text === null ? null : (JSON.parse(text) as { limit: number; cases: Case[] });

const row = (namespace: string, over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  kind: "memory",
  ...over,
});

describe("fleetNamespaces", () => {
  it.skipIf(fixture === null)("keeps the fixture's limit", () => {
    expect(fixture?.limit).toBe(FLEET_LIMIT);
  });

  it.skipIf(fixture === null).each(fixture?.cases ?? [])("$name", ({ rows, selected, want }) => {
    expect(fleetNamespaces(rows, selected)).toEqual(want);
  });
});

describe("fleetView", () => {
  afterEach(() => localStorage.clear());

  it("sends nothing before the membership read settles", () => {
    expect(fleetView(null, false, "team")).toEqual({ kind: "pending" });
  });

  it("falls back to the selected memory namespace once a failed read settled", () => {
    expect(fleetView(null, true, "team")).toEqual({
      kind: "ready",
      fleet: { namespaces: ["team"], total: 1 },
      fallback: true,
    });
  });

  it("is empty after a failed read when the selected namespace is a repository's", () => {
    rememberKinds([row("code-acme", { kind: "code" })]);
    expect(fleetView(null, true, "code-acme")).toEqual({ kind: "empty" });
    expect(fleetView(null, true, "col-docs")).toEqual({ kind: "empty" });
  });

  it("is empty when the answer keeps no namespace", () => {
    expect(fleetView([], true, "team")).toEqual({ kind: "empty" });
    expect(fleetView([row("code-acme", { kind: "code" })], false, "code-acme")).toEqual({ kind: "empty" });
  });

  it("is ready with the rule's answer when rows survive, settled or not", () => {
    expect(fleetView([row("zeta"), row("team")], false, "team")).toEqual({
      kind: "ready",
      fleet: { namespaces: ["team", "zeta"], total: 2 },
      fallback: false,
    });
  });

  it("is the same with an org admin's org list in the store", () => {
    // `reachOrg` keeps the org's namespaces out of the person's own rows.
    useStore.setState({
      whoami: { authenticated: true, subject: "ann", org: "o", namespaces: [], roles: ["org_admin"], reads_org: true },
    });
    useStore.getState().setMyNamespaces([row("team")]);
    const before = useStore.getState().myNamespaces;
    useStore.getState().setOrgNamespaces([row("org-a", { role: "jwt" }), row("org-b", { role: "jwt" })]);
    const { myNamespaces, orgNamespaces } = useStore.getState();
    expect(orgNamespaces.map((r) => r.namespace)).toEqual(["org-a", "org-b"]);
    expect(myNamespaces).toBe(before);
    expect(fleetView(myNamespaces, true, "team")).toEqual({
      kind: "ready",
      fleet: { namespaces: ["team"], total: 1 },
      fallback: false,
    });
    useStore.setState({ whoami: null, myNamespaces: null, orgNamespaces: [] });
  });
});
