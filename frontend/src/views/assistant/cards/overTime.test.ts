import { describe, expect, it } from "vitest";
import type { NamespaceFindingsHistory, StoredFindingCode, StoredFindingDay } from "../../../api";
import { overTime } from "./overTime";
import { CARD_SNAPSHOT_MAX } from "./types";

// The audit card's compact table of stored finding counts: what the card keeps of
// `namespace.findings_history`.

const code = (source: string, name: string, meaning = ""): StoredFindingCode => ({
  key: `${source}.${name}`,
  source,
  code: name,
  severity: source === "worklist" ? "" : "warning",
  meaning,
  rule_version: 1,
});

const day = (date: string, counts: Record<string, number>, more: Partial<StoredFindingDay> = {}): StoredFindingDay => ({
  day: date,
  computed_at: `${date}T03:00:00Z`,
  complete: true,
  counts,
  not_run: [],
  rules_skipped: [],
  rose: [],
  rule_changed: [],
  ...more,
});

const history = (codes: StoredFindingCode[], days: StoredFindingDay[]): NamespaceFindingsHistory => ({
  org: "dev",
  namespace: "team-alerts",
  window_days: 30,
  scheduled: true,
  cadence_seconds: 86_400,
  codes,
  days,
  not_shown: [],
});

describe("overTime", () => {
  it("orders rows by source, then newest count", () => {
    const model = overTime(
      history(
        [
          code("worklist", "conflict"),
          code("validate", "orphan_chunks"),
          code("audit", "hash_keys"),
          code("audit", "oversized_values"),
          code("audit", "version_churn"),
          code("audit", "episodic_blobs"),
          code("later", "thing"),
        ],
        [
          day(
            "2026-03-03",
            {
              "worklist.conflict": 9,
              "validate.orphan_chunks": 1,
              "audit.hash_keys": 2,
              "audit.oversized_values": 7,
              "audit.episodic_blobs": 2,
              "later.thing": 50,
            },
            { not_run: ["audit.version_churn"] },
          ),
          day("2026-03-01", { "audit.version_churn": 4 }),
        ],
      ),
    );
    // A source this build does not know comes last; a code that did not run on the newest
    // day comes after the counted ones of its source; equal counts order by code.
    expect(model.rows.map((r) => r.key)).toEqual([
      "audit.oversized_values",
      "audit.episodic_blobs",
      "audit.hash_keys",
      "audit.version_churn",
      "validate.orphan_chunks",
      "worklist.conflict",
      "later.thing",
    ]);
    expect(model.rows.find((r) => r.key === "audit.version_churn")).toMatchObject({ newest: null, first: 4 });
  });

  it("takes the first stored day, not the first day of the window", () => {
    // Three days stored of thirty.
    const model = overTime(
      history(
        [code("audit", "hash_keys"), code("audit", "never_above_zero")],
        [
          day("2026-03-20", { "audit.hash_keys": 8 }, { rose: ["audit.hash_keys"] }),
          day("2026-03-12", {}, { complete: false }),
          day("2026-03-10", { "audit.hash_keys": 3 }),
        ],
      ),
    );
    expect(model).toMatchObject({
      stored: 3,
      windowDays: 30,
      newestDay: "2026-03-20",
      firstDay: "2026-03-10",
      incomplete: ["2026-03-12"],
    });
    // A code that was zero on every stored day has no row.
    expect(model.rows).toEqual([
      {
        key: "audit.hash_keys",
        source: "audit",
        code: "hash_keys",
        newest: 8,
        first: 3,
        change: 5,
        lastRose: "2026-03-20",
        ruleChanged: null,
      },
    ]);
  });

  it("drops last rose when the rule changed after it", () => {
    const codes = [code("audit", "hash_keys"), code("audit", "oversized_values")];
    const model = overTime(
      history(codes, [
        day("2026-03-05", { "audit.hash_keys": 6, "audit.oversized_values": 9 }, { rose: ["audit.oversized_values"] }),
        day(
          "2026-03-04",
          { "audit.hash_keys": 6, "audit.oversized_values": 4 },
          { rule_changed: ["audit.hash_keys", "audit.oversized_values"] },
        ),
        day("2026-03-03", { "audit.hash_keys": 2, "audit.oversized_values": 1 }, { rose: ["audit.hash_keys"] }),
        day("2026-03-02", { "audit.hash_keys": 1, "audit.oversized_values": 1 }),
      ]),
    );
    const [oversized, hash] = model.rows;
    // A count before a rule change is not compared with one after it.
    expect(hash).toMatchObject({
      newest: 6,
      first: null,
      change: null,
      lastRose: null,
      ruleChanged: "2026-03-04",
    });
    // A rise after the change is kept.
    expect(oversized).toMatchObject({
      newest: 9,
      first: null,
      change: null,
      lastRose: "2026-03-05",
      ruleChanged: "2026-03-04",
    });
  });

  it("compares the counts when the rule changed on the first stored day", () => {
    // The first stored day is compared with a day before the window: every count of the
    // window is under the rule's version of that day.
    const model = overTime(
      history(
        [code("audit", "hash_keys")],
        [
          day("2026-03-05", { "audit.hash_keys": 6 }, { rose: ["audit.hash_keys"] }),
          day("2026-03-04", { "audit.hash_keys": 4 }),
          day("2026-03-02", { "audit.hash_keys": 1 }, { rule_changed: ["audit.hash_keys"] }),
        ],
      ),
    );
    expect(model.rows).toEqual([
      {
        key: "audit.hash_keys",
        source: "audit",
        code: "hash_keys",
        newest: 6,
        first: 1,
        change: 5,
        lastRose: "2026-03-05",
        ruleChanged: null,
      },
    ]);
  });

  it("keeps a meaning only for validation rows", () => {
    const model = overTime(
      history(
        [
          code("audit", "hash_keys", "Keys that are hashes."),
          code("validate", "orphan_chunks", "Chunks whose memory is gone."),
          code("validate", "unknown_check"),
          code("worklist", "conflict", "Two live rows disagree."),
        ],
        [
          day("2026-03-05", {
            "audit.hash_keys": 1,
            "validate.orphan_chunks": 2,
            "validate.unknown_check": 1,
            "worklist.conflict": 3,
          }),
        ],
      ),
    );
    expect(model.rows.map((r) => [r.key, r.meaning])).toEqual([
      ["audit.hash_keys", undefined],
      ["validate.orphan_chunks", "Chunks whose memory is gone."],
      ["validate.unknown_check", undefined],
      ["worklist.conflict", undefined],
    ]);
    // One day stored: nothing to compare the newest count with.
    expect(model.rows.every((r) => r.change === null)).toBe(true);
    expect(model).toMatchObject({ stored: 1, newestDay: "2026-03-05", firstDay: "2026-03-05" });
  });

  it("names the kinds not shown without their source, and no stored day leaves no row", () => {
    const empty = overTime({ ...history([], []), scheduled: false, cadence_seconds: 3 * 86_400 });
    expect(empty).toEqual({
      scheduled: false,
      cadenceSeconds: 3 * 86_400,
      windowDays: 30,
      stored: 0,
      newestDay: null,
      firstDay: null,
      incomplete: [],
      notShown: [],
      rows: [],
    });
    const hidden = overTime({
      ...history([code("worklist", "conflict")], [day("2026-03-05", { "worklist.conflict": 1 })]),
      not_shown: ["worklist.skill_draft", "worklist.proposal"],
    });
    expect(hidden.notShown).toEqual(["skill_draft", "proposal"]);
    expect(hidden.rows.map((r) => r.key)).toEqual(["worklist.conflict"]);
  });

  it("a ninety-day answer of sixty codes stays inside the stored card's bound", () => {
    const sources = ["audit", "validate", "worklist"];
    // A validation check's sentence is about 300 characters; only those rows keep one.
    const sentence = "What the check found, in the server's own words. ".repeat(6);
    const codes = Array.from({ length: 60 }, (_, i) => code(sources[i % 3], `stored_finding_code_${i}`, sentence));
    const keys = codes.map((c) => c.key);
    const days = Array.from({ length: 90 }, (_, i) => {
      const date = new Date(Date.UTC(2026, 0, 1 + i)).toISOString().slice(0, 10);
      return day(date, Object.fromEntries(keys.map((k, n) => [k, 1_000_000 + i * n])), {
        complete: false,
        rose: keys,
        rules_skipped: keys,
      });
    });
    const hidden = Array.from({ length: 6 }, (_, i) => `worklist.a_kind_above_the_role_${i}`);
    const model = overTime({ ...history(codes, days), window_days: 90, not_shown: hidden });
    expect(model.rows).toHaveLength(60);
    expect(model.incomplete).toHaveLength(90);
    // A third of the bound is left to the audit's own answer, which the card stores beside it.
    expect(JSON.stringify(model).length).toBeLessThan((CARD_SNAPSHOT_MAX * 2) / 3);
    // The answer itself is past the whole bound: the card could not keep it.
    expect(JSON.stringify(history(codes, days)).length).toBeGreaterThan(CARD_SNAPSHOT_MAX);
  });
});
