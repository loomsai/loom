import { describe, expect, it } from "vitest";
import { countLines, lagWords, outcomeRows } from "./backgroundWorkerWords";

const NONE: ReadonlySet<string> = new Set();
const PURGE = "knowledge_retired_purge";

describe("outcomeRows", () => {
  it("the purge's and the relink's keys read in words, in the table's order, and any other key by name", () => {
    const purge = {
      batch_ms: 12,
      tombstones: 2,
      swept: false,
      stopped: "budget",
      deletes: 3,
      postings_kept: 1,
      kept: 5,
      purged: 35,
      read: 40,
    };
    expect(outcomeRows(PURGE, purge, NONE).map((r) => [r.key, r.label])).toEqual([
      ["read", "Versions read"],
      ["purged", "Versions purged"],
      ["kept", "Versions kept"],
      ["postings_kept", "Postings left for later"],
      ["deletes", "Delete lists sent"],
      ["stopped", "Stopped early at"],
      ["swept", "Reached the end"],
      ["tombstones", "Old tombstones purged"],
      ["batch_ms", undefined],
    ]);
    expect(outcomeRows("graph_relink", { swept: true, keyed: 1, sweeps: 4 }, NONE)).toEqual([
      { key: "sweeps", label: "Sweeps finished", text: "4" },
      { key: "keyed", label: "Sweeps that keyed links", text: "1" },
      { key: "swept", label: "Finished a sweep", text: "Yes" },
    ]);
    // The same keys under a worker the page has no words for, by key.
    expect(outcomeRows("embedding_worker", { swept: true, keyed: 1, sweeps: 4 }, NONE)).toEqual([
      { key: "keyed", label: undefined, text: "1" },
      { key: "sweeps", label: undefined, text: "4" },
      { key: "swept", label: undefined, text: "Yes" },
    ]);
    // A name that is an object member has no words, as a worker and as a key.
    expect(outcomeRows("constructor", { read: 1 }, NONE)).toEqual([{ key: "read", label: undefined, text: "1" }]);
    expect(outcomeRows(PURGE, { constructor: 1 }, NONE)).toEqual([{ key: "constructor", label: undefined, text: "1" }]);
  });

  it("a null, an empty text and a skipped key give no row; a flag reads Yes or No; a stop reads in words", () => {
    const rows = outcomeRows(
      PURGE,
      { read: 1200, purged: null, stopped: "", swept: false, kept: 7, note: "" },
      new Set(["kept"]),
    );
    expect(rows).toEqual([
      { key: "read", label: "Versions read", text: "1,200" },
      { key: "swept", label: "Reached the end", text: "No" },
    ]);
    const stop = (stopped: string) => outcomeRows(PURGE, { stopped }, NONE).map((r) => r.text);
    expect(stop("budget")).toEqual(["its time budget"]);
    expect(stop("mutation")).toEqual(["an unfinished mutation"]);
    expect(stop("deletes")).toEqual(["its delete limit"]);
    // A word this build does not know, and one that names an object member, as sent.
    expect(stop("paused")).toEqual(["paused"]);
    expect(stop("constructor")).toEqual(["constructor"]);
    // Another worker's `stopped` is not the purge's.
    expect(outcomeRows("embedding_worker", { stopped: "budget" }, NONE)[0].text).toBe("budget");
  });

  it("a nested value reads as its JSON, cut at 200 characters", () => {
    const [short, long] = outcomeRows(
      "embedding_worker",
      { a: { by: ["x", 1] }, b: Array.from({ length: 80 }, (_, i) => i) },
      NONE,
    );
    expect(short.text).toBe('{"by":["x",1]}');
    expect(long.text).toHaveLength(200);
    expect(long.text.startsWith("[0,1,2,")).toBe(true);
  });
});

describe("countLines", () => {
  it("the tamper check sentence names the lag and the windows that wait", () => {
    expect(countLines("audit_verifier", { lag_seconds: 7200, pending_windows: 2, windows_closed: 3 })).toEqual({
      sentences: ["The tamper check trails by 2 hr; 2 windows wait.", "3 windows closed in the last pass."],
      pairs: [],
    });
    expect(countLines("audit_verifier", { lag_seconds: 30, pending_windows: 1, windows_closed: 1 })).toEqual({
      sentences: ["The tamper check trails by under a minute; 1 window waits.", "1 window closed in the last pass."],
      pairs: [],
    });
  });

  it("the sign-in sweep's counts read as sentences, and a quiet pass says nothing of voided batches or an early stop", () => {
    const sweep = "oauth_signin_state_sweep";
    const quiet = { expired_seen: 1200, reads: 3, batches_deleted: 2, batches_voided: 0, stopped_short: 0 };
    expect(countLines(sweep, quiet)).toEqual({
      sentences: ["Read 1,200 expired sign-in keys in 3 reads and deleted 2 batches."],
      pairs: [],
    });
    expect(
      countLines(sweep, { expired_seen: 1, reads: 1, batches_deleted: 1, batches_voided: 1, stopped_short: 1 }),
    ).toEqual({
      sentences: [
        "Read 1 expired sign-in key in 1 read and deleted 1 batch.",
        "1 batch changed while the pass ran and waits for a later one.",
        "The pass stopped early and may have left expired keys.",
      ],
      pairs: [],
    });
    expect(countLines(sweep, { ...quiet, batches_voided: 2 }).sentences[1]).toBe(
      "2 batches changed while the pass ran and wait for a later one.",
    );
  });

  it("a count no sentence uses stays a pair", () => {
    // Its sentence lacks `pending_windows`, so it does not apply and the key is a pair.
    expect(countLines("audit_verifier", { lag_seconds: 90 })).toEqual({ sentences: [], pairs: [["lag_seconds", 90]] });
    expect(countLines("embedding_worker", { queue_depth: 7 })).toEqual({ sentences: [], pairs: [["queue_depth", 7]] });
    // A known worker's unknown keys follow its sentences, by key.
    expect(countLines("audit_verifier", { windows_closed: 3, skipped: 2, checked: 9 })).toEqual({
      sentences: ["3 windows closed in the last pass."],
      pairs: [
        ["checked", 9],
        ["skipped", 2],
      ],
    });
    expect(countLines("constructor", { lag_seconds: 90, pending_windows: 1 })).toEqual({
      sentences: [],
      pairs: [
        ["lag_seconds", 90],
        ["pending_windows", 1],
      ],
    });
  });
});

describe("lagWords", () => {
  it("rounds as the Every column rounds", () => {
    expect(lagWords(0)).toBe("under a minute");
    expect(lagWords(59)).toBe("under a minute");
    expect(lagWords(60)).toBe("1 min");
    expect(lagWords(5400)).toBe("2 hr");
    expect(lagWords(86_400 * 3)).toBe("3 d");
  });
});
