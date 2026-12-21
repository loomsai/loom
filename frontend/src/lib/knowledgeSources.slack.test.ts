import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import { listTimeTitle } from "./format";
import {
  attestationLabel,
  canReadAgain,
  channelStatusWords,
  rateLimitLine,
  slackErrorShown,
  slackFollowLine,
  syncBadge,
  type KnowledgeSourceSync,
  channelPhrase,
  credentialLabel,
  emptySourceForm,
  KIND_FORM,
  KIND_OPTIONS,
  kindLabel,
  missingScopeLine,
  noticeWithContact,
  slackChannelIds,
  slackChannelsOf,
  slackFormChange,
  slackRefusalLines,
  slackRowLine,
  sourceAddBody,
  sourceFormFingerprint,
  sourceFormProblems,
  windowPhrase,
  type SourceForm,
} from "./knowledgeSources";

const TOKEN = "xoxb-1234567890-abcdefghij";

function slackForm(over: Partial<SourceForm> = {}): SourceForm {
  return {
    ...emptySourceForm(),
    name: "eng-slack",
    kind: "slack",
    credentialMode: "shared",
    channels: "https://acme.slack.com/archives/C0123ABCD",
    credential: TOKEN,
    ...over,
  };
}

function refusal(detail: Record<string, unknown>): ApiError {
  return new ApiError({ status: 422, code: "SOURCE_UNREACHABLE", message: "refused", detail });
}

describe("a slack source's form", () => {
  it("offers the kind as Slack channels, with its credential and form words", () => {
    expect(KIND_OPTIONS.find((o) => o.value === "slack")?.label).toBe("Slack channels");
    expect(kindLabel("slack")).toBe("Slack channels");
    expect(credentialLabel("slack")).toBe("Bot token (xoxb-…; stored encrypted, never shown again)");
    expect(KIND_FORM.slack.noCredential).toBe("Paste the app's bot token.");
    expect(KIND_FORM.slack.about).toContain("Invite the app to each channel.");
    const f = emptySourceForm();
    expect([f.channels, f.backfillDays, f.membersNotified, f.contact]).toEqual(["", "30", false, ""]);
  });

  it("reads channel ids from ids and channel links, and keeps a message link as typed", () => {
    const text = [
      "c0123abcd",
      "https://acme.slack.com/archives/C0456EFGH",
      "https://app.slack.com/client/T0123ABCD/C0789IJKL",
      "https://acme.slack.com/archives/C0123ABCD/p1712345678123456",
      "",
      "C0123ABCD",
    ].join("\n");
    expect(slackChannelIds(text)).toEqual([
      "C0123ABCD",
      "C0456EFGH",
      "C0789IJKL",
      "https://acme.slack.com/archives/C0123ABCD/p1712345678123456",
    ]);
  });

  it("names what keeps the form from a check", () => {
    expect(sourceFormProblems(slackForm())).toEqual([]);
    expect(sourceFormProblems(slackForm({ channels: "" }))).toContain("Add at least one channel.");
    const many = Array.from({ length: 51 }, (_, i) => `C${String(i).padStart(8, "0")}`).join("\n");
    expect(sourceFormProblems(slackForm({ channels: many }))).toContain("At most 50 channels.");
    const message = "https://acme.slack.com/archives/C0123ABCD/p1712345678123456";
    expect(sourceFormProblems(slackForm({ channels: message }))).toContain(
      `${message}: a message link; link the channel (…/archives/C…), or exclude the thread with an exclusion rule`,
    );
    expect(sourceFormProblems(slackForm({ channels: "#design" }))).toContain(
      "Not a public channel link or id: #design",
    );
    for (const days of ["", "-1", "3651", "2.5"])
      expect(sourceFormProblems(slackForm({ backfillDays: days }))).toContain("Read back 0 to 3,650 days.");
    for (const days of ["0", "366", "3650"]) expect(sourceFormProblems(slackForm({ backfillDays: days }))).toEqual([]);
    expect(sourceFormProblems(slackForm({ credential: "xoxp-123" }))).toContain(
      "Paste a bot token: it starts with xoxb-.",
    );
    expect(sourceFormProblems(slackForm({ credential: "" }))).toContain("Paste the app's bot token.");
  });

  it("sends the channels as items, the bare token and the statement, never the contact", () => {
    const body = sourceAddBody("acme", "eng", slackForm({ membersNotified: true, contact: "privacy@acme.io" }), false);
    expect(body).toEqual({
      org: "acme",
      namespace: "eng",
      name: "eng-slack",
      kind: "slack",
      items: [{ type: "channel", id: "C0123ABCD" }],
      credential: TOKEN,
      backfill_days: 30,
      members_notified: true,
      dry_run: false,
    });
    expect(JSON.stringify(body)).not.toContain("privacy@acme.io");
    expect(sourceAddBody("acme", "eng", slackForm({ mineDecisions: false }), true)).toMatchObject({
      mine_decisions: false,
      members_notified: false,
      dry_run: true,
    });
  });

  it("keeps the check over a tick, and clears the tick when the channels, window or contact change", () => {
    const ticked = slackForm({ membersNotified: true });
    expect(sourceFormFingerprint(ticked)).toBe(sourceFormFingerprint(slackForm()));
    expect(slackFormChange(slackForm(), ticked).membersNotified).toBe(true);
    for (const change of [
      { channels: "C0456EFGH" },
      { backfillDays: "7" },
      { contact: "#privacy" },
      { credential: `${TOKEN}x` },
    ])
      expect(slackFormChange(ticked, { ...ticked, ...change }).membersNotified).toBe(false);
  });
});

