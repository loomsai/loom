import { describe, expect, it } from "vitest";
import { repositoryText } from "../test/opNames";
import { legPhrase, legWords } from "./coverageWords";

// The dashboard's port of the coverage words (server/core/read_envelope.py), checked
// against the phrases the server's leg_phrase gives for every leg, state and reason.

type Fixture = { cases: { leg: string; state: string | null; reason: string | null; phrase: string }[] };
// null in a frontend-only checkout, which has no tests tree.
const text = await repositoryText("tests/fixtures", "coverage_phrases.json");
const fixture = text === null ? null : (JSON.parse(text) as Fixture);

describe("coverageWords", () => {
  // Fails if legWords or legPhrase drifted from the server's leg_words or leg_phrase.
  it("words every fixture case as the server does", () => {
    if (fixture === null) return;
    for (const { leg, state, reason, phrase } of fixture.cases) {
      expect(legPhrase(leg, state, reason), JSON.stringify({ leg, state, reason })).toBe(phrase);
    }
  });

  it("reads a live leg by its name and an unlisted leg as itself", () => {
    expect(legWords("live:x")).toBe("live source x");
    expect(legWords("constructor")).toBe("constructor");
    expect(legPhrase("knowledge", "skipped", "toString")).toBe("documents (skipped)");
  });
});
