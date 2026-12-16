// What a label, a lock or a lowered confidence of the ticked rows sends, and what its
// Preview still needs, read from the form as it was typed. Nothing is rendered.
import { describe, expect, it } from "vitest";
import { CHANGE_START, changeBlock, changeMissing, tagsOf } from "./ApplyChangeFields";

const TAGGED = { ...CHANGE_START, tags: "q3, stale" };

describe("the fields of a reviewed bulk change", () => {
  // Fails when a tag keeps its spaces, a blank or a repeat is sent, or the order moves.
  it("tags are trimmed, without blanks or repeats, in the order typed", () => {
    expect(tagsOf(" q3, stale ,q3,, ")).toEqual(["q3", "stale"]);
  });

  // Fails when a block carries another action's field, a lock without a duration names
  // one, a lowering is sent as a positive delta, or a delete or an expiry gets a block.
  it("each change states its block", () => {
    const tags = ["q3", "stale"];
    expect(changeBlock("label", TAGGED)).toStrictEqual({ label: { tags, mode: "add" } });
    expect(changeBlock("label", { ...TAGGED, labelMode: "replace" })).toStrictEqual({
      label: { tags, mode: "replace" },
    });
    expect(changeBlock("label", { ...TAGGED, labelMode: "remove" })).toStrictEqual({ label: { tags, mode: "remove" } });

    // A duration kept from an earlier choice of For is not sent with Until unlocked.
    expect(changeBlock("lock", { ...CHANGE_START, lockTtl: 3600 })).toStrictEqual({ lock: { mode: "read_only" } });
    expect(
      changeBlock("lock", { ...CHANGE_START, lockMode: "no_delete", lockLasts: "for", lockTtl: 604_800 }),
    ).toStrictEqual({ lock: { mode: "no_delete", ttl_seconds: 604_800 } });

    expect(changeBlock("demote", CHANGE_START)).toStrictEqual({ demote: { confidence_factor: 0.5, floor: 0.05 } });
    expect(changeBlock("demote", { ...CHANGE_START, demoteBy: "delta", delta: "0.2", floor: "0.1" })).toStrictEqual({
      demote: { confidence_delta: -0.2, floor: 0.1 },
    });

    expect(changeBlock("delete", TAGGED)).toStrictEqual({});
    expect(changeBlock("expire", TAGGED)).toStrictEqual({});
  });

  // Fails when Preview sends a label with no tag or more than the op takes, or a lowering
  // whose amount or floor the op refuses.
  it("says what Preview still needs", () => {
    expect(changeMissing("label", CHANGE_START)).toBe("Enter at least one tag.");
    expect(changeMissing("label", { ...CHANGE_START, tags: " , ," })).toBe("Enter at least one tag.");
    const many = Array.from({ length: 51 }, (_, i) => `t${i}`).join(",");
    expect(changeMissing("label", { ...CHANGE_START, tags: many })).toBe("Enter at most 50 tags.");
    expect(changeMissing("label", { ...CHANGE_START, tags: many.replace(",t50", "") })).toBeNull();

    for (const factor of ["", "0", "1.5", "x"])
      expect(changeMissing("demote", { ...CHANGE_START, factor }), `amount "${factor}"`).toBe(
        "Enter an amount from 0.01 to 1.",
      );
    // The amount judged is the chosen kind's own.
    expect(changeMissing("demote", { ...CHANGE_START, demoteBy: "delta", factor: "", delta: "0.2" })).toBeNull();
    expect(changeMissing("demote", { ...CHANGE_START, demoteBy: "delta", delta: "2" })).toBe(
      "Enter an amount from 0.01 to 1.",
    );
    for (const floor of ["-0.1", "2", ""])
      expect(changeMissing("demote", { ...CHANGE_START, floor }), `floor "${floor}"`).toBe(
        "Enter a number from 0 to 1 for Not below.",
      );
    expect(changeMissing("demote", { ...CHANGE_START, floor: "0" })).toBeNull();

    expect(changeMissing("lock", CHANGE_START)).toBeNull();
    expect(changeMissing("label", TAGGED)).toBeNull();
    expect(changeMissing("demote", CHANGE_START)).toBeNull();
    expect(changeMissing("delete", CHANGE_START)).toBeNull();
  });
});
