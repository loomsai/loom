import { describe, expect, it } from "vitest";
import type { CopyRule, CopyRuleConditions, CopyRuleRun } from "../api/copyRules";
import { escapeRegExp, opNames, repositoryText } from "../test/opNames";
import {
  DAILY_FORM,
  EMPTY_FORM,
  FAILED_OUTCOME,
  LIMITS,
  OUTCOME_WORDS,
  REVISE_ENDS_SCHEDULE,
  RULE_ID,
  RUNS_OFF,
  RUN_BOUNDS,
  RUN_BUSY,
  RUN_REFUSED,
  RUN_TOO_WIDE,
  SCHEDULE_EVERY,
  SCHEDULE_HINT,
  SCHEDULE_IGNORED,
  SCHEDULE_LABEL,
  SCHEDULE_MAX_HOURS,
  SCHEDULE_NEEDS_ENABLED,
  SCHEDULE_ON,
  SCHEDULE_RANGE,
  SCHEDULE_UNITS,
  SCHEDULE_UNIT_NAME,
  TRUNCATED,
  UNKNOWN_OUTCOME,
  UNREADABLE,
  conditionsWords,
  formOf,
  heldBack,
  lastRunCounts,
  noPastRuns,
  outcomeWords,
  pastBy,
  pastKind,
  pastProposed,
  pastRun,
  WITHHELD,
  previewSummary,
  proposeLabel,
  ruleWords,
  runRefusal,
  runSummary,
  runUnavailable,
  runWords,
  sameConditions,
  scheduleHours,
  scheduleUnavailable,
  scheduleWords,
  scheduled,
  selects,
  shownOf,
  toConditions,
  undecidedWords,
  whoDecides,
  whoReads,
  type ScheduleForm,
} from "./copyRules";
import { ApiError } from "./errors";

// What a copy rule selects, in words: the one place the wording lives.

const ALL: CopyRuleConditions = {
  memory_type: "decision",
  key_prefix: "team/",
  tags_all: ["a", "b"],
  tags_any: ["c", "d"],
  pinned: true,
  verified: true,
  updated_within_days: 30,
  agent: "planner",
  served_to: { readers: 3, within_days: 14 },
};

const rule = (over: Partial<CopyRule> = {}): CopyRule => ({
  rule_id: "runbooks",
  from_namespace: "ops",
  conditions: { key_prefix: "runbooks/" },
  enabled: false,
  revision: 1,
  owner: "olga@example.com",
  created_at: "2026-03-04T10:00:00",
  updated_at: "2026-03-04T10:00:00",
  readable: true,
  ...over,
});

describe("conditionsWords", () => {
  it("words every condition, alone and together", async () => {
    expect(conditionsWords({ memory_type: "decision" })).toBe("type decision");
    expect(conditionsWords({ key_prefix: "team/" })).toBe("key starts with team/");
    expect(conditionsWords({ tags_all: ["a", "b"] })).toBe("has all of: a, b");
    expect(conditionsWords({ tags_any: ["a", "b"] })).toBe("has any of: a, b");
    expect(conditionsWords({ pinned: true })).toBe("pinned");
    expect(conditionsWords({ verified: true })).toBe("verified by another person");
    expect(conditionsWords({ pinned: true, updated_within_days: 30 })).toBe("pinned; updated in the last 30 days");
    expect(conditionsWords({ pinned: true, updated_within_days: 1 })).toBe("pinned; updated in the last day");
    expect(conditionsWords({ pinned: true, agent: "planner" })).toBe("pinned; from agent planner");
    expect(conditionsWords({ pinned: true, served_to: { readers: 1, within_days: 1 } })).toBe(
      "pinned; served to at least 1 reader in 1 day",
    );
    // Every condition, in the order a rule states them, whatever the order of the keys.
    const together =
      "type decision; key starts with team/; has all of: a, b; has any of: c, d; pinned; " +
      "verified by another person; updated in the last 30 days; from agent planner; " +
      "served to at least 3 readers in 14 days";
    expect(conditionsWords(ALL)).toBe(together);
    expect(conditionsWords(Object.fromEntries(Object.entries(ALL).reverse()))).toBe(together);
    // No operation is rendered, and no condition by its field name (the ones that are not
    // plain words: `pinned` is both).
    const { names } = await opNames();
    const fields = Object.keys(ALL).filter((k) => k.includes("_"));
    const banned = new RegExp(`(${[...names, ...fields].map(escapeRegExp).join("|")})`);
    expect(together).not.toMatch(banned);
    expect(UNREADABLE).not.toMatch(banned);
  });

  it("words nothing for conditions it cannot read", () => {
    // A condition this dashboard does not know: the rest would read as a wider rule.
    expect(conditionsWords({ key_prefix: "team/", read_by_at_least: 3 })).toBeNull();
    // One named as a property every object inherits is as unknown as any other.
    expect(conditionsWords({ key_prefix: "team/", constructor: 1 })).toBeNull();
    expect(conditionsWords({ key_prefix: "team/", toString: "a" })).toBeNull();
    // A known condition with a value it does not take.
    expect(conditionsWords({ pinned: false, key_prefix: "team/" })).toBeNull();
    expect(conditionsWords({ tags_all: "a" })).toBeNull();
    expect(conditionsWords({ key_prefix: "" })).toBeNull();
    expect(conditionsWords({ pinned: true, updated_within_days: 0 })).toBeNull();
    // A served-to condition with a key this dashboard does not know, or without a number.
    expect(conditionsWords({ pinned: true, served_to: { readers: 3, within_days: 30, consumer: "cli" } })).toBeNull();
    expect(conditionsWords({ pinned: true, served_to: { readers: 3 } })).toBeNull();
    expect(conditionsWords({ pinned: true, served_to: 3 })).toBeNull();
    // A window, an agent or served-to alone selects nothing a rule may select.
    expect(conditionsWords({ served_to: { readers: 3, within_days: 30 } })).toBeNull();
    expect(conditionsWords({ agent: "planner", updated_within_days: 30 })).toBeNull();
    expect(conditionsWords({})).toBeNull();
  });
});