describe("the members' statement", () => {
  it("names the channels and the window", () => {
    expect(channelPhrase(["#design"])).toBe("#design");
    expect(channelPhrase(["#design", "#eng"])).toBe("#design and #eng");
    expect(channelPhrase(["#design", "#eng", "#ops"])).toBe("#design, #eng and #ops");
    expect(channelPhrase(["#design", "#eng", "#ops", "C0123ABCD"])).toBe("#design, #eng and 2 more channels");
    expect(channelPhrase(["design", "C0123ABCD"])).toBe("#design and C0123ABCD");
    expect(windowPhrase(0)).toBe("from now on");
    expect(windowPhrase(1)).toBe("including threads started in the last day");
    expect(windowPhrase(30)).toBe("including threads started in the last 30 days");
    expect(attestationLabel(["#design", "#eng"], 30)).toBe(
      "I've told the members of #design and #eng that Loom reads these channels, including threads started in the last 30 days",
    );
    expect(attestationLabel(["#design"], 0)).toBe(
      "I've told the members of #design that Loom reads this channel from now on",
    );
    expect(attestationLabel(["#design"], 7, true)).toBe(
      "I've told the members of #design that Loom reads this channel again, including threads started in the last 7 days",
    );
  });

  it("adds a typed contact to the notice", () => {
    expect(noticeWithContact("Loom now reads.", "")).toBe("Loom now reads.");
    expect(noticeWithContact("Loom now reads.", "  privacy@acme.io ")).toBe(
      "Loom now reads. You can also write to privacy@acme.io.",
    );
  });
});

