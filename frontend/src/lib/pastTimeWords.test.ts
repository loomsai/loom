import { describe, expect, it } from "vitest";
import { absoluteTime } from "./format";
import {
  amendedToast,
  holdsLine,
  newestShown,
  redactedToast,
  redactionLine,
  versionCount,
  versionLabel,
  versionPhrase,
} from "./pastTimeWords";

// The words of the History section. Times are computed with `absoluteTime`, never typed:
// the runner's zone is not pinned.

const FROM = "2030-01-05T00:00:00Z";
const TO = "2030-01-15T00:00:00Z";

describe("the History section's words", () => {
  it("the count sentence says when the list is cut", () => {
    expect(newestShown(20)).toBe("Showing the newest 20 versions");
    expect(newestShown(1)).toBe("Showing the newest version");
    // The header's count is a total: it has other words.
    expect(versionCount(25)).toBe("25 versions");
  });

  it("a version is labelled Current or by its recorded time, falling back to the key's first write", () => {
    const row = { written_at: "2030-01-02T10:00:00Z", created_at: "2030-01-01T09:00:00Z" };
    expect(versionLabel(row, true)).toBe("Current");
    expect(versionLabel(row, false)).toBe(absoluteTime(row.written_at));
    expect(versionLabel(row, false)).not.toBe(absoluteTime(row.created_at));
    expect(versionLabel({ created_at: row.created_at }, false)).toBe(absoluteTime(row.created_at));
    expect(versionLabel({ written_at: null, created_at: row.created_at }, false)).toBe(absoluteTime(row.created_at));
    expect(versionPhrase(versionLabel(row, false))).toBe(`the version of ${absoluteTime(row.written_at)}`);
    expect(versionPhrase(versionLabel(row, true))).toBe("the current version");
  });

  it("the period line words each basis and each shape", () => {
    expect(holdsLine({ valid_from: FROM, valid_basis: "stated", valid_to: TO })).toBe(
      `Holds from ${absoluteTime(FROM)} (date stated) to ${absoluteTime(TO)}`,
    );
    expect(holdsLine({ valid_from: FROM, valid_basis: "anchor", valid_to: TO })).toBe(
      `Holds from ${absoluteTime(FROM)} (the event date it carries) to ${absoluteTime(TO)}`,
    );
    expect(holdsLine({ valid_from: FROM, valid_basis: "first_write", valid_to: null })).toBe(
      `Holds from ${absoluteTime(FROM)} (counted from its first write)`,
    );
    expect(holdsLine({ valid_from: null, valid_basis: "stated", valid_to: TO })).toBe(
      `Holds from an unknown time to ${absoluteTime(TO)}`,
    );
    expect(holdsLine({ valid_from: null, valid_to: null })).toBeNull();
    expect(holdsLine({})).toBeNull();
    // A basis this build does not word is left out, never drawn raw.
    expect(holdsLine({ valid_from: FROM, valid_basis: "inferred", valid_to: TO })).toBe(
      `Holds from ${absoluteTime(FROM)} to ${absoluteTime(TO)}`,
    );
  });

  it("a redaction reason is shown without the actor stored after it", () => {
    expect(redactionLine("card number|")).toBe("Redacted: card number");
    expect(redactionLine("card number|human:ana")).toBe("Redacted: card number");
    // Only what follows the last bar is the actor.
    expect(redactionLine("a|b|human:ana")).toBe("Redacted: a|b");
    expect(redactionLine("pii")).toBe("Redacted: pii");
    expect(redactionLine("|")).toBeNull();
    expect(redactionLine("")).toBeNull();
    expect(redactionLine(null)).toBeNull();
    expect(redactionLine(undefined)).toBeNull();
    expect(redactionLine("expired:anonymize")).toBe("Redacted: removed when the memory expired");
    expect(redactionLine("expired:anonymize|retention policy")).toBe(
      "Redacted: removed when the memory expired (retention policy)",
    );
  });

  it("the redaction toast names only the counts above zero, each singular for one", () => {
    const phrase = "the version of then";
    expect(redactedToast(phrase, {})).toBe("Redacted the version of then.");
    expect(redactedToast(phrase, { records_deleted: 0, cache_rows_deleted: 0, precedent_rows_deleted: 0 })).toBe(
      "Redacted the version of then.",
    );
    expect(redactedToast(phrase, { records_deleted: 2, cache_rows_deleted: 0, precedent_rows_deleted: 1 })).toBe(
      "Redacted the version of then. Also removed: 2 decision records, 1 precedent.",
    );
    expect(redactedToast(phrase, { records_deleted: 1, cache_rows_deleted: 1, precedent_rows_deleted: 3 })).toBe(
      "Redacted the version of then. Also removed: 1 decision record, 1 cached answer, 3 precedents.",
    );
    expect(redactedToast(phrase, { cache_rows_deleted: 4 })).toBe(
      "Redacted the version of then. Also removed: 4 cached answers.",
    );
  });

  it("the amend toast says where the current value starts only when it states a start", () => {
    expect(amendedToast(TO)).toBe(`Amended. The current value now holds from ${absoluteTime(TO)}.`);
    expect(amendedToast(null)).toBe("Amended.");
  });
});
