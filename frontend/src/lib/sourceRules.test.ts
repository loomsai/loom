import { describe, expect, it } from "vitest";
import {
  deletedForGoodCount,
  deleteForGoodBody,
  heldDeleteBody,
  letBackInRuleConfirm,
  restorableChoiceBody,
  seriesBody,
  type WouldDelete,
  noticeChangedLead,
  okChannelNames,
  optoutConfirmBody,
  optoutConfirmTitle,
  optoutName,
  optoutRow,
  ruleCountLine,
  ruleLabel,
  stopDeletionBody,
  storeStill,
  type RuleOut,
  type RulePreview,
} from "./knowledgeSources";
import {
  documentRule,
  documentRulesNewestFirst,
  documentRuleWhen,
  NOTE_CHARS,
  occurrenceWindow,
  previewLines,
  removeRuleLine,
  returnsAtNextSync,
  returnsNowLine,
  RULE_CHOICES,
  RULE_WORDS,
  ruleAddedToast,
  ruleRemovalLine,
  rulesErrorLine,
  rulesInOrder,
} from "./sourceRules";
import { ApiError } from "./errors";
import { ROLLOUT_LINE } from "./errorWords";

const RULE = (over: Partial<RuleOut> = {}): RuleOut => ({
  rule_id: "r_14",
  kind: "title_contains",
  value: { text: "[privileged]" },
  note: "",
  created_by: "ana@acme.com",
  created_at: "2026-12-03T10:00:00Z",
  removed: 2,
  excluded: 0,
  unchecked: 0,
  pending_change: "",
  ...over,
});

describe("a rule in words", () => {
  // Fails when a kind is worded unlike the SDK's `rules list`, or a document rule without a
  // note shows nothing where its address should be.
  it("words each kind as the CLI does", () => {
    expect(ruleLabel(RULE())).toBe("Title contains '[privileged]'");
    expect(ruleLabel(RULE({ kind: "participant", value: { email: "ana@acme.com" } }))).toBe("Attended by ana@acme.com");
    expect(ruleLabel(RULE({ kind: "meeting", value: { meeting_id: "84512345678" } }))).toBe("Meeting 84512345678");
    expect(
      ruleLabel(
        RULE({
          kind: "occurrence",
          value: { meeting_id: "84512345678", date: "2026-12-20", timezone: "Europe/Berlin" },
        }),
      ),
    ).toBe("Meeting 84512345678 on Dec 20, 2026 (Europe/Berlin)");
    expect(ruleLabel(RULE({ kind: "thread", value: { channel_id: "C0123", thread_ts: "1701234567.123456" } }))).toBe(
      "Thread C0123 1701234567.123456",
    );
    expect(ruleLabel(RULE({ kind: "document", value: { address: "zoom/a" }, note: "Board prep" }))).toBe("Board prep");
    expect(ruleLabel(RULE({ kind: "document", value: { address: "zoom/a" } }))).toBe("zoom/a");
    expect(ruleLabel(RULE({ kind: "unreadable", value: {} }))).toBe("A rule Loom couldn't read");
    expect(ruleLabel(RULE({ kind: "author", value: { author_id: "U0123ABCD" } }))).toBe("Written by U0123ABCD");
    expect(ruleLabel(RULE({ kind: "author", value: { non_human: "true" } }))).toBe("Written by a bot or integration");
    expect(ruleLabel(RULE({ kind: "label", value: { label: "security" } }))).toBe("Labelled 'security'");
    expect(ruleLabel(RULE({ kind: "container", value: { container_id: "C0123ABCD" } }))).toBe("In C0123ABCD");
    expect(ruleLabel(RULE({ kind: "path_prefix", value: { path: "/eng/runbooks" } }))).toBe("Under /eng/runbooks");
    expect(ruleLabel(RULE({ kind: "min_length", value: { chars: "200" } }))).toBe("Shorter than 200 characters");
  });

  // Fails when a count reads wrongly at one or at zero.
  it("counts rules and what they deleted", () => {
    expect(ruleCountLine(1)).toBe("1 exclusion rule");
    expect(ruleCountLine(3)).toBe("3 exclusion rules");
    expect(deletedForGoodCount(2)).toBe("2 deleted for good");
    expect(deletedForGoodCount(0)).toBe("nothing deleted yet");
  });

  // Fails when a store is worded unlike the CLI, or a document rule's removal promises its
  // document back whatever the store holds.
  it("words the store a rule's matches come back from", () => {
    expect(storeStill("recording")).toEqual({
      it: "Zoom still lists it (last 30 days)",
      that: "that Zoom still lists (last 30 days)",
    });
    expect(storeStill("gdrive").it).toBe("Drive still has it");
    expect(letBackInRuleConfirm("Board prep", "board-calls", "recording")).toEqual({
      title: "Let 'Board prep' back in?",
      message:
        "It was deleted for good. board-calls reads it again at its next sync if Zoom still lists it (last 30 days), and mines its decisions again if mining is on.",
      confirmLabel: "Let back in",
    });
  });

  // Fails when a rule's pending change is said to bring retention back.
  it("stopping a rule's change removes the rule", () => {
    expect(stopDeletionBody({ cause: "rule:r_14", previous: null })).toBe(
      "The rule is removed, and nothing is deleted.",
    );
    expect(stopDeletionBody({ cause: "rule", previous: null })).toBe("The rule is removed, and nothing is deleted.");
  });
});

