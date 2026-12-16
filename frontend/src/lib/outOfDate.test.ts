import { describe, expect, it } from "vitest";
import type { EventRef, MemoryDetail } from "../api";
import type { EventCoverage, MemoryHealth } from "../api/maintenance";
import { eventPhrase } from "./eventPhrase";
import {
  coverageLine,
  coverageTip,
  NO_EVENT_REFS,
  OUT_OF_DATE_UNREAD,
  outOfDateChip,
  outOfDateLines,
  stillTrueMessage,
} from "./outOfDate";

const event = (over: Partial<EventRef> = {}): EventRef => ({
  ref: "#4127",
  kind: "pr",
  state: "merged",
  at: "2026-12-09T15:00:00Z",
  cue: "waiting",
  marks: true,
  ...over,
});

const detail = (over: Partial<MemoryDetail> = {}): MemoryDetail => ({
  found: true,
  value: "waiting on PR #4127",
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  pinned: false,
  created_at: "2026-12-01T09:00:00Z",
  events: [event()],
  ...over,
});

const covered = (state: EventCoverage["state"], over: Partial<EventCoverage> = {}): EventCoverage => ({
  repo: "github.com/o/r",
  repo_tag: "repo:0123456789",
  state,
  cause: "",
  reason: "",
  setting: "",
  action: "",
  ...over,
});
const historyOff = (repo: string) =>
  covered("off", {
    repo,
    cause: "pr_history_off",
    reason: "PR history is off",
    setting: "LOOM_CODE_PR_HISTORY_ENABLED=true",
  });
const noToken = (repo: string) =>
  covered("partial", {
    repo,
    cause: "no_github_token",
    reason: "no GitHub token",
    setting: "LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)",
  });

const health = (staleness: Partial<MemoryHealth["staleness"]>, degraded?: string[]): MemoryHealth => ({
  live: 0,
  recalled_ever: 0,
  silent: 0,
  silent_older: 0,
  silent_share: 0,
  silent_after_days: 30,
  staleness: { expiring_7d: 0, ...staleness },
  ...(degraded ? { degraded } : {}),
});

describe("eventPhrase", () => {
  it("words each event as the server's label does, on the event's UTC day", () => {
    expect(eventPhrase(event())).toBe("PR #4127 merged 2026-12-09");
    expect(eventPhrase(event({ state: "closed" }))).toBe("PR #4127 closed without merging 2026-12-09");
    expect(eventPhrase(event({ ref: "#4090", kind: "issue", state: "closed", at: "2026-12-08 23:59:00" }))).toBe(
      "issue #4090 closed 2026-12-08",
    );
    expect(eventPhrase(event({ ref: "#4090", kind: "issue", state: "closed", state_reason: "not_planned" }))).toBe(
      "issue #4090 closed as not planned 2026-12-09",
    );
    expect(eventPhrase(event({ ref: "feat/auth-tokens", kind: "branch", pr: 41 }))).toBe(
      "branch feat/auth-tokens merged in PR #41 2026-12-09",
    );
    // a server a release behind serves no `pr`
    expect(eventPhrase(event({ ref: "feat/auth-tokens", kind: "branch" }))).toBe(
      "branch feat/auth-tokens merged 2026-12-09",
    );
  });
});

describe("outOfDateLines", () => {
  it("has one line per event that marks the memory, and none for the others", () => {
    const lines = outOfDateLines(
      detail({ events: [event(), event({ ref: "#12", state: "open", marks: false, at: null })] }),
    );
    expect(lines).toEqual({
      events: ["Out of date: PR #4127 merged 2026-12-09, after this memory was written"],
      verifiedBefore: null,
    });
    expect(outOfDateLines(detail({ events: undefined })).events).toEqual([]);
  });

  it("names an attestation older than the event, by its writer's display name and day", () => {
    const verified = detail({
      verification: "human",
      verified_by: "human:ana@example.com",
      verified_at: "2026-12-05 10:00:00",
    });
    expect(outOfDateLines(verified).verifiedBefore).toBe(
      "Verified by ana@example.com on 2026-12-05, before this event.",
    );
    // An attestation that no longer holds (the text changed since) is not named.
    expect(outOfDateLines({ ...verified, verification: "stale" }).verifiedBefore).toBeNull();
  });
});

describe("stillTrueMessage", () => {
  const signs = "This signs the memory as checked by you after the event.";

  it("says it will count as verified by another person when the writer is someone else", () => {
    expect(stillTrueMessage("human:ana", "human:bob")).toBe(
      `${signs} Because ana wrote it, it will count as verified by another person.`,
    );
    expect(stillTrueMessage("", "human:bob")).toBe(
      `${signs} Because no writer is recorded on it, it will count as verified by another person.`,
    );
  });

  it("says nothing more on the signer's own memory", () => {
    expect(stillTrueMessage("human:bob", "human:bob")).toBe(signs);
  });
});