describe("ruleWords", () => {
  it("words a rule the server reads, and none it marks unreadable", () => {
    expect(ruleWords(rule())).toBe("key starts with runbooks/");
    // The server's mark wins over conditions this dashboard could word.
    expect(ruleWords(rule({ readable: false }))).toBeNull();
    expect(ruleWords(rule({ conditions: { key_prefix: "runbooks/", later: 1 } }))).toBeNull();
  });
});

describe("the rule form", () => {
  it("takes a name as the server does", () => {
    for (const ok of ["a", "runbooks", "team-runbooks_2", "9lives", "a".repeat(64)]) expect(ok).toMatch(RULE_ID);
    for (const bad of ["", "Runbooks", "-a", "_a", "a b", "a.b", "a".repeat(65)]) expect(bad).not.toMatch(RULE_ID);
  });

  it("sends only the conditions that are set", () => {
    expect(toConditions(EMPTY_FORM)).toEqual({});
    // A field that holds only spaces states no condition.
    expect(toConditions({ ...EMPTY_FORM, keyPrefix: "  ", agent: " ", days: " " })).toEqual({});
    // A key prefix and an agent go as the field holds them: a key is a free string, so a
    // space at either end is part of what the rule matches.
    expect(
      toConditions({
        type: "decision",
        keyPrefix: " team/ ",
        tagsAll: ["b", "a"],
        tagsAny: [],
        pinned: true,
        verified: false,
        days: "30",
        agent: " planner ",
        servedReaders: "",
        servedDays: "",
      }),
    ).toEqual({
      memory_type: "decision",
      key_prefix: " team/ ",
      tags_all: ["b", "a"],
      pinned: true,
      updated_within_days: 30,
      agent: " planner ",
    });
  });

  // Fails if one number alone is sent as a condition, or if a stored condition does not
  // come back to the two fields: a revise would save the rule without it.
  it("served_to goes to the body and comes back to the form", () => {
    const form = { ...EMPTY_FORM, pinned: true, servedReaders: " 3 ", servedDays: "30" };
    const body = toConditions(form);
    expect(body).toEqual({ pinned: true, served_to: { readers: 3, within_days: 30 } });
    expect(formOf(body)).toEqual({ ...form, servedReaders: "3" });
    expect(formOf({ pinned: true })).toEqual({ ...EMPTY_FORM, pinned: true });
    // One number alone states no condition; the dialog refuses the save.
    expect(toConditions({ ...EMPTY_FORM, pinned: true, servedReaders: "3" })).toEqual({ pinned: true });
    expect(toConditions({ ...EMPTY_FORM, pinned: true, servedDays: "30" })).toEqual({ pinned: true });
    expect(selects({ served_to: { readers: 3, within_days: 30 } })).toBe(false);
    expect(LIMITS).toMatchObject({ readers: 20, servedDays: 90 });
  });

  it("needs one selecting condition: a window or an agent alone is none", () => {
    expect(selects({})).toBe(false);
    expect(selects({ agent: "planner", updated_within_days: 30 })).toBe(false);
    for (const one of [
      { memory_type: "decision" },
      { key_prefix: "team/" },
      { tags_all: ["a"] },
      { tags_any: ["a"] },
      { pinned: true as const },
      { verified: true as const },
    ])
      expect(selects(one), JSON.stringify(one)).toBe(true);
  });

  it("reads a stored rule back into the form", () => {
    expect(toConditions(formOf(ALL))).toEqual(ALL);
    expect(formOf({ key_prefix: "team/" })).toEqual({ ...EMPTY_FORM, keyPrefix: "team/" });
    // A stored space at either end comes back as stored: without it the prefix would
    // match other keys.
    const spaced: CopyRuleConditions = { key_prefix: "release ", agent: " planner" };
    expect(toConditions(formOf(spaced))).toEqual(spaced);
    expect(sameConditions(toConditions(formOf(spaced)), spaced)).toBe(true);
  });

  it("calls two bodies the same when they select the same memories", () => {
    expect(sameConditions({ tags_all: ["b", "a", "a"], pinned: true }, { pinned: true, tags_all: ["a", "b"] })).toBe(
      true,
    );
    expect(sameConditions({ tags_all: ["a"] }, { tags_any: ["a"] })).toBe(false);
    expect(sameConditions({ key_prefix: "team/" }, { key_prefix: "team/", agent: "planner" })).toBe(false);
  });
});

// What a preview, a run and a past run say.

/** What the server answers for one memory, read from its source: the statuses of the wire
 *  model, the codes its `reason` documents for each, and every outcome the evaluation and
 *  the write build with a literal code. Null in a frontend-only checkout. */
