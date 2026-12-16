import { describe, expect, it } from "vitest";
import { displaySubject, isServiceSubject, namesMe, subjectLabel } from "./grantSubject";

describe("grant subjects", () => {
  it("names the person under any spelling, in any case, as the gate matches", () => {
    expect(namesMe({ subject: "Alice@Example.com", also: ["alice"] }, ["ALICE"])).toBe(true);
    expect(namesMe({ subject: "bob" }, ["alice"])).toBe(false);
    expect(namesMe({ subject: "bob" }, [""])).toBe(false);
  });

  it("reads groups, agents, service accounts, end users and everyone as the header does", () => {
    expect(subjectLabel("group:eng")).toBe("group eng");
    expect(subjectLabel("agent:helper")).toBe("agent helper");
    expect(subjectLabel("sa:reporter-a1b2c3")).toBe("Reporter bot");
    // An end user reads apart from a login of the same name.
    expect(subjectLabel("user:bob")).toBe("user bob");
    expect(subjectLabel("bob")).toBe("bob");
    expect(subjectLabel("everyone", "acme")).toBe("Everyone in acme");
  });
});

describe("displaySubject", () => {
  it("shows a dash for nothing", () => {
    expect(displaySubject(null)).toBe("—");
    expect(displaySubject(undefined)).toBe("—");
    expect(displaySubject("")).toBe("—");
  });

  it("leaves human subjects alone", () => {
    expect(displaySubject("alice@example.com")).toBe("alice@example.com");
    expect(displaySubject("personal-alice")).toBe("personal-alice");
    expect(isServiceSubject("alice@example.com")).toBe(false);
  });

  it("turns a service-account subject into `<Client> bot`", () => {
    expect(isServiceSubject("sa:reporter-a1b2c3")).toBe(true);
    expect(displaySubject("sa:reporter-a1b2c3")).toBe("Reporter bot");
    expect(displaySubject("sa:data_sync-bot-0123456789ab")).toBe("Data Sync Bot bot");
  });

  it("falls back to `Service account` when no client name is left", () => {
    expect(displaySubject("sa:")).toBe("Service account");
    expect(displaySubject("sa:-abcdef")).toBe("Service account");
  });
});