describe("coverage lines", () => {
  it("say what is checked, why not and who fixes it, naming no operation", () => {
    expect(coverageLine(historyOff("github.com/o/r"))).toBe(
      "unavailable for github.com/o/r: PR history is off (the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true)",
    );
    expect(coverageLine(noToken("github.com/o/r"))).toBe(
      "partial for github.com/o/r (merged PRs only): no GitHub token (the Loom operator sets LOOM_CODE_GITHUB_TOKEN (or the entry's github_token))",
    );
    const notIndexed = covered("off", {
      repo: "",
      cause: "repo_not_indexed",
      reason: "this repository is not indexed on this Loom",
      action: "tell the user, and index it only at their request (code.repo.add)",
    });
    expect(coverageLine(notIndexed)).toBe(
      "unavailable for repo:0123456789: this repository is not indexed on this Loom (add it with Add repository on the Code page)",
    );
    const noRepository = {
      ...notIndexed,
      repo_tag: "",
      reason: "no repository is indexed on this Loom",
      action: "tell the user, and index one only at their request (code.repo.add)",
    };
    expect(coverageLine(noRepository)).toBe(
      "unavailable: no repository is indexed on this Loom (add one with Add repository on the Code page)",
    );
    const firstIndex = covered("off", {
      cause: "awaiting_first_index",
      reason: "its first index has not finished",
      action: "nothing to do",
    });
    expect(coverageLine(firstIndex)).toBe(
      "unavailable for github.com/o/r: its first index has not finished (nothing to do)",
    );
  });

  it("list repositories that are off before partial ones, three of them, then how many more", () => {
    const tip = coverageTip([
      noToken("github.com/o/p1"),
      covered("on"),
      historyOff("github.com/o/a"),
      noToken("github.com/o/p2"),
      historyOff("github.com/o/b"),
      noToken("github.com/o/p3"),
    ]);
    expect(tip).toEqual([
      expect.stringMatching(/^unavailable for github\.com\/o\/a:/),
      expect.stringMatching(/^unavailable for github\.com\/o\/b:/),
      expect.stringMatching(/^partial for github\.com\/o\/p1 /),
      "+2 more",
    ]);
    expect(tip.join("\n")).not.toMatch(/code\.repo\.add|memory\.\w+/);
    expect(coverageTip([covered("on")])).toEqual([]);
  });
});

describe("outOfDateChip", () => {
  it("counts the out-of-date memories, with + on a lower bound", () => {
    expect(outOfDateChip(health({ event_flagged: 3, event_coverage: [covered("on")] }))).toEqual({
      label: "Out of date (3)",
      disabled: false,
      tip: [],
    });
    expect(
      outOfDateChip(health({ event_flagged: 1000, event_flagged_lower_bound: true, event_coverage: [covered("on")] }))
        .label,
    ).toBe("Out of date (1,000+)");
  });

  it("reads (0) only when every repository named is checked", () => {
    expect(outOfDateChip(health({ event_flagged: 0, event_coverage: [covered("on")] }))).toEqual({
      label: "Out of date (0)",
      disabled: false,
      tip: [],
    });
  });

  it("notes partial coverage beside a count, and names the repositories in its tooltip", () => {
    const chip = outOfDateChip(
      health({ event_flagged: 3, event_coverage: [covered("on"), noToken("github.com/o/p")] }),
    );
    expect(chip.label).toBe("Out of date (3) · partial");
    expect(chip.disabled).toBe(false);
    expect(chip.tip).toEqual([coverageLine(noToken("github.com/o/p"))]);
  });

  it("is disabled with no count when nothing is out of date and a repository is not checked", () => {
    const chip = outOfDateChip(health({ event_flagged: 0, event_coverage: [historyOff("github.com/o/a")] }));
    expect(chip).toEqual({ label: "Out of date", disabled: true, tip: [coverageLine(historyOff("github.com/o/a"))] });
  });

  it("is disabled with no count when no memory names a PR or issue the caller may read", () => {
    expect(outOfDateChip(health({ event_flagged: 0, event_coverage: [] }))).toEqual({
      label: "Out of date",
      disabled: true,
      tip: [NO_EVENT_REFS],
    });
    // A server a release behind sends no event fields at all.
    expect(outOfDateChip(health({}))).toEqual({ label: "Out of date", disabled: true, tip: [NO_EVENT_REFS] });
  });

  it("says the checks could not be read when the read failed, never that nothing names an item", () => {
    const unread = { label: "Out of date", disabled: true, tip: [OUT_OF_DATE_UNREAD] };
    expect(outOfDateChip(null)).toEqual(unread);
    expect(outOfDateChip(health({}, ["memory.health: events_unread (RuntimeError)"]))).toEqual(unread);
  });
});
