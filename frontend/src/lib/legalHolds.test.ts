import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { listLegalHolds, type WouldRun } from "../api/legalHolds";
import { ApiError } from "./errors";
import { useStore } from "./state";
import {
  CAUSE_BY,
  CAUSE_WORDS,
  causeBy,
  causeWords,
  conflictsLine,
  holdErrorCopy,
  holdLink,
  letGoSentence,
  forgetPlacements,
  nothingRuns,
  openHoldAction,
  placeHoldItems,
  runSentences,
  usePlacement,
  waitingDeletions,
} from "./legalHolds";

vi.mock("../api/legalHolds", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/legalHolds")>()),
  listLegalHolds: vi.fn(),
}));

afterEach(() => {
  forgetPlacements();
  vi.clearAllMocks();
});

const answer = (placement: "open" | "not_in_release" | "rolling_out") => ({
  holds: [],
  next_cursor: null,
  partial: false,
  placement,
});

describe("placement", () => {
  it("offers Place legal hold to an admin only where a hold can be placed", () => {
    const open = () => {};
    expect(placeHoldItems(true, "open", open).map((i) => i.label)).toEqual(["Place legal hold…"]);
    expect(placeHoldItems(true, "rolling_out", open)).toHaveLength(1);
    // A release that places none hides it, as does a placement not read yet.
    expect(placeHoldItems(true, "not_in_release", open)).toEqual([]);
    expect(placeHoldItems(true, null, open)).toEqual([]);
    expect(placeHoldItems(false, "open", open)).toEqual([]);
  });

  it("reads a namespace's placement when asked, once a session, and again while it rolls out", async () => {
    vi.mocked(listLegalHolds).mockResolvedValue(answer("not_in_release"));
    const scope = { org: "acme", namespace: "eng" };
    const first = renderHook(() => usePlacement(scope, true));
    // Nothing is read before a menu asks.
    expect(first.result.current.placement).toBeNull();
    expect(listLegalHolds).not.toHaveBeenCalled();
    act(() => first.result.current.ask());
    await waitFor(() => expect(first.result.current.placement).toBe("not_in_release"));
    expect(vi.mocked(listLegalHolds).mock.calls[0][1]).toEqual({ limit: 1 });
    const second = renderHook(() => usePlacement(scope, true));
    expect(second.result.current.placement).toBe("not_in_release");
    act(() => second.result.current.ask());
    expect(listLegalHolds).toHaveBeenCalledTimes(1);

    vi.mocked(listLegalHolds).mockResolvedValue(answer("rolling_out"));
    const other = { org: "acme", namespace: "ops" };
    const rolling = renderHook(() => usePlacement(other, true));
    act(() => rolling.result.current.ask());
    await waitFor(() => expect(rolling.result.current.placement).toBe("rolling_out"));
    act(() => rolling.result.current.ask());
    await waitFor(() => expect(listLegalHolds).toHaveBeenCalledTimes(3));
  });

  it("reads nothing for a caller who is not the namespace's admin", () => {
    const { result } = renderHook(() => usePlacement({ org: "acme", namespace: "eng" }, false));
    act(() => result.current.ask());
    expect(result.current.placement).toBeNull();
    expect(listLegalHolds).not.toHaveBeenCalled();
  });
});

const NOTHING: WouldRun = {
  deferred_deletions: {},
  decisions_deleted: 0,
  decisions_retired: 0,
  decisions_kept: 0,
  erasures: [],
  still_held: [],
  truncated: false,
  documents_let_go: 31,
  let_go_kept: [],
  preview_sha256: "",
};

describe("cause words", () => {
  it("words every cause and by-clause, a store by its kind and an unknown cause as itself", () => {
    for (const cause of Object.keys(CAUSE_WORDS)) expect(causeWords(cause)).not.toContain("{store}");
    for (const cause of Object.keys(CAUSE_BY)) expect(causeBy(cause)).not.toContain("{store}");
    expect(causeWords("store_deleted", "slack")).toBe("deleted at Slack");
    expect(causeWords("store_deleted")).toBe("deleted at the source");
    expect(causeBy("rule")).toBe("by an exclusion rule");
    expect(causeWords("something_new")).toBe("something_new");
    expect(causeBy("something_new")).toBe("for privacy");
  });
});

