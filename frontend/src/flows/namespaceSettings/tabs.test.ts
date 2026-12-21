import { describe, expect, it } from "vitest";
import type { NamespaceInfo, WhoAmI } from "../../api";
import { fieldServed, orgAdminFieldsShown, readOnlySections, tabsShown, type SettingsSubject } from "./tabs";

const NAMESPACE: SettingsSubject = { kind: "namespace", org: "dev", namespace: "team" };
const COLLECTION: SettingsSubject = { kind: "collection", org: "dev", collection: "c1", address: "col-c1" };
const who = (roles: string[]): WhoAmI => ({ authenticated: true, subject: "me@example.com", org: "dev", roles });

describe("the settings' tabs", () => {
  it.each([NAMESPACE, COLLECTION])("are all four for a manager of a %j, and none below", (subject) => {
    expect(tabsShown(subject, true)).toEqual(["general", "answers", "governance", "vector_search"]);
    expect(tabsShown(subject, false)).toEqual([]);
  });

  // Fails when a caller below admin gets no section, or the admin gets a read-only one.
  it.each([NAMESPACE, COLLECTION])("stack General and Vector search read-only below admin: %j", (subject) => {
    expect(readOnlySections(subject, false)).toEqual(["general", "vector_search"]);
    expect(readOnlySections(subject, true)).toEqual([]);
  });

  it.each([
    [["platform_admin"], true],
    [["org_admin"], true],
    [["admin"], false],
    [["writer"], false],
    [[], false],
  ])("show the org admin's fields to %j: %s", (roles, shown) => {
    expect(orgAdminFieldsShown(who(roles))).toBe(shown);
  });

  it("show no org admin's field before whoami is read", () => {
    expect(orgAdminFieldsShown(null)).toBe(false);
  });

  // Fails when a field an older server left out reads as served, or a null value as absent.
  it("read a field as served only when the answer carries it", () => {
    const answer = { namespace: "team", join_policy: undefined, capture_generation_io: null } as Partial<NamespaceInfo>;
    expect(fieldServed(answer, "namespace")).toBe(true);
    expect(fieldServed(answer, "capture_generation_io")).toBe(true);
    expect(fieldServed(answer, "join_policy")).toBe(true);
    expect(fieldServed(answer, "visibility")).toBe(false);
    expect(fieldServed<Partial<NamespaceInfo>>(null, "namespace")).toBe(false);
  });
});
