import { describe, expect, it } from "vitest";
import {
  emptySourceForm,
  followItem,
  followPatternProblems,
  followPatterns,
  slackFollowOnly,
  sourceAddBody,
  sourceFormProblems,
  storedFollowItem,
  waitingChannels,
  waitingCountLine,
  waitingNote,
  type KnowledgeSourceChannel,
  type SourceForm,
} from "./knowledgeSources";

const TOKEN = "xoxb-1234567890-abcdefghij";

function slackForm(over: Partial<SourceForm> = {}): SourceForm {
  return {
    ...emptySourceForm(),
    name: "eng-slack",
    kind: "slack",
    credentialMode: "shared",
    channels: "",
    credential: TOKEN,
    follow: true,
    followInclude: "eng-*",
    ...over,
  };
}

const waiting = (id: string, name: string, since: string): KnowledgeSourceChannel => ({
  id,
  name,
  status: "ok",
  read_from: "",
  follow: "pending_notice",
  pending_since: since,
});

describe("a slack source's follow item", () => {
  it("adds a follow item alone, with no statement, lower-cased and each pattern once", () => {
    const form = slackForm({ followInclude: "Eng-*\n\n eng-* \nops-?", followExclude: "eng-social" });
    expect(sourceFormProblems(form)).toEqual([]);
    expect(slackFollowOnly(form)).toBe(true);
    expect(sourceAddBody("acme", "eng", form, false)).toMatchObject({
      items: [{ type: "follow", include: ["eng-*", "ops-?"], exclude: ["eng-social"] }],
      members_notified: false,
    });
    // A channel named beside it keeps the statement.
    const both = slackForm({ channels: "C0123ABCD" });
    expect(slackFollowOnly(both)).toBe(false);
    expect(sourceAddBody("acme", "eng", both, false)).toMatchObject({
      items: [
        { type: "channel", id: "C0123ABCD" },
        { type: "follow", include: ["eng-*"], exclude: [] },
      ],
    });
    // An empty Include follows every channel.
    expect(followItem("", "")).toEqual({ type: "follow", include: [], exclude: [] });
    expect(sourceFormProblems(slackForm({ follow: false }))).toContain("Add at least one channel.");
  });

  it("names each pattern the server would refuse, by its line", () => {
    expect(followPatternProblems("eng-*\neng-[web]", "")).toEqual(["Include, line 2: use a-z, 0-9, -, _, * and ?."]);
    expect(followPatternProblems("", "a".repeat(101))).toEqual(["Exclude, line 1: at most 100 characters."]);
    const many = Array.from({ length: 21 }, (_, i) => `eng-${i}`).join("\n");
    expect(followPatternProblems(many, "")).toEqual(["Include: at most 20 patterns."]);
    expect(followPatternProblems("a".repeat(100), "eng-social")).toEqual([]);
    expect(sourceFormProblems(slackForm({ followInclude: "Eng #1" }))).toContain(
      "Include, line 1: use a-z, 0-9, -, _, * and ?.",
    );
    expect(followPatterns("A\na\n")).toEqual(["a"]);
  });

  it("counts the follow item in the channel cap, as the server does", () => {
    const channels = (n: number) => Array.from({ length: n }, (_, i) => `C${String(i).padStart(8, "0")}`).join("\n");
    expect(sourceFormProblems(slackForm({ channels: channels(49) }))).toEqual([]);
    expect(sourceFormProblems(slackForm({ channels: channels(50) }))).toContain(
      "At most 49 channels beside the follow item.",
    );
    expect(sourceFormProblems(slackForm({ channels: channels(50), follow: false }))).toEqual([]);
    expect(sourceFormProblems(slackForm({ channels: channels(51), follow: false }))).toContain("At most 50 channels.");
  });

  it("reads the stored follow item from the items", () => {
    expect(storedFollowItem([{ type: "channel", id: "C1" }])).toBeNull();
    expect(storedFollowItem([{ type: "follow", include: ["eng-*"] }])).toEqual({ include: ["eng-*"], exclude: [] });
  });
});

describe("channels waiting for their notice", () => {
  it("lists the waiting channels the longest waiting first", () => {
    const channels = [
      waiting("C2", "eng-web", "2026-12-02T00:00:00+00:00"),
      { ...waiting("C3", "eng-api", "2026-12-01T00:00:00+00:00"), follow: "reading" },
      waiting("C1", "eng-ops", "2026-12-01T00:00:00+00:00"),
      { id: "C4", name: "design", status: "ok", read_from: "" },
    ];
    expect(waitingChannels({ channels }).map((c) => c.id)).toEqual(["C1", "C2"]);
  });

  it("notes a Slack row's waiting channels apart from its badge, and counts them for a reader", () => {
    const follow = {
      include: [],
      exclude: [],
      resolved_at: "",
      read: "ok",
      pending: 3,
      oldest_pending_since: "",
      skipped_count: 0,
      skipped: [],
      overlap: [],
    };
    expect(waitingNote({ kind: "slack", follow })).toBe("3 waiting");
    expect(waitingNote({ kind: "slack", follow: { ...follow, pending: 0 } })).toBe("");
    expect(waitingNote({ kind: "slack", follow: null })).toBe("");
    expect(waitingCountLine(1)).toBe("1 channel waits for an admin to confirm its notice.");
    expect(waitingCountLine(2)).toBe("2 channels wait for an admin to confirm their notice.");
  });
});