describe("waitingDeletions", () => {
  it("totals the causes above 0 and words each, by the source's kind when given", () => {
    const counts = { retention: 2, store_deleted: 1, rule: 0 };
    expect(waitingDeletions(counts)).toEqual({
      total: 3,
      byCause: "retention passed 2, deleted at the source 1",
    });
    expect(waitingDeletions(counts, "recording").byCause).toBe("retention passed 2, deleted at Zoom 1");
  });

  it.each([undefined, null, {}])("counts nothing for %j", (counts) => {
    expect(waitingDeletions(counts)).toEqual({ total: 0, byCause: "" });
  });
});

describe("conflictsLine", () => {
  it("words the documents past their source's retention, and nothing at 0 or unread", () => {
    expect(conflictsLine({ conflicts: { past_retention: 3 }, documents: 31 })).toBe(
      "3 of these documents are past their source's retention. The hold keeps them until it is released; then they are deleted.",
    );
    expect(conflictsLine({ conflicts: { past_retention: 1 }, documents: 1 })).toBe(
      "This document is past its source's retention. The hold keeps it until it is released; then it is deleted.",
    );
    expect(conflictsLine({ conflicts: { past_retention: 1 }, documents: 4 })).toMatch(/^1 of these documents is past/);
    expect(conflictsLine({ conflicts: { past_retention: 0 }, documents: 4 })).toBe("");
    expect(conflictsLine({ conflicts: null, documents: 4 })).toBe("");
    expect(conflictsLine({ documents: 4 })).toBe("");
  });

  it("adds what an exclusion rule matched, each clause at 0 left out", () => {
    expect(conflictsLine({ conflicts: { past_retention: 3, rule_matched: 1 }, documents: 31 })).toBe(
      "3 of these documents are past their source's retention and 1 matches an exclusion rule. The hold keeps them until it is released; then they are deleted.",
    );
    expect(conflictsLine({ conflicts: { past_retention: 0, rule_matched: 2 }, documents: 31 })).toBe(
      "2 of these documents match an exclusion rule. The hold keeps them until it is released; then they are deleted.",
    );
    expect(conflictsLine({ conflicts: { past_retention: 0, rule_matched: 1 }, documents: 4 })).toBe(
      "1 of these documents matches an exclusion rule. The hold keeps it until it is released; then it is deleted.",
    );
    expect(conflictsLine({ conflicts: { past_retention: 0, rule_matched: 1 }, documents: 1 })).toBe(
      "This document matches an exclusion rule. The hold keeps it until it is released; then it is deleted.",
    );
    expect(conflictsLine({ conflicts: { past_retention: 0, rule_matched: 0 }, documents: 4 })).toBe("");
  });
});

describe("holdLink", () => {
  it("always names the hold's namespace", () => {
    expect(holdLink({ hold_id: "H-1", namespace: "b" })).toEqual({ query: { hold: "H-1", hold_ns: "b" } });
    expect(holdLink({ hold_id: "H-1", namespace: "b" }, { all: true }).query).toEqual({
      hold: "H-1",
      hold_ns: "b",
      all: "1",
    });
  });
});

describe("what a release lets go", () => {
  it("states the let-go sentence with what other holds keep", () => {
    expect(letGoSentence(NOTHING, "H-7")).toBe("Its 31 documents are no longer preserved by H-7.");
    const kept = { ...NOTHING, let_go_kept: [{ hold_id: "H-9", documents: 2 }] };
    expect(letGoSentence(kept, "H-7")).toBe(
      "Its 31 documents are no longer preserved by H-7; H-9 still preserves 2 of them.",
    );
    expect(letGoSentence({ ...NOTHING, documents_let_go: 1 }, "H-7")).toBe(
      "Its 1 document is no longer preserved by H-7.",
    );
  });

  it("says nothing waits, or what runs, leaving out what is zero", () => {
    expect(nothingRuns(NOTHING)).toBe(true);
    expect(runSentences(NOTHING, false)).toEqual([
      "Nothing waits on it; its documents can be deleted and moved again.",
    ]);
    const waiting = { ...NOTHING, deferred_deletions: { retention: 3, source_retired: 2 }, decisions_retired: 1 };
    const said = runSentences(waiting, false);
    expect(said[0]).toBe("5 documents wait to be deleted (retention passed: 3; source retired: 2).");
    expect(said[1]).toBe("2 of them can be restored for 89 days; the other 3 are deleted for good.");
    expect(said.some((s) => s.startsWith("Of the decisions mined only from them, 0 will be deleted, 1 retired"))).toBe(
      true,
    );
    expect(runSentences({ ...NOTHING, deferred_deletions: { retention: 1 } }, false).join(" ")).not.toContain(
      "decisions",
    );
  });
});

