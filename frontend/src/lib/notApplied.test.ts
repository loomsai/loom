import { describe, expect, it } from "vitest";
import { humanizeError } from "./errorWords";
import { ApiError } from "./errors";
import {
  NotAppliedError,
  notApplied,
  notAppliedLine,
  notSupportedLine,
  refusedField,
  requireApplied,
} from "./notApplied";

// FR-81: a field a server a release behind ignored or refused is reported, never served.

describe("notApplied", () => {
  it("names the sent fields the answer ignored, in the order sent", () => {
    expect(notApplied({ ignored_args: ["mine", "namespaces", "stale"] }, ["stale", "mine", "repo"])).toEqual([
      "stale",
      "mine",
    ]);
    expect(notApplied({}, ["stale"])).toEqual([]);
  });
});

describe("refusedField", () => {
  it("names the field a validation 422 refuses", () => {
    const e = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      detail: { code: "VALIDATION_FAILED", errors: [{ loc: ["order"], msg: "Input should be 'ingested'" }] },
    });
    expect(refusedField(e, ["order"])).toBe("order");
    expect(refusedField(e, ["stale"])).toBeNull();
    expect(refusedField(new ApiError({ status: 403 }), ["order"])).toBeNull();
    expect(refusedField(new Error("x"), ["order"])).toBeNull();
  });
});

describe("notSupportedLine", () => {
  it("says nothing was listed", () => {
    expect(notSupportedLine("stale")).toBe("This server does not support stale; nothing was listed.");
  });
});

describe("requireApplied", () => {
  // Fails when an answer that applied every sent field throws, or a field the request did
  // not carry counts as missed.
  it("returns the answer when every sent field was applied", () => {
    const answer = { name: "acme", ignored_args: ["stale"] };
    expect(requireApplied("op", answer, ["retention"])).toBe(answer);
    const clean: { name: string; ignored_args?: string[] } = { name: "acme" };
    expect(requireApplied("op", clean, ["retention"])).toBe(clean);
  });

  // Fails when the fields are not in the order sent, or the line names a raw wire name.
  it("throws the missed fields in the order sent, with their words", () => {
    let caught: unknown;
    try {
      requireApplied("knowledge.source.update", { ignored_args: ["optout_reaction", "recording_links"] }, [
        "recording_links",
        "optout_reaction",
        "repo",
      ]);
    } catch (e) {
      caught = e;
    }
    expect(caught).toBeInstanceOf(NotAppliedError);
    const e = caught as NotAppliedError;
    expect(e.op).toBe("knowledge.source.update");
    expect(e.fields).toEqual(["recording_links", "optout_reaction"]);
    expect(e.message).toBe(
      "Not applied by this server: recording links and optout reaction. Try again after the upgrade.",
    );
    expect(e.governance).toBe(false);
  });

  // Fails when a governance control's error does not say so, so it shows as a warning.
  it("carries whether the control is a governance one", () => {
    const missed = () =>
      requireApplied("op", { ignored_args: ["optout_reaction"] }, ["optout_reaction"], { governance: true });
    expect(missed).toThrow(expect.objectContaining({ governance: true, fields: ["optout_reaction"] }));
  });

  // Fails when a label is not used, or an unlabelled entry field keeps its prefix.
  it("uses the control's label, else the name with spaces", () => {
    const missed = () =>
      requireApplied(
        "op",
        { ignored_args: ["entries[].auto_anchors", "replaces"] },
        ["replaces", "entries[].auto_anchors"],
        { labels: { replaces: "Documents this one replaces" } },
      );
    expect(missed).toThrow(
      "Not applied by this server: Documents this one replaces and auto anchors. Try again after the upgrade.",
    );
  });

  // Fails when a write the server stored offers a retry, or a field's next step repeats.
  it("words a write the server stored with each missed field's next step", () => {
    const then = {
      retention: "Open Privacy and retention… after the upgrade.",
      recording_links: "Turn recording links on once every replica runs this build.",
    };
    const line = new NotAppliedError("knowledge.source.add", ["retention", "recording_links"], {
      stored: "Added",
      then,
    }).message;
    expect(line).toBe(
      "Added without retention and recording links. Open Privacy and retention… after the upgrade. Turn recording links on once every replica runs this build.",
    );
    expect(line).not.toContain("Try again");
    expect(new NotAppliedError("op", ["repo"], { stored: "Saved", then: "Set it later." }).message).toBe(
      "Saved without repo. Set it later.",
    );
    // A field with no next step ends the line at what the write lacks.
    expect(notAppliedLine(["members_notified", "repo"], { stored: "Added", then: { repo: "Set it later." } })).toBe(
      "Added without members notified and repo. Set it later.",
    );
    expect(notAppliedLine(["members_notified"], { stored: "Added", then })).toBe("Added without members notified.");
  });

  // Fails when the dashboard's error words replace the line with a generic fault.
  it("shows unchanged through humanizeError", () => {
    const e = new NotAppliedError("op", ["check"], { labels: { check: "Leave out of content checks" } });
    expect(humanizeError(e)).toBe(e.message);
    expect(e.message).toBe("Not applied by this server: Leave out of content checks. Try again after the upgrade.");
  });
});