async function serverOutcomes(): Promise<{ codes: Record<string, string[]>; fields: string[] } | null> {
  const models = await repositoryText("server", "memory/api/models_copy_rules.py");
  if (models === null) return null;
  const built = (
    await Promise.all(
      ["memory/domain/copy_outcome.py", "memory/app/copy_rules.py", "memory/app/copy_ops.py"].map((file) =>
        repositoryText("server", file),
      ),
    )
  ).join("\n");
  const quoted = (list: string | undefined) => [...(list ?? "").matchAll(/"(\w+)"/g)].map((m) => m[1]);
  const row = models.slice(models.indexOf("class CopyRuleRow"), models.indexOf("class MemoryCopyRuleRunInput"));
  const codes = new Map(quoted(/status: Literal\[([^\]]+)\]/.exec(row)?.[1]).map((s) => [s, new Set<string>()]));
  // A status the wire never lists (`already_copied`) holds no row to word.
  const add = (status: string, code: string) => codes.get(status)?.add(code);
  // The list the wire model documents: "`noop` (`pending`, …), `refused` (`collision`, …)".
  const documented = row.slice(row.indexOf("# Why the memory is"), row.indexOf("reason: str")).replace(/\n\s*#/g, "");
  for (const m of documented.matchAll(/`(\w+)` \(([^)]*)\)/g))
    for (const c of m[2].matchAll(/`(\w+)`/g)) add(m[1], c[1]);
  // The outcomes built with a literal code: `Outcome("refused", "collision", …)`,
  // `("noop", "pending")` and a listed row's `status="noop", reason="stopped_matching"`.
  for (const m of built.matchAll(/Outcome\(\s*"(\w+)",\s*"(\w+)"/g)) add(m[1], m[2]);
  for (const m of built.matchAll(/\("(\w+)", "(\w+)"\)/g)) add(m[1], m[2]);
  for (const m of built.matchAll(/status="(\w+)",\s*reason="(\w+)"/g)) add(m[1], m[2]);
  // A source a rule never copies is refused with its exclusion.
  for (const c of quoted(/Exclusion = Literal\[([^\]]+)\]/.exec(built)?.[1])) add("refused", c);
  return {
    codes: Object.fromEntries([...codes].map(([s, set]) => [s, [...set].sort()])),
    fields: [...models.matchAll(/^ {4}(\w+): /gm)].map((m) => m[1]),
  };
}

const answer = (over: Partial<CopyRuleRun> = {}): CopyRuleRun => ({
  rule_id: "runbooks",
  revision: 3,
  from_namespace: "ops",
  conditions_sha256: "c".repeat(64),
  matched: 0,
  would_apply: 0,
  noop: 0,
  refused: 0,
  already_copied: 0,
  truncated: false,
  reasons: {},
  rows: [],
  dry_run: true,
  applied: 0,
  failed: 0,
  pending: 0,
  ...over,
});

describe("outcomeWords", () => {
  // Fails when a status or code the server answers has no words here, when this table words
  // one the server does not answer, when an unknown one reads as a known one, or when a
  // sentence names an operation, a field or a code.
  it("words every status and code", async () => {
    const known = Object.fromEntries(
      Object.entries(OUTCOME_WORDS).map(([status, codes]) => [
        status,
        Object.keys(codes)
          .filter((c) => c !== "")
          .sort(),
      ]),
    );
    const server = await serverOutcomes();
    if (server !== null) {
      // A failed write carries the error's code, an open set: one sentence words them all.
      expect(server.codes.failed).toEqual([]);
      expect({ ...known, failed: [] }).toEqual(server.codes);
    }
    // A status with no code is worded with no code, and only so.
    expect(outcomeWords("would_apply", "")).toBe("Would be proposed");
    expect(outcomeWords("applied", "")).toBe("Proposed");
    expect(Object.keys(OUTCOME_WORDS.would_apply)).toEqual([""]);
    expect(Object.keys(OUTCOME_WORDS.applied)).toEqual([""]);
    expect(outcomeWords("failed", "overloaded")).toBe(FAILED_OUTCOME);
    expect(outcomeWords("failed", "")).toBe(FAILED_OUTCOME);
    // Each pair has words of its own.
    const sentences = Object.entries(OUTCOME_WORDS).flatMap(([status, codes]) =>
      Object.keys(codes).map((code) => outcomeWords(status, code)),
    );
    expect(sentences).not.toContain(UNKNOWN_OUTCOME);
    expect(new Set(sentences).size).toBe(sentences.length);
    // A code is read under its own status: the summary words a count by its code alone.
    expect(Object.keys(OUTCOME_WORDS.noop).filter((c) => Object.hasOwn(OUTCOME_WORDS.refused, c))).toEqual([]);
    // An unknown status or code never reads as a known one, least of all as proposed.
    for (const [status, code] of [
      ["refused", "later_code"],
      ["noop", "later_code"],
      ["noop", "collision"],
      ["refused", "pending"],
      ["refused", ""],
      ["noop", ""],
      ["would_apply", "pending"],
      ["applied", "collision"],
      ["later_status", ""],
      ["already_copied", ""],
      ["", ""],
      // Named as a property every object inherits.
      ["constructor", ""],
      ["refused", "toString"],
    ])
      expect(outcomeWords(status, code), `${status}/${code}`).toBe(UNKNOWN_OUTCOME);
    // No sentence names an operation, a field, or a status or code that is not a plain word.
    const { names } = await opNames();
    const codes = Object.entries(OUTCOME_WORDS).flatMap(([status, of]) => [status, ...Object.keys(of)]);
    const wire = [...codes, ...(server?.fields ?? [])].filter((w) => w.includes("_"));
    const banned = new RegExp(`(${[...names, ...wire, "noop"].map(escapeRegExp).join("|")})`);
    const said = [
      ...sentences,
      FAILED_OUTCOME,
      UNKNOWN_OUTCOME,
      TRUNCATED,
      ...Object.values(RUN_REFUSED),
      whoReads("team"),
      whoDecides("team"),
      proposeLabel(3),
      runSummary(answer({ dry_run: false, applied: 2, failed: 1, noop: 3, refused: 4, reasons: { deferred: 2 } })),
      ...previewSummary(
        answer({ would_apply: 2, already_copied: 1, noop: 4, refused: 2, pending: 23, reasons: { deferred: 3 } }),
        "team",
      ).lines,
      ...["owner", "paused", "cut", "none"].map(
        (which) =>
          runUnavailable(
            { owner: which === "owner" ? "pavel@example.com" : "olga@example.com", enabled: which !== "paused" },
            "olga@example.com",
            { truncated: which === "cut", would_apply: which === "none" ? 0 : 2 },
          ) ?? "",
      ),
    ];
    for (const sentence of said) {
      expect(sentence).not.toBe("");
      expect(sentence).not.toMatch(banned);
    }
  });
});

