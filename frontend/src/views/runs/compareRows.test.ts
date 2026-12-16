import { describe, expect, it } from "vitest";
import type { RunGetResponse, RunIntent } from "../../api";
import { comparePaths, type CompareLetter, type CompareRun } from "./compareRows";

const intent = (path: string, over: Partial<RunIntent> = {}): RunIntent => ({
  repo_id: "0123456789",
  path,
  symbol: "",
  source: "edited",
  kind: "path",
  first_seen: "2026-09-21T11:00:00Z",
  last_seen: "2026-09-21T11:30:00Z",
  ...over,
});

const compared = (letter: CompareLetter, intents: RunIntent[] | null): CompareRun => ({
  key: `team\ncc-${letter}`,
  letter,
  namespace: "team",
  runId: `cc-${letter}`,
  detail: intents === null ? null : ({ intents } as RunGetResponse),
  error: null,
});

describe("comparePaths", () => {
  // Fails when a path one run alone changed is not marked as only in it.
  it("marks a path only one run has", () => {
    const rows = comparePaths([
      compared("A", [intent("billing/models.py"), intent("billing/tax.py")]),
      compared("B", [intent("billing/models.py")]),
    ]);
    expect(rows).toEqual([
      { path: "billing/models.py", cells: ["edited", "edited"], onlyIn: null },
      { path: "billing/tax.py", cells: ["edited", ""], onlyIn: "A" },
    ]);
  });

  // Fails when an edit read after the declaration hides what the run said it would change.
  it("says declared when the run declared the path, whatever it also edited", () => {
    const rows = comparePaths([
      compared("A", [intent("a.py"), intent("a.py", { source: "declared" }), intent("a.py")]),
      compared("B", [intent("a.py")]),
    ]);
    expect(rows[0].cells).toEqual(["declared", "edited"]);
  });

  // Fails when another run's caller file (a radius row) is drawn as this run's change.
  it("leaves radius rows out and reads symbols by their file", () => {
    const rows = comparePaths([
      compared("A", [
        intent("calls_it.py", { kind: "radius", symbol: "billing.models.Invoice" }),
        intent("billing/models.py", { kind: "symbol", symbol: "billing.models.Invoice" }),
        intent("", { kind: "symbol", symbol: "unplaced.Symbol" }),
      ]),
      compared("B", []),
    ]);
    expect(rows).toEqual([{ path: "billing/models.py", cells: ["edited", ""], onlyIn: "A" }]);
  });

  // Fails when a single run's every path reads "only in A".
  it("marks nothing as only in one run when one run is compared", () => {
    expect(comparePaths([compared("A", [intent("a.py")])])).toEqual([
      { path: "a.py", cells: ["edited"], onlyIn: null },
    ]);
  });

  // Fails when the paths sort by the locale instead of by code unit.
  it("sorts the paths by code unit", () => {
    const rows = comparePaths([compared("A", [intent("b.py"), intent("B.py"), intent("a.py")]), compared("B", [])]);
    expect(rows.map((r) => r.path)).toEqual(["B.py", "a.py", "b.py"]);
    expect(rows.every((r) => r.onlyIn === "A")).toBe(true);
  });

  // Fails when a run whose files are not known makes a path of another "only in" it: that
  // says the unknown run does not have it.
  it("marks nothing as only in one run while any run's paths are not known", () => {
    const sent = comparePaths([compared("A", [intent("a.py")]), compared("B", null)]);
    expect(sent).toEqual([{ path: "a.py", cells: ["edited", ""], onlyIn: null }]);
    // A server that sends no intents knows no paths either.
    const unsent = { ...compared("B", []), detail: {} as RunGetResponse };
    expect(comparePaths([compared("A", [intent("a.py")]), unsent])[0].onlyIn).toBeNull();
    // Two runs whose paths are known mark none beside a third that is not.
    const three = comparePaths([compared("A", [intent("a.py")]), compared("B", []), compared("C", null)]);
    expect(three[0].onlyIn).toBeNull();
  });
});
