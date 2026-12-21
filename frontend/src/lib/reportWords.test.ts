import { describe, expect, it } from "vitest";
import { generatedOpsText } from "../test/opNames";
import type { ReportDetail } from "../api/reports";
import {
  KIND_LABEL,
  kindLabel,
  OPEN_STATES,
  removalAsk,
  reportName,
  requesterOutcome,
  STATE_LABEL,
  stateLabel,
  stateTone,
} from "./reportWords";

describe("the report words", () => {
  // Fails when the server gains a kind or a state the dashboard shows as a raw code.
  it("every kind and state the server sends has one label", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    const values = (field: string) => {
      const line = new RegExp(`export interface KnowledgeReport \\{[^}]*?\\n  ${field}: ([^;]+);`).exec(text);
      return [...(line?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    };
    expect(Object.keys(KIND_LABEL).sort()).toEqual(values("kind").sort());
    expect(Object.keys(STATE_LABEL).sort()).toEqual(values("state").sort());
    expect(values("kind").length).toBeGreaterThan(0);
    expect(values("state").length).toBeGreaterThan(0);
    const labels = [...Object.values(KIND_LABEL), ...Object.values(STATE_LABEL)];
    expect(new Set(labels).size).toBe(labels.length);
  });

  // Fails when a value this build has no words for is shown as nothing, a state that waits
  // on the reporter does not warn, or an open state is missing from the starting filter.
  it("shows an unknown value as sent, and warns only where a person is waited for", () => {
    expect(kindLabel("duplicate")).toBe("duplicate");
    expect(stateLabel("escalated")).toBe("escalated");
    expect(Object.keys(STATE_LABEL).map(stateTone)).toEqual(["info", "info", "warning", "neutral", "neutral"]);
    expect(stateTone("escalated")).toBe("neutral");
    expect(OPEN_STATES).toEqual(["open", "taken", "needs_evidence"]);
  });
});

describe("a report where another surface names it", () => {
  // Fails when a report is named by anything but its kind and the item its row names, or a
  // report with no target, or about a document the caller may not know of, names an item.
  it("says its kind and its item", () => {
    const row = { kind: "incorrect" as const, target_kind: "memory" as const, target_key: "policy/refund-window" };
    expect(reportName(row)).toBe("Incorrect: policy/refund-window");
    expect(reportName({ kind: "missing", target_kind: "", target_key: "" })).toBe("Missing");
    expect(reportName({ kind: "outdated", target_kind: "document", target_key: "" })).toBe(
      "Outdated: A document that is not shown to you",
    );
    expect(
      reportName({ kind: "remove", target_kind: "document", target_key: "slack://c/1", remove_what: "item" }),
    ).toBe("Removal request: remove this thread · slack://c/1");
  });
});

describe("what a removal request's requester reads", () => {
  const request = (over: Partial<ReportDetail>) =>
    ({
      kind: "remove",
      state: "taken",
      target_kind: "document",
      target_key: "zoom://acme/weekly",
      updated_at: "2026-12-03T10:00:00Z",
      remove_what: "item",
      resolution_action: null,
      ...over,
    }) as ReportDetail;
  const thread = { target_key: "slack://T1/C1/1700000000.000100" };

  // Fails when a line says "removed" before Loom removed the item, says it of an exclusion,
  // names a hold, or calls a Slack thread a meeting.
  it("says what was done and when, by the version that did it", () => {
    const lines = [
      request({ resolution_action: { kind: "rule_added", ref: "r_3" } }),
      request({ resolution_action: { kind: "deleted_for_good" } }),
      request({ state: "resolved", resolution_action: { kind: "deleted_for_good" } }),
      request({ state: "resolved", resolution_action: { kind: "rule_added", ref: "r_3" } }),
      request({ state: "resolved", resolution_action: { kind: "excluded" } }),
      request({ resolution_action: { kind: "speaker_erasure", ref: "e1" } }),
      request({ state: "resolved", resolution_action: { kind: "speaker_erasure", ref: "e1" } }),
      request({ state: "dismissed", resolution_action: { kind: "declined", reason: "kept for the audit" } }),
    ].map(requesterOutcome);
    expect(lines).toEqual([
      "This meeting is being removed from Loom (started Dec 3, 2026).",
      "This meeting is being removed from Loom (started Dec 3, 2026).",
      "Done: this meeting was removed from Loom on Dec 3, 2026.",
      "Done: this meeting was removed from Loom and won't be read again (Dec 3, 2026).",
      "Done: this meeting is out of Loom's search and agents (Dec 3, 2026).",
      "Your words are being removed (started Dec 3, 2026).",
      "Your words were removed from Loom.",
      "Declined: kept for the audit",
    ]);
    expect(lines[4]).not.toMatch(/removed/);
    expect(lines.join(" ")).not.toMatch(/hold/i);
    expect(requesterOutcome(request({ ...thread, resolution_action: { kind: "excluded" }, state: "resolved" }))).toBe(
      "Done: this thread is out of Loom's search and agents (Dec 3, 2026).",
    );
  });

  // Fails when a request whose removal was cancelled, or a report of another kind, gets a line.
  it("says nothing while nothing was done", () => {
    expect(requesterOutcome(request({}))).toBeNull();
    expect(requesterOutcome(request({ kind: "incorrect", resolution_action: { kind: "excluded" } }))).toBeNull();
    expect(requesterOutcome(request({ state: "open", resolution_action: { kind: "excluded" } }))).toBeNull();
  });

  // Fails when a decision whose meeting or thread the caller is not served is named a
  // meeting: a requester asking about a decision from a chat would read "meeting".
  it("names what a request asks", () => {
    expect(removalAsk(request({ remove_what: "my_words" }))).toBe("remove my words");
    expect(removalAsk(request({}))).toBe("remove this meeting");
    expect(removalAsk(request(thread))).toBe("remove this thread");
    const decision = { target_kind: "memory" as const, target_key: "export-date" };
    expect(removalAsk(request(decision))).toBe("remove this meeting or thread");
    expect(removalAsk(request({ ...decision, cited_document: thread.target_key }))).toBe("remove this thread");
    expect(requesterOutcome(request({ ...decision, state: "resolved", resolution_action: { kind: "excluded" } }))).toBe(
      "Done: this meeting or thread is out of Loom's search and agents (Dec 3, 2026).",
    );
  });
});
