import { describe, expect, it } from "vitest";
import { repositoryText } from "../test/opNames";
import {
  checksSummary,
  headNotInMirror,
  mappedLines,
  markedCaughtUp,
  NOT_INDEXED,
  nothingSince,
  notInHistory,
  PR_HISTORY_OFF,
  prNumberOf,
  REMEMBER_WORDS,
  rememberWords,
  sinceHeader,
  stepRoleWords,
  truncationLead,
  WHY_CAUSE_WORDS,
  WHY_FALLBACK,
  whyCauseLines,
} from "./codeWords";

// A day of this year reads without its year ("Dec 3"), as utcDay writes it.
const year = new Date().getUTCFullYear();
const DEC_3 = `${year}-12-03 10:00:00`;
const NOV_13 = `${year}-11-13 00:00:00`;

describe("the Catch up header", () => {
  const folder = { kind: "prefix", value: "server/tasks/" } as const;
  it("names the start the server resolved and what was read", () => {
    expect(sinceHeader("receipt", DEC_3, "", folder, "on")).toBe(
      "Since Dec 3 (your last catch-up), folder server/tasks/",
    );
    expect(sinceHeader("default", NOV_13, "", folder, "on")).toBe(
      "Since Nov 13, the last 30 days (no catch-up of yours here in the last 190 days), folder server/tasks/",
    );
    expect(sinceHeader("default", NOV_13, "", folder, "off")).toBe(
      "Since Nov 13, the last 30 days (catch-up positions are not saved on this deployment), folder server/tasks/",
    );
    expect(sinceHeader("date", `${year}-12-01 00:00:00`, "", { kind: "path", value: "billing/models.py" }, "on")).toBe(
      "Since Dec 1, file billing/models.py",
    );
    expect(
      sinceHeader("commit", `${year}-12-02 08:00:00`, "4f2a9c1e0b", { kind: "symbol", value: "billing.Invoice" }, "on"),
    ).toBe("Since commit 4f2a9c1 (Dec 2), symbol billing.Invoice");
  });

  it("says what an empty list, a cut list and a mark mean", () => {
    expect(nothingSince("Dec 3")).toBe("Nothing merged here since Dec 3");
    expect(truncationLead(200, 843)).toBe(
      "Showing the oldest 200 PRs. Mark as caught up to continue after PR #843, or",
    );
    expect(markedCaughtUp(843)).toBe("Marked as caught up to PR #843");
  });
});

describe("why Mark as caught up kept no position", () => {
  it("words every cause the server sends, and any other one, never with an empty toast", () => {
    for (const [cause, text] of Object.entries(REMEMBER_WORDS)) expect(rememberWords(cause)).toBe(text);
    expect(rememberWords("receipts_off")).toBe(
      "Your catch-up position can't be saved: read receipts are off on this deployment.",
    );
    expect(rememberWords("a later cause")).toBe("Your catch-up position wasn't saved.");
    expect(rememberWords("")).toBe("Your catch-up position wasn't saved.");
  });
});

describe("the review brief's sentences", () => {
  it("names the PR it cannot show and why", () => {
    expect(notInHistory(851)).toBe("PR #851 is not in this repository's PR history.");
    expect(headNotInMirror(851)).toBe(
      "PR #851's latest commit is not in Loom's copy of the repository yet; try again after the next sync.",
    );
  });

  it("says what a step is in the walk", () => {
    expect(stepRoleWords({ role: "entry", called_by: [] })).toEqual({ lead: "Entry point", name: "", rest: "" });
    expect(stepRoleWords({ role: "test", called_by: [] })).toEqual({ lead: "Test", name: "", rest: "" });
    expect(stepRoleWords({ role: "callee", called_by: ["a.f"] })).toEqual({
      lead: "Called from ",
      name: "a.f",
      rest: "",
    });
    expect(stepRoleWords({ role: "callee", called_by: ["a.f", "a.g", "a.h"] })).toEqual({
      lead: "Called from ",
      name: "a.f",
      rest: " and 2 more",
    });
    // Depth first can come back to a sibling: "the step above" could be false.
    expect(stepRoleWords({ role: "callee", called_by: [] })).toEqual({
      lead: "Called by an earlier step",
      name: "",
      rest: "",
    });
  });

  it("counts checks and lines", () => {
    expect(checksSummary({ passed: 2, failed: 1 })).toBe("2 checks passed, 1 failed");
    expect(checksSummary({ passed: 1, failed: 0 })).toBe("1 check passed");
    expect(checksSummary({ passed: 0, failed: 2 })).toBe("2 checks failed");
    expect(checksSummary({ passed: 0, failed: 0 })).toBe("");
    expect(mappedLines(40, 60)).toBe("Lines 40–60 at the indexed commit");
    expect(mappedLines(40, 40)).toBe("Line 40 at the indexed commit");
  });
});

describe("an unknown why", () => {
  it("says each cause it has words for, and the fallback once for any without", () => {
    expect(whyCauseLines(["range_past_end"])).toEqual([WHY_CAUSE_WORDS.range_past_end]);
    expect(whyCauseLines(["blame_failed"])).toEqual([WHY_FALLBACK]);
    expect(whyCauseLines(["blame_failed", "ledger_failed", "no_ledger"])).toEqual([
      WHY_CAUSE_WORDS.no_ledger,
      WHY_FALLBACK,
    ]);
    // An unknown verdict with no cause is never an empty panel.
    expect(whyCauseLines([])).toEqual([WHY_FALLBACK]);
  });

  it("uses the words the CLI prints", async () => {
    const text = await repositoryText("tests", "fixtures/code_words.json");
    if (text === null) return; // a frontend-only checkout has no tests tree
    const fixture = JSON.parse(text) as {
      why_cause: Record<string, string>;
      fallback: string;
      pr_history_off: string;
      repo_not_indexed: string;
    };
    expect(PR_HISTORY_OFF).toBe(fixture.pr_history_off);
    expect(NOT_INDEXED).toBe(fixture.repo_not_indexed);
    for (const [cause, words] of Object.entries(fixture.why_cause)) expect(WHY_CAUSE_WORDS[cause]).toBe(words);
    expect(WHY_CAUSE_WORDS.pr_history_off).toBe(fixture.pr_history_off);
    expect(WHY_CAUSE_WORDS.repo_not_indexed).toBe(fixture.repo_not_indexed);
    // The dashboard says the fallback without the cause in brackets.
    expect(WHY_FALLBACK).toBe(fixture.fallback.replace(" ({cause})", ""));
    expect(Object.keys(WHY_CAUSE_WORDS).sort()).toEqual(
      [...Object.keys(fixture.why_cause), "pr_history_off", "repo_not_indexed"].sort(),
    );
  });
});

describe("a PR number", () => {
  it("is a whole number above 0, else none", () => {
    expect(prNumberOf("830")).toBe(830);
    expect(prNumberOf(" 12 ")).toBe(12);
    for (const t of ["", "0", "-3", "1.5", "abc", "#12", "99999999999999999999"]) expect(prNumberOf(t)).toBe(0);
  });
});
