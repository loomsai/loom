import { describe, expect, it } from "vitest";
import type { DiscussionTurn } from "../api";
import { codePointSlice, excerptPieces, lowConfidenceLine, offsetText, spanPieces, turnLink } from "./discussion";

// Turn ranges count code points, as the server's string indices do; the recording opens at its
// start, so its link says where to go in it.

const turn = (more: Partial<DiscussionTurn> = {}): DiscussionTurn => ({
  turn_id: 1,
  speaker: "Ben",
  offset_start_ms: 754_000,
  offset_end_ms: 760_000,
  recording_file: 1,
  said_at: null,
  permalink: "",
  char_start: 0,
  char_end: 0,
  ...more,
});

const meeting = {
  recording_link: "https://zoom.us/rec/share/abc",
  recording_files: 1,
  time_precision: "turn",
} as const;

describe("codePointSlice", () => {
  it("counts an emoji before the turn as one", () => {
    const text = "👋 Ana: hi\n\nBen: there";
    expect(codePointSlice(text, 11, 21)).toBe("Ben: there");
    expect(text.slice(11, 21)).not.toBe("Ben: there");
  });
});

describe("offsetText", () => {
  it("words each precision and a later recording", () => {
    expect(offsetText(3_600_000, "turn")).toBe("1:00:00 into the recording");
    expect(offsetText(754_000, "marker")).toBe("12:34 into the meeting");
    expect(offsetText(5000, "turn", 2, 2)).toBe("0:05 into recording 2 of 2");
    expect(offsetText(5000, "turn", 0, 2)).toBe("0:05 into the recording");
  });
});

describe("turnLink", () => {
  it("says where to go in a recording that opens at its start", () => {
    expect(turnLink(turn(), meeting, {})).toEqual({
      label: "Open recording",
      href: "https://zoom.us/rec/share/abc",
      goTo: "then go to 12:34",
    });
    expect(
      turnLink(turn({ offset_start_ms: 5000, recording_file: 2 }), { ...meeting, recording_files: 2 }, {})?.goTo,
    ).toBe("then go to 0:05 in recording 2 of 2");
    expect(turnLink(turn({ offset_start_ms: null }), meeting, {})?.goTo).toBe("");
  });

  it("opens a chat message or a Drive export without a position", () => {
    const none = { recording_link: null, recording_files: 0, time_precision: "turn" } as const;
    expect(turnLink(turn({ permalink: "https://acme.slack.com/archives/C1/p1" }), none, {})).toEqual({
      label: "Open in Slack",
      href: "https://acme.slack.com/archives/C1/p1",
      goTo: "",
    });
    const drive = { ...none, time_precision: "marker" } as const;
    expect(turnLink(turn(), drive, { source_link: "https://docs.google.com/document/d/x" })).toEqual({
      label: "Open transcript in Drive",
      href: "https://docs.google.com/document/d/x",
      goTo: "",
    });
    expect(turnLink(turn(), none, {})).toBeNull();
  });
});

describe("low-confidence spans", () => {
  const text = "👋 Ben: we ship Rusk, eighteen.";
  const rusk = { char_start: 15, char_end: 19, asr_confidence: 0.42, offset_ms: 5_000 };
  const eighteen = { char_start: 21, char_end: 29, asr_confidence: 0.31, offset_ms: -1 };

  it("cuts a turn's text at its spans, counting code points", () => {
    expect(spanPieces(text, 2, 30, [eighteen, rusk])).toEqual([
      { text: "Ben: we ship ", span: null },
      { text: "Rusk", span: rusk },
      { text: ", ", span: null },
      { text: "eighteen", span: eighteen },
      { text: ".", span: null },
    ]);
    expect(excerptPieces(spanPieces(text, 2, 30, [rusk]), 14).map((p) => p.text)).toEqual(["Ben: we ship", "…"]);
  });

  it("names the recording file of a meeting recorded in several, and no time where it is unknown", () => {
    const later = turn({ char_start: 2, char_end: 30, recording_file: 2, offset_start_ms: 3_000 });
    expect(lowConfidenceLine(text, [rusk, eighteen], [later], { recording_files: 2 })).toBe(
      "Low confidence: Rusk (0.42) at 0:05 into recording 2 of 2, eighteen (0.31) at 0:03 into recording 2 of 2. Check the recording.",
    );
    expect(lowConfidenceLine(text, [rusk], [], { recording_files: 2 })).toBe(
      "Low confidence: Rusk (0.42). Check the recording.",
    );
    expect(lowConfidenceLine(text, [], [later], { recording_files: 1 })).toBe("");
  });
});
