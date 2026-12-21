import { afterEach, describe, expect, it } from "vitest";
import { D2_SCENARIO, D_KEY, decisionPart, hiddenPart } from "../components/docs/fixtures";
import {
  decisionConfirm,
  decisionKindWords,
  decisionParts,
  forgetDecisionVersions,
  rememberDecisionVersion,
} from "./decisionParts";

const words = (over: Parameters<typeof decisionPart>[0]) =>
  decisionKindWords(decisionPart(over).decision ?? { readable: false });

describe("decisionKindWords", () => {
  it("words each kind of change", () => {
    expect(words({})).toBe(`· superseded by ${D2_SCENARIO}`);
    expect(words({ successor: "", successor_scenario: "a decision you cannot read" })).toBe(
      "· superseded by a decision you cannot read",
    );
    expect(words({ successor: "", successor_scenario: "" })).toBe("· superseded");
    expect(words({ change_kind: "revised" })).toBe("· revised");
    expect(words({ change_kind: "outcome_recorded", worked: true })).toBe("· outcome recorded: it worked");
    expect(words({ change_kind: "outcome_recorded", worked: false })).toBe("· outcome recorded: it did not work");
    expect(words({ change_kind: "outcome_recorded", worked: null })).toBe("· outcome recorded");
    expect(words({ change_kind: "retired" })).toBe("· withdrawn");
    expect(words({ change_kind: "expired" })).toBe("· expired");
  });

  it("cuts the successor's scenario only when asked", () => {
    const long = "Exponential backoff for part retries with jitter and a cap";
    const d = decisionPart({ successor_scenario: long }).decision ?? { readable: false };
    expect(decisionKindWords(d, 40)).toBe("· superseded by Exponential backoff for part retries wi…");
    expect(decisionKindWords(d)).toBe(`· superseded by ${long}`);
  });
});

describe("decisionParts", () => {
  it("splits the parts by what the reader may see, in served order", () => {
    const readable = decisionPart();
    const unreadable = hiddenPart(1);
    const unread = hiddenPart(2, true);
    expect(decisionParts([unread, readable, unreadable])).toEqual({
      readable: [readable],
      unreadable: [unreadable],
      unread: [unread],
    });
  });
});

describe("decisionConfirm", () => {
  afterEach(forgetDecisionVersions);

  it("offers Still accurate on a readable part, never on parts the reader may not read", () => {
    expect(decisionConfirm([decisionPart(), hiddenPart(1), hiddenPart(2, true)], "acme")).toBe("offer");
    expect(decisionConfirm([hiddenPart(1), hiddenPart(2, true)], "acme")).toBe("unread");
    expect(decisionConfirm([hiddenPart(2, true)], "acme")).toBe("unread");
    expect(decisionConfirm([hiddenPart(1)], "acme")).toBe("none");
  });

  it("says Loom is still updating a part behind the version a 409 named, for that decision only", () => {
    rememberDecisionVersion("acme", "code-shop", D_KEY, 5);
    const other = decisionPart({ key: "decision:0000000000000001", version_now: 2 });
    expect(decisionConfirm([decisionPart({ version_now: 4 })], "acme")).toBe("updating");
    expect(decisionConfirm([other, decisionPart({ version_now: 4 })], "acme")).toBe("updating");
    expect(decisionConfirm([decisionPart({ version_now: 5 })], "acme")).toBe("offer");
    expect(decisionConfirm([decisionPart({ version_now: 6 })], "acme")).toBe("offer");
    expect(decisionConfirm([decisionPart({ version_now: 4 })], "globex")).toBe("offer");
    expect(decisionConfirm([decisionPart({ version_now: 4, namespace: "team-arch" })], "acme")).toBe("offer");
  });

  it("keeps the highest version a 409 named", () => {
    rememberDecisionVersion("acme", "code-shop", D_KEY, 5);
    rememberDecisionVersion("acme", "code-shop", D_KEY, 3);
    expect(decisionConfirm([decisionPart({ version_now: 4 })], "acme")).toBe("updating");
  });
});