describe("a refused slack check", () => {
  it("names each channel that cannot be read, with the app to invite", () => {
    const lines = slackRefusalLines(
      refusal({
        reason: "not_in_channel",
        bot_name: "loom",
        channels: [
          { id: "C1", name: "design", reason: "not_in_channel" },
          { id: "C2", name: "leadership", reason: "channel_private" },
          { id: "C3", name: "partners", reason: "channel_external" },
          { id: "C0123ABCD", name: "", reason: "channel_not_found" },
          { id: "C5", name: "old-proj", reason: "archived" },
        ],
      }),
    );
    expect(lines).toEqual([
      "The app is not in #design. Invite it with /invite @loom, then check again.",
      "#leadership is private. Loom reads public channels only.",
      "#partners is shared with another organisation. Loom does not read shared channels.",
      "C0123ABCD is not a channel of this workspace.",
      "#old-proj is archived. There is nothing new to read.",
    ]);
    expect(slackRefusalLines(refusal({ channels: [{ id: "C1", name: "design", reason: "not_in_channel" }] }))).toEqual([
      "Invite the app to #design, then check again.",
    ]);
  });

  it("words a refused token by its reason", () => {
    const by = (detail: Record<string, unknown>) => slackRefusalLines(refusal(detail))?.[0];
    expect(by({ reason: "scope_refused", scope: "groups:history" })).toBe(
      "This token can read or change more than Loom allows (groups:history). Create a token without that scope.",
    );
    expect(by({ reason: "scope_missing", scope: "channels:history" })).toBe(
      "This token lacks channels:history. Add it to the app and reinstall it.",
    );
    expect(by({ reason: "scopes_unknown" })).toBe(
      "Slack did not say which scopes this token holds, so Loom cannot accept it.",
    );
    expect(by({ reason: "org_install" })).toBe(
      "The app is installed for a whole Enterprise org. Install it in one workspace.",
    );
    expect(by({ reason: "rotating_token" })).toBe(
      "Token rotation is on for this app. Turn it off, reinstall, and paste the new xoxb- token.",
    );
    expect(by({ reason: "not_a_bot_token" })).toBe("Paste the app's bot token: it starts with xoxb-.");
    expect(by({ reason: "other_workspace" })).toBe("This token belongs to another Slack workspace than the source's.");
    expect(by({ reason: "rate_limited", retry_after_s: 20 })).toBe("Slack limited the requests. Check again in 20 s.");
    expect(by({ reason: "rate_limited" })).toBe("Slack limited the requests. Check again in a minute.");
    expect(slackRefusalLines(refusal({ reason: "something_else" }))).toBeNull();
    expect(slackRefusalLines(new Error("lost"))).toBeNull();
  });
});

describe("a slack source's scopes and row", () => {
  it("says what a token without the people scopes cannot do", () => {
    expect(missingScopeLine({ participants: "unavailable", missing_scope: "users:read" })).toBe(
      "Without users:read, threads show member IDs instead of names, and people cannot be found by name or email.",
    );
    expect(missingScopeLine({ participants: "unavailable", missing_scope: "users:read.email" })).toBe(
      "Without users:read.email, people cannot be found by email address.",
    );
    expect(missingScopeLine({ participants: "available", missing_scope: "" })).toBe("");
  });

  it("counts the channels", () => {
    expect(slackRowLine({ channels: [{ id: "C1", name: "a", status: "ok", read_from: "" }] })).toBe("1 channel");
    expect(
      slackRowLine({
        items: [
          { type: "channel", id: "C1" },
          { type: "channel", id: "C2" },
        ],
      }),
    ).toBe("2 channels");
  });

  // Fails when a channel the follow item found is offered as one the source names.
  it("leaves the follow item's channels out of the channels it names", () => {
    const at = "2026-12-01T00:00:00Z";
    const channels = [
      { id: "C1", name: "design", status: "ok", read_from: at },
      { id: "C0000ENG1", name: "eng-api", status: "ok", read_from: at, follow: "reading" },
      { id: "C0000ENG2", name: "eng-web", status: "ok", read_from: "", follow: "pending_notice" },
    ];
    expect(slackChannelsOf({ channels }).map((c) => c.id)).toEqual(["C1"]);
    expect(slackRowLine({ channels })).toBe("1 channel");
    const items = [
      { type: "follow", include: ["eng-*"] },
      { type: "channel", id: "C1" },
    ];
    expect(slackChannelsOf({ items }).map((c) => c.id)).toEqual(["C1"]);
    expect(slackRowLine({ items: [{ type: "follow" }] })).toBe("0 channels");
  });
});

