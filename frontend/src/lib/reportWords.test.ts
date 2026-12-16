import { describe, expect, it } from "vitest";
import { generatedOpsText } from "../test/opNames";
import { KIND_LABEL, kindLabel, OPEN_STATES, STATE_LABEL, stateLabel, stateTone } from "./reportWords";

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