describe("holdErrorCopy", () => {
  const held = (detail: Record<string, unknown>, message = "server words") =>
    new ApiError({ status: 423, code: "LEGAL_HOLD", message, detail });

  it("shows the server's words for one document", () => {
    const copy = holdErrorCopy(held({ hold_ids: ["H-7"], held: ["docs://a"], held_count: 1 }), "delete");
    expect(copy).toEqual({ text: "server words", holdId: "H-7", held: ["docs://a"], moved: [] });
  });

  it("keeps the server's words for a held deleted document where a move goes", () => {
    const over = held({ namespace: "dst", hold_ids: ["H-5"], held: ["docs://a"], held_count: 1 }, "names dst");
    expect(holdErrorCopy(over, "move", 3, "src")).toEqual({
      text: "names dst",
      holdId: null,
      held: ["docs://a"],
      moved: [],
    });
    const own = held({ namespace: "src", hold_ids: ["H-5"], held: ["docs://a"], held_count: 1 });
    expect(holdErrorCopy(own, "move", 3, "src")?.text).toBe(
      "Nothing was moved: 1 of 3 documents is preserved by a namespace admin (H-5).",
    );
  });

  it("keeps the server's words and what moved for a refusal under one document's claims", () => {
    const met = held(
      { namespace: "src", held: ["docs://b"], held_count: 1, moved: ["docs://a", "docs://c"] },
      "b only",
    );
    expect(holdErrorCopy(met, "move", 3, "src")).toEqual({
      text: "b only",
      holdId: null,
      held: ["docs://b"],
      moved: ["docs://a", "docs://c"],
    });
    const unread = new ApiError({
      status: 503,
      code: "HOLDS_UNREADABLE",
      message: "b not moved",
      detail: { moved: ["docs://a"] },
    });
    expect(holdErrorCopy(unread, "move", 3, "src")).toEqual({
      text: "b not moved",
      holdId: null,
      held: [],
      moved: ["docs://a"],
    });
  });

  it("counts several documents per action", () => {
    const err = held({ held: ["docs://a"], held_count: 1 });
    expect(holdErrorCopy(err, "delete", 50)?.text).toBe(
      "Nothing was deleted: 1 of 50 documents is preserved by a namespace admin.",
    );
    expect(holdErrorCopy(err, "move", 50)?.text).toBe(
      "Nothing was moved: 1 of 50 documents is preserved by a namespace admin.",
    );
    const admin = held({ held: ["a", "b", "c"], held_count: 3, hold_ids: ["H-7"] });
    expect(holdErrorCopy(admin, "delete", 3)?.text).toBe("All 3 documents are preserved by a namespace admin (H-7).");
  });

  it("says nothing changed when the holds could not be read, and ignores other failures", () => {
    const unread = new ApiError({ status: 503, code: "HOLDS_UNREADABLE", message: "x" });
    expect(holdErrorCopy(unread, "move")?.text).toBe(
      "Loom couldn't check legal holds, so nothing was moved. Try again in a minute.",
    );
    expect(holdErrorCopy(new ApiError({ status: 500, code: "INTERNAL_ERROR", message: "x" }), "delete")).toBeNull();
    expect(holdErrorCopy(new Error("x"), "delete")).toBeNull();
  });

  it("words an edit's refusal: the server's for a retag or an exclusion, saved for unread holds", () => {
    const retag = held({ hold_ids: ["H-7"], held: ["docs://a"], held_count: 1 }, "keep its source tags");
    expect(holdErrorCopy(retag, "edit")).toEqual({
      text: "keep its source tags",
      holdId: "H-7",
      held: ["docs://a"],
      moved: [],
    });
    const unread = new ApiError({ status: 503, code: "HOLDS_UNREADABLE", message: "x" });
    expect(holdErrorCopy(unread, "edit")?.text).toBe(
      "Loom couldn't check legal holds, so nothing was saved. Try again in a minute.",
    );
  });
});

describe("openHoldAction", () => {
  it("opens the hold a refusal names to an admin, and offers nothing to anyone else", () => {
    const navigate = vi.spyOn(useStore.getState(), "navigate").mockImplementation(() => undefined);
    const action = openHoldAction({ text: "", holdId: "H-7", held: [], moved: [] }, "eng");
    expect(action?.label).toBe("Open the hold");
    action?.run();
    expect(navigate).toHaveBeenCalledWith("admin:legal_holds", holdLink({ hold_id: "H-7", namespace: "eng" }));
    expect(openHoldAction({ text: "", holdId: null, held: [], moved: [] }, "eng")).toBeUndefined();
    navigate.mockRestore();
  });
});