describe("a slack source that follows Slack", () => {
  const NOW = Date.parse("2026-12-15T12:00:00Z");
  const sync = (over: Partial<KnowledgeSourceSync> = {}): KnowledgeSourceSync => ({
    requested_at: "",
    last_synced_at: "",
    status: "ok",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
    ...over,
  });

  it("words each stopped channel for what is true while its threads leave", () => {
    expect(channelStatusWords("channel_private", "#leadership")).toBe(
      "#leadership became private. Loom removes the threads it read from it and reads it no more.",
    );
    expect(channelStatusWords("channel_external", "partners")).toBe(
      "#partners is now shared with another organisation. Loom removes the threads it read from it and reads it no more.",
    );
    expect(channelStatusWords("archived", "#old-proj")).toBe(
      "#old-proj is archived. Its threads stay, and nothing new is read.",
    );
    expect(channelStatusWords("not_in_channel", "#design")).toBe(
      "The app was removed from #design. Nothing was deleted. Invite it back, then read the channel again.",
    );
    expect(channelStatusWords("channel_not_found", "C0123ABCD")).toBe(
      "C0123ABCD was deleted in Slack. Loom removes the threads it read from it.",
    );
    expect(channelStatusWords("ok", "#design")).toBe("");
  });

  it("reads again only a channel that became private or shared, or that the app left", () => {
    expect(["channel_private", "channel_external", "not_in_channel"].map(canReadAgain)).toEqual([true, true, true]);
    expect(["ok", "archived", "channel_not_found"].map(canReadAgain)).toEqual([false, false, false]);
  });

  it("says up to when deletions and edits are reflected, and warns past 26 hours", () => {
    const walked = "2026-12-14T20:00:00+00:00";
    const replies = "2026-12-15T09:00:00+00:00";
    expect(slackFollowLine({ slack_changes_reflected_at: walked, slack_reply_edits_reflected_at: "" }, NOW)).toBeNull();
    expect(slackFollowLine({}, NOW)).toBeNull();
    expect(
      slackFollowLine({ slack_changes_reflected_at: walked, slack_reply_edits_reflected_at: replies }, NOW),
    ).toEqual({
      text: `Messages deleted or edited in Slack are reflected up to ${listTimeTitle(walked)}.`,
      behind: false,
    });
    const old = "2026-12-14T09:00:00+00:00";
    expect(slackFollowLine({ slack_changes_reflected_at: old, slack_reply_edits_reflected_at: replies }, NOW)).toEqual({
      text: `Behind: messages deleted or edited in Slack since ${listTimeTitle(old)} may still show in Loom.`,
      behind: true,
    });
  });

  it("says when a rate-limited source continues, and keeps that time in the badge's tip", () => {
    const due = new Date(Date.now() + 12 * 60_000).toISOString();
    const limited = sync({ status: "rate_limited", paused_until: due });
    expect(rateLimitLine(limited)).toMatch(
      new RegExp(`^Rate limited; continues at ${listTimeTitle(due)} \\(in 1[12]m\\)\\.$`),
    );
    expect(syncBadge(limited).tip).toBe(`Stopped by the source's rate limit; continues at ${listTimeTitle(due)}.`);
    const past = sync({ status: "rate_limited", paused_until: "2026-12-15T11:00:00+00:00" });
    expect(rateLimitLine(past, NOW)).toBe("");
    expect(syncBadge(past, undefined, 0, "", NOW).tip).toBe(
      "Stopped by the source's rate limit; continues at the next sync pass.",
    );
    expect(rateLimitLine(sync({ paused_until: due }))).toBe("");
    // The time an older server named in next_due_at is no pause.
    expect(rateLimitLine(sync({ status: "rate_limited", next_due_at: due }))).toBe("");
  });

  it("leaves out the error a channel the app left failed the turn with, which the channel line says", () => {
    const left = [{ id: "C0123ABCD", name: "design", status: "not_in_channel" }];
    expect(slackErrorShown(sync({ error: "not_in_channel: #design" }), left)).toBe(false);
    expect(
      slackErrorShown(sync({ error: "not_in_channel: #C0456EFGH" }), [{ ...left[0]!, id: "C0456EFGH", name: "" }]),
    ).toBe(false);
    expect(slackErrorShown(sync({ error: "rate_limited" }), left)).toBe(true);
    expect(slackErrorShown(sync({ error: "not_in_channel: #design" }), [])).toBe(true);
  });
});