describe("the Exclusion rules section's words", () => {
  // Fails when Add a rule offers a kind the server refuses on a source kind, or a document
  // rule, which is added from the Library.
  it("offers each source kind the rules the server takes, without a document rule", () => {
    expect(Object.fromEntries(Object.entries(RULE_CHOICES).map(([k, v]) => [k, v.map((c) => c.kind)]))).toEqual({
      recording: ["title_contains", "participant", "meeting", "occurrence", "min_length"],
      gdrive: ["title_contains", "participant", "min_length"],
      notion: ["title_contains", "min_length"],
      linear: ["title_contains", "min_length"],
      slack: ["title_contains", "participant", "thread", "author", "container", "min_length"],
    });
  });

  // Fails when a rule kind offered on a source has no words, or a length rule's toast says
  // Loom never reads what it is only checked against once read.
  it("words each offered kind and says a length rule keeps out what Loom read", () => {
    for (const choices of Object.values(RULE_CHOICES))
      for (const { label } of choices) expect(label).toMatch(/^Never (read|keep) .+…$/);
    expect(ruleAddedToast("eng-chat", [], "min_length")).toBe(
      "Added the exclusion rule to eng-chat. Loom never stores what it matches.",
    );
    expect(ruleAddedToast("eng-chat", [], "author")).toBe(
      "Added the exclusion rule to eng-chat. Loom never reads what it matches.",
    );
  });

  // Fails when rules leave number order (r_9 before r_14).
  it("orders rules by number", () => {
    expect(rulesInOrder([RULE({ rule_id: "r_14" }), RULE({ rule_id: "r_9" })]).map((r) => r.rule_id)).toEqual([
      "r_9",
      "r_14",
    ]);
  });

  // Fails when a preview's counts or warnings are left out or worded for another kind.
  it("words a preview's matches, unchecked items and warnings", () => {
    const preview: RulePreview = {
      index: 0,
      rule_id: "",
      kind: "participant",
      matches: 640,
      partial: 0,
      sample: [],
      unchecked: { count: 3, reason: "no_participant_data" },
      warnings: ["name_only", "over_half"],
      meeting_id: "",
    };
    expect(previewLines(preview, "recording", { kind: "participant", value: { speaker_name: "Ben" } })).toEqual([
      "Matches 640 stored transcripts.",
      "3 have no attendee data, so this rule can't match them. They stay in Loom. Add a title rule or exclude them one by one.",
      "Matches anyone shown as 'Ben'. Use an email to match one person.",
      "This rule matches 640 stored transcripts, more than half of those stored. Check that it is not too broad.",
    ]);
    expect(
      previewLines({ ...preview, matches: 0, warnings: [], unchecked: { count: 0, reason: "" } }, "gdrive", {
        kind: "title_contains",
        value: { text: "draft" },
      }),
    ).toEqual(["Matches no stored document."]);
  });

  // Fails when a removal's words name another kind's items or store, or a lower bound reads
  // as exact.
  it("words what removing a rule brings back", () => {
    expect(ruleRemovalLine(RULE({ removed: 1 }), "gdrive")).toBe(
      "Removing it: new documents with this title will be read again. The document it removed was deleted for good; it comes back only if Drive still has it.",
    );
    expect(removeRuleLine(RULE(), "recording")).toBe(
      "Meetings titled '[privileged]' will be read and mined again from the next sync.",
    );
    expect(ruleRemovalLine(RULE({ kind: "min_length", value: { chars: "200" }, removed: 0 }), "slack")).toBe(
      "Removing it: new threads shorter than 200 characters will be read again.",
    );
    expect(removeRuleLine(RULE({ kind: "author", value: { non_human: "true" } }), "slack")).toBe(
      "Threads a bot or integration wrote will be read and mined again from the next sync.",
    );
    expect(removeRuleLine(RULE({ kind: "container", value: { container_id: "C0123ABCD" } }), "slack")).toBe(
      "Threads in C0123ABCD will be read and mined again from the next sync.",
    );
    expect(returnsNowLine(500, false, "recording")).toBe(
      "At least 500 that Zoom still lists (last 30 days) come back now.",
    );
    expect(returnsNowLine(0, true, "recording")).toBe("");
    expect(returnsNowLine(1, true, "gdrive")).toBe("1 that Drive still has comes back now.");
    expect(returnsAtNextSync(1, true)).toBe("1 item these rules excluded comes back at the next sync.");
    expect(returnsAtNextSync(3, false)).toBe("At least 3 items these rules excluded come back at the next sync.");
  });

  // Fails when one message's day is worded as theirs.
  it("words one message too far into its day in the singular", () => {
    const preview: RulePreview = {
      index: 0,
      rule_id: "",
      kind: "title_contains",
      matches: 0,
      partial: 0,
      sample: [],
      unchecked: { count: 1, reason: "text_not_read" },
      warnings: [],
      meeting_id: "",
    };
    expect(previewLines(preview, "slack", { kind: "title_contains", value: { text: "draft" } })[1]).toBe(
      "1 message is too far into its day for this preview to read; Loom checks it at the next sync.",
    );
  });

  // Fails when the window is not the zone's midnight to midnight in UTC, or a day or zone
  // that does not read shows a window.
  it("reads an occurrence's day in its zone as a UTC window", () => {
    expect(occurrenceWindow("2026-12-20", "Europe/Berlin")).toBe("2026-12-19 23:00 to 2026-12-20 23:00 UTC");
    expect(occurrenceWindow("2026-03-29", "Europe/Berlin")).toBe("2026-03-28 23:00 to 2026-03-29 22:00 UTC");
    expect(occurrenceWindow("2026-12-20", "UTC")).toBe("2026-12-20 00:00 to 2026-12-21 00:00 UTC");
    expect(occurrenceWindow("2026-02-30", "UTC")).toBe("");
    expect(occurrenceWindow("2026-12-20", "Mars/Olympus")).toBe("");
  });
});