describe("what a preview and a run say", () => {
  it("counts what is held back apart from what waits for room", () => {
    expect(heldBack({ noop: 5, refused: 2, reasons: { deferred: 3, pending: 2, collision: 2 } })).toBe(4);
    expect(heldBack({ noop: 0, refused: 0, reasons: {} })).toBe(0);
    // A count that is not a whole number, or below zero, counts as none.
    expect(heldBack({ noop: Number.NaN, refused: -1, reasons: { deferred: "3" } })).toBe(0);
  });

  // Fails when a line renders at zero, a count is wrong, or a reason is dropped or said twice.
  it("says each count once and leaves a zero line out", () => {
    expect(previewSummary(answer(), "team")).toEqual({ lines: ["Nothing new to propose."], reasons: [] });
    const full = previewSummary(
      answer({
        matched: 1000,
        would_apply: 2,
        already_copied: 1,
        noop: 6,
        refused: 5,
        pending: 23,
        reasons: { deferred: 3, pending: 2, stopped_matching: 1, collision: 2, sensitive: 1, later_code: 1, newer: 1 },
      }),
      "team",
    );
    expect(full.lines).toEqual([
      "2 memories would be proposed to team's reviewers.",
      "1 is already in team.",
      "3 wait: a rule holds at most 25 undecided proposals and 23 are undecided now.",
      "8 are held back.",
    ]);
    // In the order the table words them; codes this dashboard does not know are one line.
    expect(full.reasons).toEqual([
      { words: "Already proposed and undecided", count: 2 },
      { words: "No longer selected. Its copy stays.", count: 1 },
      { words: "The key is used here by another memory", count: 2 },
      { words: "Marked highly sensitive", count: 1 },
      { words: UNKNOWN_OUTCOME, count: 2 },
    ]);
    const one = previewSummary(
      answer({ would_apply: 1, already_copied: 2, noop: 1, refused: 1, pending: 0, reasons: { deferred: 1, held: 1 } }),
      "team",
    );
    expect(one.lines).toEqual([
      "1 memory would be proposed to team's reviewers.",
      "2 are already in team.",
      "1 waits: a rule holds at most 25 undecided proposals.",
      "1 is held back.",
    ]);
  });

  it("says what a run wrote, what failed and what was held back", () => {
    expect(runSummary(answer({ dry_run: false, applied: 3, failed: 1, noop: 2, refused: 2 }))).toBe(
      "3 proposed. 1 could not be written. 4 were held back.",
    );
    expect(
      runSummary(answer({ dry_run: false, applied: 25, failed: 0, noop: 4, refused: 1, reasons: { deferred: 4 } })),
    ).toBe("25 proposed. 0 could not be written. 1 was held back. 4 wait for room among undecided proposals.");
  });

  // Fails when any case enables Run, or gives another reason than its own.
  it("Run is the owner's, on an enabled rule, with something to propose", () => {
    const mine = { owner: "olga@example.com", enabled: true };
    const some = { truncated: false, would_apply: 2 };
    expect(runUnavailable(mine, "olga@example.com", some)).toBeNull();
    expect(runUnavailable(mine, "pavel@example.com", some)).toBe("Only its owner, olga@example.com, runs this rule.");
    // A caller with no subject owns no rule, whatever the rule says of its owner.
    expect(runUnavailable(mine, "", some)).toBe("Only its owner, olga@example.com, runs this rule.");
    expect(runUnavailable({ ...mine, owner: "" }, "", some)).not.toBeNull();
    expect(runUnavailable({ ...mine, enabled: false }, "olga@example.com", some)).toBe("Enable the rule to run it.");
    expect(runUnavailable(mine, "olga@example.com", { ...some, truncated: true })).toBe("Narrow the rule first.");
    expect(runUnavailable(mine, "olga@example.com", { ...some, would_apply: 0 })).toBe("Nothing new to propose.");
    // An answer that does not say it is whole, or how many, enables nothing.
    const unsaid = {} as { truncated: boolean; would_apply: number };
    expect(runUnavailable(mine, "olga@example.com", unsaid)).toBe("Narrow the rule first.");
    expect(runUnavailable(mine, "olga@example.com", { truncated: false, would_apply: Number.NaN })).toBe(
      "Nothing new to propose.",
    );
    // The owner's reason comes first, then the rule's state.
    expect(runUnavailable({ owner: "olga@example.com", enabled: false }, "pavel@example.com", some)).toMatch(/owner/);
    expect(proposeLabel(1)).toBe("Propose 1 memory");
    expect(proposeLabel(12)).toBe("Propose 12 memories");
    expect(proposeLabel(0)).toBe("Propose memories");
  });

  it("says how many rows are listed when fewer than counted", () => {
    const rows = Array.from({ length: 2 }, () => ({}) as CopyRuleRun["rows"][number]);
    expect(shownOf(answer({ rows, would_apply: 1, noop: 1 }))).toBeNull();
    expect(shownOf(answer({ rows, would_apply: 1, noop: 3, refused: 1 }))).toBe("Showing the first 2 of 5.");
    // A run lists every memory it proposed, wherever it falls among the rest.
    expect(shownOf(answer({ rows, dry_run: false, applied: 1, failed: 1, noop: 3 }))).toBe(
      "Showing 2 of 5, every proposed memory among them.",
    );
  });

  // Fails when a refusal the dialog words itself is no longer told by the server's source:
  // the dialog would then show the server's words in its place.
  it("tells a refused run by the server's own words", async () => {
    const refused = (status: number, message: string, detail: Record<string, unknown> = {}) =>
      new ApiError({ status, code: "X", message, detail });
    expect(runRefusal(refused(409, "the rule is paused"))).toBe("changed");
    expect(runRefusal(refused(409, "the rule changed: preview revision 4 and run that"))).toBe("changed");
    expect(runRefusal(refused(422, "selects more than 1000 memories", { reason: RUN_TOO_WIDE }))).toBe("wide");
    expect(runRefusal(refused(503, `${RUN_BUSY}; retry shortly`))).toBe("busy");
    expect(runRefusal(refused(503, "the pool is busy"))).toBeNull();
    expect(runRefusal(refused(403, "only its owner runs a copy rule"))).toBeNull();
    expect(runRefusal(new Error("boom"))).toBeNull();
    const handlers = await repositoryText("server", "memory/app/copy_rules.py");
    const bounds = await repositoryText("server", "memory/domain/copy_rules.py");
    if (handlers === null || bounds === null) return; // a frontend-only checkout has no server tree
    expect(handlers).toContain(`OverloadedError("${RUN_BUSY}`);
    expect(handlers).toContain(`reason="${RUN_TOO_WIDE}"`);
    // The bounds the sentences state are the server's.
    expect(bounds).toMatch(new RegExp(`^MAX_CANDIDATES = ${RUN_BOUNDS.candidates}$`, "m"));
    expect(bounds).toMatch(new RegExp(`^MAX_PENDING = ${RUN_BOUNDS.pending}$`, "m"));
    expect(TRUNCATED).toContain("1,000");
  });
});

