import { describe, expect, it } from "vitest";
import { listTimeTitle } from "./format";
import type { KnowledgeSource, KnowledgeSourceRate } from "./knowledgeSources";
import { progressText, sourceColumns } from "./sourceColumns";

const SOURCE: KnowledgeSource = {
  name: "design-docs",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  created_by: "alice",
  created_at: "2026-01-01T00:00:00Z",
  sync: {
    requested_at: "",
    last_synced_at: "2026-01-01T00:10:00Z",
    status: "ok",
    documents_seen: 4,
    changed: 4,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
};
const text = (s: KnowledgeSource) => Object.fromEntries(sourceColumns(s).map((c) => [c.key, c.text]));

describe("a source's list columns", () => {
  it("are the seven labels, in order", () => {
    expect(sourceColumns(SOURCE).map((c) => c.label)).toEqual([
      "Name",
      "Kind",
      "State",
      "Mode",
      "Progress",
      "Who reads",
      "Last success",
    ]);
  });

  // Fails when an older server's answer, which sends no mode, progress or rule, shows
  // anything but a dash for them.
  it("show a dash for each field the server does not send", () => {
    expect(text({ ...SOURCE, sync: { ...SOURCE.sync, status: "failed" } })).toEqual({
      name: "design-docs",
      kind: "Google Drive",
      state: "Sync failed",
      mode: "—",
      progress: "—",
      who_reads: "—",
      last_success: "—",
    });
    expect(progressText({ progress: null })).toBe("—");
  });

  it("read the server's mode, progress and rule", () => {
    const columns = text({
      ...SOURCE,
      mode: "Indexed",
      progress: { summary: "1,200 of 3,000 files read" },
      access_rule: {
        reader_policy: "source_permission_checked",
        reason: "",
        stores_copy: true,
        later_matches: true,
        limits: [],
      },
    });
    expect(columns.mode).toBe("Indexed");
    expect(columns.progress).toBe("1,200 of 3,000 files read");
    expect(columns.who_reads).toBe("Per provider permissions");
  });

  // Fails when a source worker's registration, whose row has no other place for it, does
  // not say how it reads while the server sends no mode.
  it("word a source worker's registration's mode", () => {
    const registration: KnowledgeSource = {
      ...SOURCE,
      kind: "mcp",
      credential_mode: "worker",
      worker: { mode: "live" },
    };
    expect(text(registration).mode).toBe("read live");
  });

  // Fails when a sync that ended in an error counts as the last success.
  it("count the last sync as a success only when it ended without an error", () => {
    const [ok] = sourceColumns(SOURCE).filter((c) => c.key === "last_success");
    expect(ok).toMatchObject({ text: listTimeTitle("2026-01-01T00:10:00Z"), time: "2026-01-01T00:10:00Z" });
    expect(text({ ...SOURCE, sync: { ...SOURCE.sync, status: "failed" } }).last_success).toBe("—");
  });

  it.each([
    ["collection_wide", "Everyone here"],
    ["owner_only", "Its owner"],
    ["current_team_access", "Its owner and linked members"],
    ["unavailable", "Nobody for now"],
    ["toString", "—"],
  ])("word who reads a %s source in a few words", (reader_policy, words) => {
    const access_rule = { reader_policy, reason: "", stores_copy: true, later_matches: false, limits: [] };
    expect(text({ ...SOURCE, access_rule }).who_reads).toBe(words);
  });

  // Fails when a reader who administers nothing sees a Rate column the server answers
  // them nothing for, or an admin's row prints "null req/s".
  describe("the Rate column", () => {
    const RATE: KnowledgeSourceRate = {
      state: "ok",
      declared_rps: null,
      learned_rps: null,
      rate_rps: null,
      paused_until: "",
      rate_limited_24h: 0,
    };
    const rate = (over: Partial<KnowledgeSourceRate> | null) => {
      const s = { ...SOURCE, rate: over === null ? null : { ...RATE, ...over } };
      return sourceColumns(s, true).find((c) => c.key === "rate");
    };

    it("is an admin's alone, after the others", () => {
      expect(sourceColumns(SOURCE).map((c) => c.key)).not.toContain("rate");
      expect(
        sourceColumns(SOURCE, true)
          .map((c) => c.label)
          .at(-1),
      ).toBe("Rate");
    });

    it.each<[string, Partial<KnowledgeSourceRate> | null, string]>([
      ["no rate answered", null, "—"],
      ["no budget yet", { state: "unknown", rate_rps: 5 }, "—"],
      ["an ok budget with no rate", {}, "—"],
      ["neither a declared nor a learned rate", { rate_rps: 5 }, "5 req/s (not declared)"],
      ["a declared rate", { declared_rps: 2, rate_rps: 2 }, "2 req/s"],
      ["a learned rate", { declared_rps: 2, learned_rps: 0.8333, rate_rps: 0.8333 }, "0.83 req/s"],
      ["a recent rate limit", { state: "throttled", rate_limited_24h: 3 }, "Throttled · 3 in 24 h"],
    ])("words %s", (_name, over, words) => {
      expect(rate(over)?.text).toBe(words);
    });

    it("names the limit in its tip without calling a documented rate declared", () => {
      expect(rate({ declared_rps: 2, learned_rps: 0.5, rate_rps: 0.5 })?.tip).toBe(
        "Limit 2 req/s; learned 0.5 req/s from rate limits; now 0.5 req/s",
      );
      expect(rate({ rate_rps: 5 })?.tip).toBe("No declared or documented limit; now 5 req/s");
    });

    it("draws a pause's end as the list time of the instant the server named", () => {
      const until = "2026-03-02T12:01:30+00:00";
      expect(rate({ state: "paused", declared_rps: 0.5, paused_until: until })).toMatchObject({
        lead: "Paused until",
        time: until,
        text: `Paused until ${listTimeTitle(until)}`,
        tip: "Limit 0.5 req/s",
      });
    });
  });
});