describe("Exclude from its source…'s words", () => {
  const WOULD = (over: Partial<WouldDelete> = {}): WouldDelete => ({
    documents: 12,
    by_type: { meeting_transcript: 12 },
    decisions_deleted: 30,
    restorable: false,
    decisions_kept: 2,
    decisions_exact: true,
    documents_on_hold: 0,
    unknown_time: 0,
    as_of: "2026-12-13T13:00:00Z",
    expires_at: "2026-12-13T13:10:00Z",
    preview_sha256: "a".repeat(64),
    ...over,
  });

  // Fails when the restorable choice claims decisions it was not told of, or loses the
  // ones a person kept.
  it("the restorable choice names the decisions only once they are counted", () => {
    const lead = "It leaves search now, and you can let it back in from the source's details (Excluded).";
    expect(restorableChoiceBody(null)).toBe(lead);
    expect(restorableChoiceBody({ unfrozen: 0, frozen: 0 })).toBe(lead);
    expect(restorableChoiceBody({ unfrozen: 1, frozen: 2 })).toBe(
      `${lead} 1 decision mined from it will be retired. Restoring it within 14 days also brings it back; after that, only the document comes back. 2 decisions a person kept stay, marked 'Source gone'.`,
    );
  });

  // Fails when a document that is no transcript is said to be a meeting, or a lower bound
  // reads as an exact count.
  it("Delete for good now words a transcript and a document apart", () => {
    expect(deleteForGoodBody(WOULD({ documents: 1, decisions_deleted: 0, decisions_kept: 0 }), false)).toBe(
      "Loom deletes this document now, and never reads it again. This cannot be undone.",
    );
    expect(deleteForGoodBody(WOULD({ documents: 1, decisions_deleted: 1, decisions_exact: false }), true)).toBe(
      "Loom deletes this transcript and at least 1 decision mined only from it now, and never reads this meeting again. This cannot be undone. At least 2 decisions a person kept stay, marked 'Source gone'.",
    );
    expect(heldDeleteBody("drive-docs", false, null)).toBe(
      "This document is under a legal hold. Loom keeps it until no hold covers it, then deletes it. drive-docs never reads it again from now.",
    );
  });

  // Fails when the series' counts include or leave out the transcript the dialog opened on
  // wrongly, or held transcripts are counted as deleted within the hour.
  it("the series choice counts the transcript it opened on with the group it is in", () => {
    const stops = "Loom stops reading meeting 845 now: none of its meetings is downloaded again.";
    expect(seriesBody("845", null, false)).toEqual([stops]);
    expect(seriesBody("845", WOULD({ documents_on_hold: 3 }), false)).toEqual([
      stops,
      "Its 12 stored transcripts, this one included, and 30 decisions mined only from them will be deleted for good 1 hour after you confirm.",
      "2 decisions a person kept stay, marked 'Source gone'.",
      "3 other stored transcripts are on legal hold and will be deleted when the hold is released.",
    ]);
    expect(seriesBody("845", WOULD({ documents: 1, decisions_deleted: 0, decisions_kept: 0 }), false)).toEqual([
      stops,
      "This transcript will be deleted for good 1 hour after you confirm.",
    ]);
    expect(
      seriesBody("845", WOULD({ documents: 2, decisions_deleted: 0, decisions_kept: 0, documents_on_hold: 1 }), true),
    ).toEqual([
      stops,
      "2 other stored transcripts will be deleted for good 1 hour after you confirm.",
      "This transcript is on legal hold and will be deleted when the hold is released.",
    ]);
  });

  // Fails when a document rule's row in Excluded leaves its order after the other rules,
  // its date says it was deleted while a hold keeps it, or a held copy's words stop being
  // true once the hold is released and the copy deleted (the release adds nothing to
  // `removed`).
  it("document rules list newest first, dated as deleted or added", () => {
    const rules = [
      RULE({ rule_id: "r_2", kind: "document", created_at: "2026-12-01T00:00:00Z" }),
      RULE({ rule_id: "r_1" }),
      RULE({ rule_id: "r_3", kind: "document", created_at: "2026-12-04T00:00:00Z" }),
    ];
    expect(documentRulesNewestFirst(rules).map((r) => r.rule_id)).toEqual(["r_3", "r_2"]);
    expect(documentRuleWhen(RULE({ removed: 1 }))).toBe("on Dec 3, 2026");
    expect(documentRuleWhen(RULE({ removed: 0 }))).toBe("once no legal hold covers it · added on Dec 3, 2026");
    expect(documentRuleWhen(RULE({ removed: 1, created_at: null }))).toBe("");
    expect(documentRuleWhen(RULE({ removed: 0, created_at: null }))).toBe("once no legal hold covers it");
  });

  // Fails when a long title's note is cut by UTF-16 unit: an emoji across the bound leaves
  // a lone surrogate, which the server can neither parse nor store, and the server counts
  // the bound in code points.
  it("cuts a document rule's note at the server's bound by code point", () => {
    const title = `${"a".repeat(NOTE_CHARS - 1)}😀 and more`;
    const { note } = documentRule({ source_uri: "zoom/board", title });
    expect(note).toBe(`${"a".repeat(NOTE_CHARS - 1)}😀`);
    expect(Array.from(note!)).toHaveLength(NOTE_CHARS);
    expect(documentRule({ source_uri: "zoom/board", title: "Board prep" })).toEqual({
      kind: "document",
      value: { address: "zoom/board" },
      note: "Board prep",
    });
  });
});