// What a rule's schedule and its last unattended run say.

/** The outcome and reason pairs an unattended run is recorded with, read from the server's
 *  source. Null in a frontend-only checkout. */
async function serverRunReasons(): Promise<[string, string][] | null> {
  const domain = await repositoryText("server", "memory/domain/copy_rules.py");
  if (domain === null) return null;
  const block = /^RUN_REASONS: [^\n]*= \{\n([\s\S]*?)^\}/m.exec(domain)?.[1];
  if (block === undefined) throw new Error("RUN_REASONS is not in server/memory/domain/copy_rules.py");
  // `"refused": ("owner_lost_access", …)`, each code under a comment that says what it means.
  return [...block.replace(/^\s*#.*$/gm, "").matchAll(/"(\w+)": \(([^)]*)\)/g)].flatMap((m) =>
    [...m[2].matchAll(/"(\w*)"/g)].map((code): [string, string] => [m[1], code[1]]),
  );
}

const UNKNOWN_RUN = (code: string) => `Stopped for a reason this dashboard does not know (${code}).`;

describe("runWords", () => {
  // Fails when the server's block is gone or lost an outcome, when a refused run's code
  // reads as one the dashboard does not know, or when a waiting or failed run says nothing.
  it("every reason code the server defines has a sentence", async () => {
    const pairs = await serverRunReasons();
    if (pairs !== null) {
      expect(new Set(pairs.map(([outcome]) => outcome))).toEqual(new Set(["ran", "waiting", "refused", "failed"]));
      expect(pairs.filter(([outcome]) => outcome === "refused").length).toBeGreaterThan(0);
      for (const [outcome, reason] of pairs) {
        const said = runWords(outcome, reason);
        if (outcome === "ran") expect(said, `${outcome}/${reason}`).toBeNull();
        else {
          expect(said, `${outcome}/${reason}`).not.toBeNull();
          expect(said, `${outcome}/${reason}`).not.toMatch(/does not know/);
        }
      }
    }
    // The sentences, each under its outcome and code.
    expect(runWords("ran", "")).toBeNull();
    const waiting = "Waiting: 25 proposals undecided. Decide some and the next run proposes more.";
    expect(runWords("waiting", "deferred")).toBe(waiting);
    // A viewer whose reason is withheld still reads why the run proposed nothing.
    expect(runWords("waiting", null)).toBe(waiting);
    expect(waiting).toContain(String(RUN_BOUNDS.pending));
    const stopped = {
      owner_lost_access: "Stopped: the owner no longer reads the source or writes here by a grant.",
      owner_revoked: "Stopped: the owner's sign-in was revoked or deactivated after they scheduled it.",
      restricted: "Stopped: a scheduled run never reads a restricted namespace.",
      rule_too_wide: "Stopped: the rule selects more than 1,000 memories. Narrow it.",
      usage_unavailable: "Stopped: read receipts are off, so the served-to condition cannot be checked.",
      conditions_unreadable: "Stopped: this server cannot read what the rule selects.",
    };
    for (const [reason, sentence] of Object.entries(stopped)) expect(runWords("refused", reason)).toBe(sentence);
    expect(runWords("failed", "standing_unverified")).toBe(
      "Failed: the owner's access could not be checked. It is tried again within the hour.",
    );
    expect(runWords("failed", "error")).toBe("Failed. It is tried again within the hour.");
    expect(runWords("failed", "usage_unavailable")).toBe("Failed. It is tried again within the hour.");
    // A reason the server withheld is never guessed from the outcome.
    const withheld = "Stopped. The reason is shown to the rule's owner and to readers of the source.";
    expect(runWords("refused", null)).toBe(withheld);
    expect(runWords("failed", null)).toBe(withheld);
    expect(runWords("refused", undefined)).toBe(withheld);
  });

  // Fails when a later build's code reads as a known one, or is hidden.
  it("a code the dashboard does not know is said with the code", () => {
    expect(runWords("refused", "later_code")).toBe(UNKNOWN_RUN("later_code"));
    expect(runWords("later_outcome", "deferred")).toBe(UNKNOWN_RUN("later_outcome"));
    expect(runWords("later_outcome", null)).toBe(UNKNOWN_RUN("later_outcome"));
    expect(runWords("refused", "")).toBe(UNKNOWN_RUN("refused"));
    // A code of another outcome is not this one's.
    expect(runWords("refused", "standing_unverified")).toBe(UNKNOWN_RUN("standing_unverified"));
    // Named as a property every object inherits.
    expect(runWords("refused", "toString")).toBe(UNKNOWN_RUN("toString"));
    expect(runWords("constructor", "")).toBe(UNKNOWN_RUN("constructor"));
    // A failed run is tried again whatever its code.
    expect(runWords("failed", "later_code")).toBe("Failed. It is tried again within the hour.");
    expect(runWords("failed", "toString")).toBe("Failed. It is tried again within the hour.");
  });

  // Fails when a sentence about a schedule or a run names an operation, a field of the wire
  // models or a reason code.
  it("no run sentence holds a server field name", async () => {
    const pairs = (await serverRunReasons()) ?? [];
    const server = await serverOutcomes();
    const { names } = await opNames();
    const wire = [...pairs.flat(), ...(server?.fields ?? [])].filter((w) => w.includes("_"));
    if (server !== null) expect(wire).toEqual(expect.arrayContaining(["schedule_hours", "next_due", "rule_too_wide"]));
    const banned = new RegExp(`(${[...names, ...wire].map(escapeRegExp).join("|")})`);
    const said = [
      ...pairs.map(([outcome, reason]) => runWords(outcome, reason)).filter((s) => s !== null),
      runWords("refused", null),
      runWords("failed", "error"),
      ...[24, 1, 6, 72, 0].flatMap((hours) =>
        [true, false].map((enabled) =>
          scheduleWords({ enabled, schedule: hours ? { ...SCHEDULE, every_hours: hours } : null }),
        ),
      ),
      lastRunCounts({ applied: 3, failed: 2 }),
      undecidedWords({ pending: 4 }),
      scheduleUnavailable({ truncated: true }),
      scheduleUnavailable({ truncated: null }),
      SCHEDULE_ON,
      SCHEDULE_LABEL,
      SCHEDULE_EVERY,
      SCHEDULE_UNIT_NAME,
      SCHEDULE_RANGE,
      ...SCHEDULE_UNITS,
      SCHEDULE_HINT,
      SCHEDULE_NEEDS_ENABLED,
      SCHEDULE_IGNORED,
      RUNS_OFF,
      REVISE_ENDS_SCHEDULE,
      ...["manual", "schedule", "request"].map((trigger) => pastKind({ run: true, trigger })),
    ];
    for (const sentence of said) {
      expect(sentence).not.toBe("");
      expect(sentence).not.toMatch(banned);
    }
  });
});

const SCHEDULE = { every_hours: 24, revision: 3, consented_at: "2026-03-05T10:00:00", live: true };

describe("a rule's schedule in words", () => {
  // Fails when an interval reads as daily, a whole number of days in hours, a paused rule as
  // running, or a rule a server answered without a schedule as scheduled.
  it("says daily, days, hours, paused and not scheduled", () => {
    const every = (hours: number) => scheduleWords({ enabled: true, schedule: { ...SCHEDULE, every_hours: hours } });
    expect(scheduleWords({ enabled: true, schedule: SCHEDULE })).toBe("Runs daily");
    expect(every(6)).toBe("Runs every 6 hours");
    expect(every(72)).toBe("Runs every 3 days");
    expect(every(100)).toBe("Runs every 100 hours");
    expect(every(48)).toBe("Runs every 2 days");
    expect(every(720)).toBe("Runs every 30 days");
    expect(every(1)).toBe("Runs every hour");
    expect(scheduleWords({ enabled: false, schedule: { ...SCHEDULE, live: false } })).toBe("Runs daily; paused");
    expect(scheduleWords({ enabled: false, schedule: { ...SCHEDULE, every_hours: 6, live: false } })).toBe(
      "Runs every 6 hours; paused",
    );
    for (const schedule of [null, undefined, { ...SCHEDULE, every_hours: 0 }]) {
      expect(scheduleWords({ enabled: true, schedule })).toBe("Not scheduled");
      expect(scheduleWords({ enabled: false, schedule })).toBe("Not scheduled");
      expect(scheduled({ schedule })).toBe(false);
    }
    expect(scheduled({ schedule: SCHEDULE })).toBe(true);
  });

  // Fails when the form sends another interval than the one typed, clamps a value out of
  // range into it, reads a fraction or a sign as a number, or sends an interval with the
  // schedule off.
  it("the schedule form sends hours, zero when off and nothing out of range", () => {
    const sent = (every: string, unit: ScheduleForm["unit"], on = true) => scheduleHours({ on, every, unit });
    expect(scheduleHours(DAILY_FORM)).toBe(24);
    expect(sent("6", "hours")).toBe(6);
    expect(sent("3", "days")).toBe(72);
    expect(sent("30", "days")).toBe(720);
    expect(sent("720", "hours")).toBe(720);
    expect(sent(" 6 ", "hours")).toBe(6);
    const unread: Array<[string, ScheduleForm["unit"]]> = [
      ["31", "days"],
      ["721", "hours"],
      ["0", "hours"],
      ["0", "days"],
      ["", "days"],
      ["1.5", "days"],
      ["-1", "hours"],
    ];
    for (const [every, unit] of unread) {
      expect(sent(every, unit), `${every} ${unit}`).toBeNull();
      expect(sent(every, unit, false), `${every} ${unit}, off`).toBe(0);
    }
    expect(scheduleHours({ ...DAILY_FORM, on: false })).toBe(0);
  });

  // Fails when the page's upper bound and the server's part, so the form refuses an interval
  // the server stores or sends one it refuses.
  it("the interval's bound is the server's", async () => {
    expect(SCHEDULE_RANGE).toBe("Enter 1 hour to 30 days.");
    const models = await repositoryText("server", "memory/api/models_copy_rules.py");
    if (models === null) return; // a frontend-only checkout has no server tree
    expect(models).toContain(`schedule_hours: int | None = Field(default=None, ge=0, le=${SCHEDULE_MAX_HOURS})`);
  });

  // Fails when a write that failed is left out of the line, or a zero is printed for it.
  it("says what the last run proposed and what is undecided", () => {
    expect(lastRunCounts({ applied: 3, failed: 0 })).toBe("proposed 3");
    expect(lastRunCounts({ applied: 1234, failed: 2 })).toBe("proposed 1,234, 2 could not be written");
    expect(lastRunCounts({ applied: 0, failed: 0 })).toBe("proposed 0");
    expect(undecidedWords({ pending: 25 })).toBe("Undecided: 25");
  });

  // Fails when a rule that selects more than a run covers, or an answer that does not say
  // it is whole, can be scheduled; or when a preview with nothing new cannot.
  it("a schedule needs a whole preview and not something to propose", () => {
    expect(scheduleUnavailable({ truncated: false })).toBeNull();
    expect(scheduleUnavailable({ truncated: true })).toBe("Narrow the rule first.");
    expect(scheduleUnavailable({ truncated: null })).toBe("Source counts withheld.");
  });
});

describe("pastRun", () => {
  const subject = {
    rule_id: "runbooks",
    revision: 3,
    conditions_sha256: "c".repeat(64),
    from_namespace: "ops",
    dry_run: true,
    matched: 9,
    would_apply: 4,
    applied: 0,
    failed: 0,
    noop: 3,
    refused: 2,
    already_copied: 0,
    pending: 1,
    truncated: false,
    reasons: { deferred: 1, pending: 2, collision: 2 },
  };
  // A record that carries its source counts, and names neither what started it nor on
  // whose authority it ran.
  const whole = { withheld: false, trigger: null, authorizedBy: null };
  // The same record as a reader without the rule's source namespace gets it.
  const scoped = {
    rule_id: "runbooks",
    revision: 3,
    conditions_sha256: "c".repeat(64),
    from_namespace: "ops",
    dry_run: true,
    applied: 0,
    failed: 0,
    pending: 1,
    source_counts: "withheld",
  };

  it("reads a preview's and a run's record", () => {
    expect(pastRun(subject)).toEqual({
      rule: "runbooks",
      revision: 3,
      run: false,
      proposed: 4,
      held: 4,
      failed: 0,
      ...whole,
    });
    // A preview proposed nothing: its count says what a run would have.
    const preview = { rule: "runbooks", revision: 3, run: false, proposed: 1234, held: 0, failed: 0, ...whole };
    expect([pastKind(preview), pastProposed(preview)]).toEqual(["Preview", "1,234 would be"]);
    expect([pastKind({ ...preview, run: true }), pastProposed({ ...preview, run: true })]).toEqual(["Run", "1,234"]);
    expect(noPastRuns(90)).toBe("No previews or runs in the last 90 days.");
    expect(pastRun({ ...subject, dry_run: false, would_apply: 0, applied: 4, failed: 1, applied_rows: [] })).toEqual({
      rule: "runbooks",
      revision: 3,
      run: true,
      proposed: 4,
      held: 4,
      failed: 1,
      ...whole,
    });
  });

  // Fails when a record that does not say it wrote is listed as a run, or an unreadable
  // subject as a row of zeros.
  it("calls only a record that says it wrote a run, and reads none it cannot", () => {
    // A record of a server that only previewed says nothing of writing.
    const { dry_run: _, applied: __, failed: ___, pending: ____, ...older } = subject;
    expect(pastRun(older)).toEqual({
      rule: "runbooks",
      revision: 3,
      run: false,
      proposed: 4,
      held: 4,
      failed: 0,
      ...whole,
    });
    expect(pastRun({ ...subject, dry_run: "false" })?.run).toBe(false);
    expect(pastRun({})).toBeNull();
    expect(pastRun({ ...subject, rule_id: 7 })).toBeNull();
    expect(pastRun({ ...subject, revision: "3" })).toBeNull();
    expect(pastRun({ ...subject, refused: null })).toBeNull();
    // A run whose record does not say how many it proposed.
    expect(pastRun({ ...subject, dry_run: false, applied: undefined })).toBeNull();
  });

  // Fails when a record without its source counts is dropped as unreadable, or a run's
  // proposals, which were written into this namespace, are withheld with them.
  it("a run whose source counts are withheld still shows its rule, revision and proposed count", () => {
    const run = pastRun({ ...scoped, dry_run: false, applied: 4, failed: 1, applied_rows: [] });
    expect(run).toEqual({
      rule: "runbooks",
      revision: 3,
      run: true,
      proposed: 4,
      held: null,
      failed: 1,
      withheld: true,
      trigger: null,
      authorizedBy: null,
    });
    expect(run && [pastKind(run), pastProposed(run)]).toEqual(["Run", "4"]);
    // A run whose record does not say how many it proposed, and one that names no rule.
    expect(pastRun({ ...scoped, dry_run: false, applied: undefined })).toBeNull();
    expect(pastRun({ source_counts: "withheld" })).toBeNull();
    // Another value of the mark is no mark: the record is read whole, and lacks its counts.
    expect(pastRun({ ...scoped, source_counts: "served" })).toBeNull();
  });

  // Fails when a withheld count reads as zero.
  it("a withheld preview reads withheld for what it would propose and what it held back", () => {
    const preview = pastRun(scoped);
    expect(preview).toEqual({
      rule: "runbooks",
      revision: 3,
      run: false,
      proposed: null,
      held: null,
      failed: 0,
      withheld: true,
      trigger: null,
      authorizedBy: null,
    });
    expect(WITHHELD).toBe("withheld");
    expect(preview && [pastKind(preview), pastProposed(preview)]).toEqual(["Preview", "withheld"]);
    // A count the server left in by mistake is not read: the mark decides.
    expect(pastRun({ ...scoped, would_apply: 4, noop: 3, refused: 2 })).toEqual(preview);
  });

  // Fails when a scheduled or a requested run reads as the owner's own, when a record that
  // names no trigger reads as anything but a run, when the authorizer is lost with the
  // source counts, or when By names the account that asked as the authority.
  it("reads what started a run and on whose authority it ran", () => {
    const ran = { ...subject, dry_run: false, would_apply: 0, applied: 2 };
    const olga = "olga@example.com";
    const kinds = (trigger: unknown) => {
      const past = pastRun({ ...ran, trigger, authorized_by: olga });
      return past && [past.trigger, past.authorizedBy, pastKind(past)];
    };
    expect(kinds("manual")).toEqual(["manual", olga, "Run"]);
    expect(kinds("schedule")).toEqual(["schedule", olga, "Scheduled"]);
    expect(kinds("request")).toEqual(["request", olga, "Requested"]);
    expect(kinds(undefined)).toEqual([null, olga, "Run"]);
    expect(kinds(7)).toEqual([null, olga, "Run"]);
    // A preview is a preview whatever its record names.
    const preview = pastRun({ ...subject, trigger: "schedule" });
    expect(preview && pastKind(preview)).toBe("Preview");
    // The record of a run keeps both where the source's counts are withheld.
    expect(pastRun({ ...scoped, dry_run: false, applied: 2, trigger: "request", authorized_by: olga })).toMatchObject({
      withheld: true,
      trigger: "request",
      authorizedBy: olga,
    });
    expect(pastRun({ ...ran, authorized_by: "" })?.authorizedBy).toBeNull();

    const by = (trigger: string | null, authorizedBy: string | null, actor: string) =>
      pastBy(
        { ...whole, rule: "runbooks", revision: 3, run: true, proposed: 2, held: 0, failed: 0, trigger, authorizedBy },
        actor,
      );
    // The authorizer when the record holds one, else who made the call.
    expect(by("manual", olga, olga)).toEqual({ authorizer: olga, requester: null });
    expect(by(null, null, olga)).toEqual({ authorizer: olga, requester: null });
    expect(by("schedule", olga, "loom-worker")).toEqual({ authorizer: olga, requester: null });
    // A requested run names who asked beside the owner it ran for.
    expect(by("request", olga, "svc-sync")).toEqual({ authorizer: olga, requester: "svc-sync" });
    // A record this dashboard cannot read names who made the call.
    expect(pastBy(null, olga)).toEqual({ authorizer: olga, requester: null });
  });
});