describe("a Slack source's opt-out reaction and rules in words", () => {
  // Fails when the dashboard sends a reaction the server stores otherwise.
  it("names a reaction as the server stores it", () => {
    expect(optoutName(" :No_Entry_Sign: ")).toBe("no_entry_sign");
    expect(optoutName(" : ")).toBe("");
  });

  // Fails when the typed-name step or the Excluded row loses its words or its count.
  it("words the confirm step, the update line and the Excluded row", () => {
    expect(optoutConfirmTitle("no_entry_sign")).toBe("Set :no_entry_sign: as the opt-out reaction?");
    expect(optoutConfirmBody("x", 1)).toContain("This source holds 1 document; Loom cannot count");
    expect(optoutConfirmBody("x", 1234)).toContain("This source holds 1,234 documents;");
    expect(noticeChangedLead(["design", "eng"])).toBe("The notice changed. Post the new text in #design and #eng:");
    expect(noticeChangedLead([])).toBe("The notice changed. Post the new text in each channel:");
    expect(optoutRow("no_entry_sign")).toBe("Threads with the :no_entry_sign: reaction");
    const at = "2026-12-01T00:00:00Z";
    expect(
      okChannelNames([
        { id: "C0123ABCD", name: "design", status: "ok", read_from: at },
        { id: "C0456EFGH", name: "", status: "", read_from: at },
        { id: "C0789IJKL", name: "old", status: "archived", read_from: at },
        { id: "C0000ENG1", name: "eng-api", status: "ok", read_from: at, follow: "reading" },
        { id: "C0000ENG2", name: "eng-web", status: "ok", read_from: "", follow: "pending_notice" },
      ]),
    ).toEqual(["design", "C0456EFGH", "eng-api"]);
  });

  // Fails when a Slack source's missing scope is worded as Zoom's, or Zoom's loses its words.
  it("shows a Slack scope refusal as the server words it", () => {
    const message = "This source cannot check people by name: its Slack app lacks the users:read scope.";
    const e = new ApiError({ status: 422, code: "RULE_UNCHECKABLE", message, detail: {} });
    expect(rulesErrorLine(e, "slack")).toBe(message);
    expect(rulesErrorLine(e, "recording")).toBe(RULE_WORDS.uncheckable);
  });

  // Fails when the fleet gate's refusal reads as load, or load that asks for the same wait
  // reads as an upgrade: the reason tells them apart, not the wait.
  it("words the fleet gate by its reason", () => {
    const gate = new ApiError({
      status: 503,
      code: "OVERLOADED",
      message: "rollout",
      detail: { reason: "rollout_incomplete", retry_after_s: 30 },
    });
    expect(rulesErrorLine(gate)).toBe(ROLLOUT_LINE);
    const busy = new ApiError({
      status: 503,
      code: "OVERLOADED",
      message: "busy",
      detail: { retry_after_s: 30 },
    });
    expect(rulesErrorLine(busy)).toMatch(/^Loom is busy right now/);
  });
});
